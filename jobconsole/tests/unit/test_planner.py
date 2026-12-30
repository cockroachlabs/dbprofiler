"""The index-rebuild planner, driven by recorded, synthetic catalog fixtures."""

import csv
from pathlib import Path

import pytest

from jobconsole.controller.loop import LoopPolicy
from jobconsole.processors.base import FINAL_HEALTH_WINDOW_SECONDS, HEALTH_WINDOW_SECONDS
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
        foreign_keys=_rows("foreign_keys.csv"),
        index_dependents=_rows("index_dependents.csv"),
    )


@pytest.fixture
def plan():
    return planner.plan(_catalog())


def _tables(plan):
    return {t.spec["table"]: t for t in plan.tasks}


def _by_index(plan):
    """Index name -> that index's entry in its table task's spec."""
    return {e["index"]["name"]: e for t in plan.tasks for e in t.spec["indexes"]}


def _table_of(plan):
    """Index name -> the table task that rebuilds it."""
    return {e["index"]["name"]: t for t in plan.tasks for e in t.spec["indexes"]}


# --- one task per table --------------------------------------------------------------


def test_one_task_per_table_covering_every_secondary_index_and_no_primary_keys(plan):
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
    # sessions has only a primary key: nothing to rebuild, no task.
    assert sorted(_tables(plan)) == sorted(
        [
            "shop.public.orders",
            "shop.public.line_items",
            "shop.public.customers",
            "shop.public.coupons",
            'shop.app."Audit Log"',
        ]
    )
    assert all(t.kind == "index_rebuild" for t in plan.tasks)
    assert all(t.spec["action"] == "rebuild_table" for t in plan.tasks)
    assert plan.edges == []


def test_a_table_task_rebuilds_its_indexes_largest_first(plan):
    line_items = _tables(plan)["shop.public.line_items"]
    names = [e["index"]["name"] for e in line_items.spec["indexes"]]
    assert names == ["line_items_sku_idx", "line_items_ref_key"]
    assert line_items.name == "rebuild 2 indexes on shop.public.line_items"
    orders = _tables(plan)["shop.public.orders"]
    names = [e["index"]["name"] for e in orders.spec["indexes"]]
    assert names == ["orders_status_idx", "orders_customer_id_idx", "orders_open_idx"]
    assert _tables(plan)['shop.app."Audit Log"'].name == 'rebuild 1 index on shop.app."Audit Log"'


def test_an_index_a_view_or_function_names_is_not_planned_but_reported(plan):
    # Renaming it, which the swap does, is refused while anything names it.
    assert "orders_placed_idx" not in _by_index(plan)
    [warning] = [w for w in plan.warnings if "orders_placed_idx" in w]
    assert "shop.public.orders_by_customer" in warning
    assert "1 other view or function" in warning


def test_each_index_records_the_foreign_keys_that_reference_it(plan):
    entries = _by_index(plan)
    assert entries["customers_email_key"]["referenced_by"] == [
        {"table": "billing.public.invoices", "constraint": "invoices_email_fkey"},
        {"table": "shop.public.orders", "constraint": "orders_customer_email_fkey"},
    ]
    assert entries["coupons_code_key"]["referenced_by"] == [
        {"table": "shop.public.redemptions", "constraint": "redemptions_code_fkey"}
    ]
    assert entries["line_items_ref_key"]["referenced_by"] == []


def test_a_copy_left_by_an_earlier_run_is_not_planned_but_reported(plan):
    assert "coupons_expiry_idx__rb" not in _by_index(plan)
    assert any("coupons_expiry_idx__rb" in w for w in plan.warnings)


def test_every_task_holds_its_table_as_resource_key(plan):
    for t in plan.tasks:
        assert t.resource_keys == (f"table:{t.spec['table_id']}",)


def test_impact_json_carries_the_table_and_each_index_definition(plan):
    spec = _tables(plan)["shop.public.orders"].spec
    assert spec["kind"] == "index_rebuild"
    assert spec["table"] == "shop.public.orders"
    assert spec["database"] == "shop"
    assert spec["schema"] == "public"
    assert spec["table_name"] == "orders"
    assert spec["table_id"] == 110
    entry = _by_index(plan)["orders_status_idx"]
    assert entry["copy_name"] == "orders_status_idx__rb"
    assert entry["old_name"] == "orders_status_idx__rb_old"
    assert entry["index"] == {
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
    entries = _by_index(plan)
    assert entries["orders_open_idx"]["index"]["partial"] is True
    assert entries["line_items_ref_key"]["index"]["unique"] is True
    assert entries["customers_name_idx"]["index"]["visibility"] == 0.0
    assert entries["coupons_expiry_idx"]["index"]["sharded"] is True
    assert entries["coupons_expiry_idx"]["index"]["visibility"] == 0.5


# --- sizes ---------------------------------------------------------------------------


def test_each_index_is_sized_from_span_stats(plan):
    entry = _by_index(plan)["orders_status_idx"]
    assert _table_of(plan)["orders_status_idx"].spec["table_bytes"] == 30 * GB
    assert entry["sizing"]["work_bytes"] == 30 * GB + 1_200_000_000
    assert entry["sizing"]["size_class"] == "huge"
    assert entry["sizing"]["reason"] == "scans 30.0 GB table, writes 1.2 GB index"


def test_a_table_task_sums_the_work_and_keeps_the_largest_index_on_disk(plan):
    orders = _tables(plan)["shop.public.orders"]
    entries = orders.spec["indexes"]
    sizing = orders.spec["sizing"]
    assert sizing["work_bytes"] == sum(e["sizing"]["work_bytes"] for e in entries)
    assert sizing["est_seconds"] == sum(e["sizing"]["est_seconds"] for e in entries)
    # The indexes are rebuilt one at a time and each old copy is dropped before the
    # next build, so the most extra disk at once is the largest index.
    assert sizing["disk_bytes"] == 1_200_000_000
    assert sizing["backfill"] is True
    assert sizing["reason"] == "3 index rebuilds; largest scans 30.0 GB table, writes 1.2 GB index"
    assert orders.priority == sizing["work_bytes"]


def test_a_table_task_runs_in_the_lane_of_its_largest_index(plan):
    tables = _tables(plan)
    assert tables["shop.public.orders"].size_class == "huge"
    assert tables["shop.public.orders"].spec["sizing"]["size_class"] == "huge"
    assert tables["shop.public.line_items"].size_class == "large"
    assert tables["shop.public.coupons"].size_class == "small"


def test_row_counts_only_when_statistics_exist(plan):
    tables = _tables(plan)
    assert tables["shop.public.orders"].spec["has_stats"] is True
    assert tables["shop.public.orders"].spec["row_count"] == 90_000_000
    # An estimated row count of 0 is what the catalog shows for a table with no
    # statistics; the planner never counts rows to find out.
    assert tables["shop.public.customers"].spec["has_stats"] is False
    assert tables["shop.public.customers"].spec["row_count"] is None


def test_missing_span_stats_size_as_zero_and_warn():
    catalog = planner.parse_catalog(
        tables=_rows("tables.csv"),
        indexes=_rows("table_indexes.csv"),
        span_stats=[r for r in _rows("span_stats.csv") if r["table_id"] != "114"],
        hinted_queries=[],
        cluster_auto_stats=True,
    )
    result = planner.plan(catalog)
    assert _tables(result)['shop.app."Audit Log"'].spec["table_bytes"] == 0
    assert any("Audit Log" in w and "span statistics" in w for w in result.warnings)


def test_largest_table_first(plan):
    work = [t.spec["sizing"]["work_bytes"] for t in plan.tasks]
    assert work == sorted(work, reverse=True)
    assert [t.priority for t in plan.tasks] == sorted(
        (t.priority for t in plan.tasks), reverse=True
    )


# --- hinted indexes ------------------------------------------------------------------


def test_hinted_indexes_are_flagged_from_statement_statistics(plan):
    hinted = sorted(n for n, e in _by_index(plan).items() if e["index"]["hinted_by_app"])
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


# --- automatic statistics around a table's rebuilds -----------------------------------


def _auto_stats(plan, table):
    return _tables(plan)[table].spec["auto_stats"]


def test_large_tables_with_two_or_more_indexes_turn_auto_stats_off_inside_the_task(plan):
    assert _auto_stats(plan, "shop.public.orders")["turn_off"] is True
    assert _auto_stats(plan, "shop.public.line_items")["turn_off"] is True


def test_auto_stats_left_alone_for_small_tables_single_indexes_or_already_off(plan):
    assert _auto_stats(plan, "shop.public.coupons") == {"turn_off": False, "restore": None}
    assert _auto_stats(plan, 'shop.app."Audit Log"') == {"turn_off": False, "restore": None}
    assert _auto_stats(plan, "shop.public.customers") == {"turn_off": False, "restore": None}
    assert any("customers" in w and "already off" in w for w in plan.warnings) is False
    assert any("customers" in n and "already off" in n for n in plan.notes)


def test_restore_records_the_exact_original_form(plan):
    # orders never set the table option: restore with RESET.
    assert _auto_stats(plan, "shop.public.orders")["restore"] == "reset"
    # line_items set it explicitly to true: restore that explicit value.
    assert _auto_stats(plan, "shop.public.line_items")["restore"] == "true"


def test_cluster_wide_automatic_statistics_off_means_no_table_turns_it_off():
    catalog = planner.parse_catalog(
        tables=_rows("tables.csv"),
        indexes=_rows("table_indexes.csv"),
        span_stats=_rows("span_stats.csv"),
        hinted_queries=[],
        cluster_auto_stats=False,
    )
    result = planner.plan(catalog)
    assert all(not t.spec["auto_stats"]["turn_off"] for t in result.tasks)
    assert any("cluster" in n for n in result.notes)


# --- dry-run output ------------------------------------------------------------------


def test_dry_run_lists_every_table_task_with_its_indexes_flags_and_eta(plan):
    text = planner.render_plan(plan)
    lines = text.splitlines()
    numbered = [line for line in lines if line[:3].strip().rstrip(".").isdigit()]
    assert len(numbered) == len(plan.tasks)
    assert lines[0].startswith("Index rebuild plan for shop: 10 indexes on 5 tables")
    orders = lines.index(next(line for line in numbered if "shop.public.orders" in line))
    assert "huge" in lines[orders]
    # Under the task line: auto stats off, each index in order, then the restore.
    assert "auto stats off" in lines[orders + 1]
    status = lines[orders + 2]
    assert "orders_status_idx" in status
    assert "31.2 GB" in status
    assert "hinted" in status
    assert "~" in status  # an ETA
    assert "orders_customer_id_idx" in lines[orders + 3]
    assert "orders_open_idx" in lines[orders + 4]
    assert "RESET" in lines[orders + 5]
    ref = next(line for line in lines if "line_items_ref_key" in line)
    assert "unique" in ref
    email = next(line for line in lines if "customers_email_key" in line)
    assert "unique, 2 foreign keys" in email
    code = next(line for line in lines if "coupons_code_key" in line)
    assert "1 foreign key" in code
    coupons = lines.index(next(line for line in numbered if "shop.public.coupons" in line))
    assert "auto stats" not in lines[coupons + 1]
    assert "coupons_expiry_idx__rb" in text  # the warning is shown


def test_each_index_records_the_health_windows_it_holds(plan):
    # hide_old holds one window unless the index was never visible; a hinted index
    # holds a second one after the swap.
    entries = _by_index(plan)
    assert entries["orders_status_idx"]["health_windows"] == 2  # hinted
    assert entries["orders_customer_id_idx"]["health_windows"] == 1
    assert entries["customers_name_idx"]["health_windows"] == 0  # not visible
    assert entries["coupons_expiry_idx"]["health_windows"] == 1  # partly visible
    assert _tables(plan)["shop.public.orders"].spec["health_windows"] == 4
    assert _tables(plan)["shop.public.customers"].spec["health_windows"] == 1


def test_dry_run_eta_counts_health_windows(plan):
    # Every window but a table's last is the short one; its last is the long one.
    windows = sum(t.spec["health_windows"] for t in plan.tasks)
    tables = sum(1 for t in plan.tasks if t.spec["health_windows"])
    building = sum(t.spec["sizing"]["est_seconds"] for t in plan.tasks)
    text = planner.render_plan(plan, health_window_seconds=120, final_health_window_seconds=600)
    first = text.splitlines()[0]
    total = planner._duration(building + (windows - tables) * 120 + tables * 600)
    assert f"about {total} if run one at a time" in first
    between, final = planner._duration(120), planner._duration(600)
    assert (
        f"{windows} health windows ({between} between a table's indexes, {final} after its last)"
        in text
    )
    orders = next(line for line in text.splitlines() if "shop.public.orders" in line)
    spec = _tables(plan)["shop.public.orders"].spec
    assert f"~{planner._duration(spec['sizing']['est_seconds'] + 3 * 120 + 600)}" in orders
    assert "4 health windows" in orders


def test_dry_run_eta_uses_the_controller_windows_by_default(plan):
    windows = sum(t.spec["health_windows"] for t in plan.tasks)
    tables = sum(1 for t in plan.tasks if t.spec["health_windows"])
    building = sum(t.spec["sizing"]["est_seconds"] for t in plan.tasks)
    waiting = int((windows - tables) * HEALTH_WINDOW_SECONDS + tables * FINAL_HEALTH_WINDOW_SECONDS)
    total = planner._duration(building + waiting)
    assert f"about {total} if run one at a time" in planner.render_plan(plan)
    assert LoopPolicy().health_window_seconds == HEALTH_WINDOW_SECONDS == 60.0
    assert LoopPolicy().final_health_window_seconds == FINAL_HEALTH_WINDOW_SECONDS == 300.0


def test_dry_run_order_is_priority_order(plan):
    order = planner.ordered(plan)
    assert order == list(range(len(plan.tasks)))
