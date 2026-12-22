"""The index-rebuild planner, driven by recorded, synthetic catalog fixtures."""

import csv
from pathlib import Path

import pytest

from jobconsole import model
from jobconsole.processors.index_rebuild import planner

FIXTURES = Path(__file__).resolve().parent.parent / "fixtures"

GB = 1_000_000_000
MB = 1_000_000


def _rows(name):
    with open(FIXTURES / name, newline="") as f:
        return list(csv.DictReader(f))


def _catalog():
    return planner.parse_catalog(
        tables=_rows("tables.csv"),
        indexes=_rows("table_indexes.csv"),
        span_stats=_rows("span_stats.csv"),
        hinted_queries=[r["query"] for r in _rows("statement_statistics.csv")],
        cluster_auto_stats=True,
    )


@pytest.fixture
def plan():
    return planner.plan(_catalog())


def _rebuilds(plan):
    return [t for t in plan.tasks if t.spec["action"] == "rebuild_index"]


def _by_index(plan):
    return {t.spec["index"]["name"]: t for t in _rebuilds(plan)}


def _actions(plan, table):
    return [t.spec["action"] for t in plan.tasks if t.spec["table"] == table]


# --- one task per secondary index ----------------------------------------------------


def test_one_task_per_secondary_index_and_no_primary_keys(plan):
    assert sorted(_by_index(plan)) == sorted(
        [
            "orders_status_idx",
            "orders_customer_id_idx",
            "orders_open_idx",
            "line_items_sku_idx",
            "line_items_ref_key",
            "customers_email_key",
            "customers_name_idx",
            "coupons_code_key",
            "coupons_expiry_idx",
            "Audit ts",
        ]
    )
    assert all(t.kind == "index_rebuild" for t in plan.tasks)


def test_a_copy_left_by_an_earlier_run_is_not_planned_but_reported(plan):
    assert "coupons_expiry_idx__rb" not in _by_index(plan)
    assert any("coupons_expiry_idx__rb" in w for w in plan.warnings)


def test_every_task_holds_its_table_as_resource_key(plan):
    for t in plan.tasks:
        assert t.resource_keys == (f"table:{t.spec['table_id']}",)


def test_impact_json_carries_the_index_and_its_definition(plan):
    spec = _by_index(plan)["orders_status_idx"].spec
    assert spec["kind"] == "index_rebuild"
    assert spec["table"] == "shop.public.orders"
    assert spec["database"] == "shop"
    assert spec["schema"] == "public"
    assert spec["table_name"] == "orders"
    assert spec["table_id"] == 110
    assert spec["index"] == {
        "name": "orders_status_idx",
        "index_id": 2,
        "create_statement": (
            "CREATE INDEX orders_status_idx ON public.orders (status ASC) STORING (total)"
        ),
        "unique": False,
        "inverted": False,
        "sharded": False,
        "partial": False,
        "storing": ["total"],
        "visibility": 1.0,
        "hinted_by_app": True,
        "bytes": 1_200_000_000,
    }


def test_partial_unique_and_hidden_indexes_are_described(plan):
    tasks = _by_index(plan)
    assert tasks["orders_open_idx"].spec["index"]["partial"] is True
    assert tasks["line_items_ref_key"].spec["index"]["unique"] is True
    assert tasks["customers_name_idx"].spec["index"]["visibility"] == 0.0
    assert tasks["coupons_expiry_idx"].spec["index"]["sharded"] is True
    assert tasks["coupons_expiry_idx"].spec["index"]["visibility"] == 0.5


# --- sizes ---------------------------------------------------------------------------


def test_table_bytes_come_from_span_stats_and_size_the_task(plan):
    task = _by_index(plan)["orders_status_idx"]
    assert task.spec["table_bytes"] == 30 * GB
    assert task.spec["sizing"]["work_bytes"] == 30 * GB + 1_200_000_000
    assert task.spec["sizing"]["size_class"] == "huge"
    assert task.size_class == "huge"
    assert task.spec["sizing"]["reason"] == "scans 30.0 GB table, writes 1.2 GB index"


def test_size_classes_follow_the_work(plan):
    tasks = _by_index(plan)
    assert tasks["line_items_sku_idx"].size_class == "large"
    assert tasks["coupons_code_key"].size_class == "small"


def test_row_counts_only_when_statistics_exist(plan):
    tasks = _by_index(plan)
    assert tasks["orders_status_idx"].spec["has_stats"] is True
    assert tasks["orders_status_idx"].spec["row_count"] == 90_000_000
    # An estimated row count of 0 is what the catalog shows for a table with no
    # statistics; the planner never counts rows to find out.
    assert tasks["customers_email_key"].spec["has_stats"] is False
    assert tasks["customers_email_key"].spec["row_count"] is None


def test_missing_span_stats_size_as_zero_and_warn():
    catalog = planner.parse_catalog(
        tables=_rows("tables.csv"),
        indexes=_rows("table_indexes.csv"),
        span_stats=[r for r in _rows("span_stats.csv") if r["table_id"] != "114"],
        hinted_queries=[],
        cluster_auto_stats=True,
    )
    result = planner.plan(catalog)
    audit = _by_index(result)["Audit ts"]
    assert audit.spec["table_bytes"] == 0
    assert any("Audit Log" in w and "span statistics" in w for w in result.warnings)


def test_largest_first(plan):
    rebuilds = _rebuilds(plan)
    work = [t.spec["sizing"]["work_bytes"] for t in rebuilds]
    assert work == sorted(work, reverse=True)
    assert [t.priority for t in rebuilds] == sorted((t.priority for t in rebuilds), reverse=True)


# --- hinted indexes ------------------------------------------------------------------


def test_hinted_indexes_are_flagged_from_statement_statistics(plan):
    hinted = sorted(n for n, t in _by_index(plan).items() if t.spec["index"]["hinted_by_app"])
    assert hinted == ["Audit ts", "coupons_code_key", "orders_status_idx"]


@pytest.mark.parametrize(
    ("query", "expected"),
    [
        ("SELECT * FROM t@i WHERE x = _", {("t", "i")}),
        ("SELECT * FROM db.s.t@i", {("t", "i")}),
        ('SELECT * FROM "My T"@"My I"', {("My T", "My I")}),
        ('SELECT * FROM "a""b"@i', {('a"b', "i")}),
        ("SELECT * FROM t@{FORCE_INDEX=i,DESC}", {("t", "i")}),
        ("SELECT * FROM t@{NO_FULL_SCAN}", set()),
        ("SELECT * FROM t@[3]", set()),
        ("SELECT * FROM t AS x JOIN u@j ON true", {("u", "j")}),
        ("SELECT * FROM t", set()),
    ],
)
def test_hint_parser(query, expected):
    assert planner.hinted_pairs([query]) == expected


# --- statistics graph ----------------------------------------------------------------


def test_large_tables_with_two_or_more_indexes_get_the_statistics_graph(plan):
    assert _actions(plan, "shop.public.orders") == [
        "stats_off",
        "rebuild_index",
        "rebuild_index",
        "rebuild_index",
        "stats_restore",
    ]
    assert _actions(plan, "shop.public.line_items")[0] == "stats_off"
    assert _actions(plan, "shop.public.line_items")[-1] == "stats_restore"


def test_graph_edges_run_off_then_rebuilds_then_restore(plan):
    index = {id(t): i for i, t in enumerate(plan.tasks)}
    orders = [t for t in plan.tasks if t.spec["table"] == "shop.public.orders"]
    off, *rebuilds, restore = orders
    edges = set(plan.edges)
    for r in rebuilds:
        assert (index[id(r)], index[id(off)]) in edges
        assert (index[id(restore)], index[id(r)]) in edges
    assert model.find_cycle(plan.edges) is None


def test_no_graph_for_small_tables_single_indexes_or_statistics_already_off(plan):
    assert set(_actions(plan, "shop.public.coupons")) == {"rebuild_index"}  # small
    assert set(_actions(plan, 'shop.app."Audit Log"')) == {"rebuild_index"}  # one index
    assert set(_actions(plan, "shop.public.customers")) == {"rebuild_index"}  # already off
    assert any("customers" in w and "already off" in w for w in plan.warnings) is False
    assert any("customers" in n and "already off" in n for n in plan.notes)


def test_restore_records_the_exact_original_form(plan):
    restores = {t.spec["table"]: t for t in plan.tasks if t.spec["action"] == "stats_restore"}
    offs = {t.spec["table"]: t for t in plan.tasks if t.spec["action"] == "stats_off"}
    # orders never set the table option: restore with RESET.
    assert restores["shop.public.orders"].spec["restore"] == "reset"
    # line_items set it explicitly to true: restore that explicit value.
    assert restores["shop.public.line_items"].spec["restore"] == "true"
    # The off task records the same form, so a stop that runs early can restore it.
    assert offs["shop.public.line_items"].spec["restore"] == "true"


def test_rebuilds_inside_a_graph_say_so(plan):
    tasks = _by_index(plan)
    assert tasks["orders_status_idx"].spec["stats_graph"] is True
    assert tasks["customers_email_key"].spec["stats_graph"] is False


def test_cluster_wide_automatic_statistics_off_means_no_graph():
    catalog = planner.parse_catalog(
        tables=_rows("tables.csv"),
        indexes=_rows("table_indexes.csv"),
        span_stats=_rows("span_stats.csv"),
        hinted_queries=[],
        cluster_auto_stats=False,
    )
    result = planner.plan(catalog)
    assert {t.spec["action"] for t in result.tasks} == {"rebuild_index"}
    assert any("cluster" in n for n in result.notes)


def test_graph_tasks_are_small_and_sized_as_no_work(plan):
    for t in plan.tasks:
        if t.spec["action"] != "rebuild_index":
            assert t.size_class == "small"
            assert t.spec["sizing"]["work_bytes"] == 0


# --- dry-run output ------------------------------------------------------------------


def test_dry_run_lists_every_task_in_order_with_size_flags_and_eta(plan):
    text = planner.render_plan(plan)
    lines = text.splitlines()
    numbered = [line for line in lines if line[:3].strip().rstrip(".").isdigit()]
    assert len(numbered) == len(plan.tasks)
    first_orders = next(i for i, line in enumerate(numbered) if "orders" in line)
    assert "statistics off" in numbered[first_orders]
    assert "RESET" in next(line for line in numbered if "restore" in line and "orders" in line)
    status = next(line for line in numbered if "orders_status_idx" in line)
    assert "huge" in status
    assert "31.2 GB" in status
    assert "hinted" in status
    assert "~" in status  # an ETA
    ref = next(line for line in numbered if "line_items_ref_key" in line)
    assert "unique" in ref
    assert lines[0].startswith("Index rebuild plan for shop: 14 tasks on 5 tables")
    assert "coupons_expiry_idx__rb" in text  # the warning is shown


def test_dry_run_order_respects_dependencies(plan):
    order = planner.ordered(plan)
    position = {i: n for n, i in enumerate(order)}
    for task, depends_on in plan.edges:
        assert position[depends_on] < position[task]
    assert sorted(order) == list(range(len(plan.tasks)))
