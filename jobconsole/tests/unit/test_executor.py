"""The index-rebuild executor, against a fake connection that answers the executor's
catalog queries from a scripted cluster state and records every statement sent."""

import psycopg
import pytest

from jobconsole import sql
from jobconsole.processors.base import StepError
from jobconsole.processors.index_rebuild import executor as ex

ORIGINAL = "CREATE INDEX orders_status_idx ON public.orders (status ASC) STORING (total)"
COPY = "CREATE INDEX orders_status_idx__rb ON public.orders (status ASC) STORING (total)"
HIDDEN = ORIGINAL + " NOT VISIBLE"
OLD_HIDDEN = (
    "CREATE INDEX orders_status_idx__rb_old ON public.orders (status ASC) STORING (total)"
    " NOT VISIBLE"
)
TABLE = ("shop", "public", "orders")


def _spec(**index):
    base = {
        "name": "orders_status_idx",
        "index_id": 2,
        "create_statement": ORIGINAL,
        "visibility": 1.0,
        "hinted_by_app": False,
        "bytes": 1000,
    }
    base.update(index)
    return {
        "kind": "index_rebuild",
        "action": "rebuild_index",
        "database": "shop",
        "schema": "public",
        "table_name": "orders",
        "table": "shop.public.orders",
        "table_id": 110,
        "index": base,
        "copy_name": base["name"] + "__rb",
        "old_name": base["name"] + "__rb_old",
    }


class FakeCursor:
    def __init__(self, rows):
        self._rows = list(rows)

    def fetchall(self):
        return self._rows

    def fetchone(self):
        return self._rows[0] if self._rows else None

    def __iter__(self):
        return iter(self._rows)


class FakeCluster:
    """A cluster's catalog as the executor sees it, plus a log of every statement."""

    def __init__(self, indexes, *, changes=(), jobs=(), options="", stores=None, database="shop"):
        self.indexes = list(indexes)
        self.changes = list(changes)
        self.jobs = list(jobs)
        self.options = options
        self.stores = stores if stores is not None else [(1, 1, 100, 50)]
        self.database = database
        self.log = []  # (connection number, statement, params)
        self.fail = {}  # statement -> exception to raise once
        self.connections = 0
        self.on_ddl = None

    def connect(self):
        self.connections += 1
        return FakeConn(self, self.connections)

    def ddl(self):
        return [s for _, s, _ in self.log if s.split()[0] in ("CREATE", "ALTER", "DROP")]


class FakeConn:
    def __init__(self, cluster, number):
        self.cluster = cluster
        self.number = number
        self.closed = False

    def __enter__(self):
        return self

    def __exit__(self, *exc):
        self.closed = True

    def execute(self, query, params=None):
        c = self.cluster
        c.log.append((self.number, query, params))
        if query in c.fail:
            raise c.fail.pop(query)
        answers = {
            sql.SQL_CURRENT_DATABASE: [(c.database,)],
            sql.SQL_EXEC_TABLE_INDEXES: c.indexes,
            sql.SQL_EXEC_SCHEMA_CHANGES: c.changes,
            sql.SQL_EXEC_INDEX_JOBS: c.jobs,
            sql.SQL_EXEC_TABLE_OPTIONS: [(c.options,)],
            sql.SQL_EXEC_STORE_SPACE: c.stores,
        }
        if query in answers:
            return FakeCursor(answers[query])
        if c.on_ddl:
            c.on_ddl(query)
        return FakeCursor([])


def _row(index_id, name, statement, visibility=1.0, kind="secondary"):
    return (index_id, name, kind, visibility, statement)


PK = _row(1, "orders_pkey", "CREATE UNIQUE INDEX orders_pkey ON public.orders (id ASC)", 1.0)


def _executor(cluster, **kwargs):
    return ex.IndexRebuildExecutor(cluster.connect, **kwargs)


# --- index definitions and statements ------------------------------------------------


def test_copy_statement_keeps_the_definition_and_qualifies_the_table():
    definition = sql.parse_create_index(
        'CREATE UNIQUE INDEX "Audit ts" ON app."Audit Log" (ts DESC) WHERE kind = \'a%b\''
        ":::STRING NOT VISIBLE"
    )
    assert sql.create_index_copy(definition, database="shop", copy_name="Audit ts__rb") == (
        'CREATE UNIQUE INDEX "Audit ts__rb" ON "shop"."app"."Audit Log" '
        "(ts DESC) WHERE kind = 'a%b':::STRING NOT VISIBLE"
    )


def test_copy_statement_for_inverted_and_hash_sharded_indexes():
    inverted = sql.parse_create_index("CREATE INVERTED INDEX i ON public.t (doc)")
    assert sql.create_index_copy(inverted, database="d", copy_name="i__rb") == (
        'CREATE INVERTED INDEX "i__rb" ON "d"."public"."t" (doc)'
    )
    sharded = sql.parse_create_index(
        "CREATE INDEX h ON public.t (k ASC) USING HASH WITH (bucket_count=8)"
    )
    assert sql.create_index_copy(sharded, database="d", copy_name="h__rb").endswith(
        "(k ASC) USING HASH WITH (bucket_count=8)"
    )


@pytest.mark.parametrize(
    "statement",
    [
        "CREATE TABLE t (a INT)",
        "CREATE INDEX i ON t (a)",  # no schema: not how CockroachDB prints it
        "DROP INDEX t@i",
        "",
    ],
)
def test_statements_the_console_cannot_copy_are_refused(statement):
    with pytest.raises(ValueError):
        sql.parse_create_index(statement)


def test_same_shape_ignores_only_the_name():
    a = sql.parse_create_index(ORIGINAL)
    assert a.same_shape(sql.parse_create_index(COPY))
    assert not a.same_shape(sql.parse_create_index(HIDDEN))
    assert not a.same_shape(
        sql.parse_create_index("CREATE INDEX x ON public.orders (status DESC) STORING (total)")
    )


def test_ddl_builders_quote_every_identifier():
    assert sql.rename_index(TABLE, "a", 'b"c') == (
        'ALTER INDEX "shop"."public"."orders"@"a" RENAME TO "b""c"'
    )
    assert sql.drop_index(TABLE, "a") == 'DROP INDEX "shop"."public"."orders"@"a" RESTRICT'
    assert sql.alter_index_visibility(TABLE, "a", 0.0) == (
        'ALTER INDEX "shop"."public"."orders"@"a" VISIBILITY 0.00'
    )
    assert sql.set_table_auto_stats(TABLE, False) == (
        'ALTER TABLE "shop"."public"."orders" SET (sql_stats_automatic_collection_enabled = false)'
    )
    assert sql.reset_table_auto_stats(TABLE) == (
        'ALTER TABLE "shop"."public"."orders" RESET (sql_stats_automatic_collection_enabled)'
    )
    with pytest.raises(ValueError):
        sql.alter_index_visibility(TABLE, "a", 1.5)


# --- where a task stands -------------------------------------------------------------


@pytest.mark.parametrize(
    ("indexes", "changes", "phase"),
    [
        ([PK, _row(2, "orders_status_idx", ORIGINAL)], [], ex.Phase.ORIGINAL),
        (
            [PK, _row(2, "orders_status_idx", ORIGINAL)],
            [("INDEX", "orders_status_idx__rb", "BACKFILLING", "ADD")],
            ex.Phase.BUILDING,
        ),
        (
            [PK, _row(2, "orders_status_idx", ORIGINAL), _row(9, "orders_status_idx__rb", COPY)],
            [],
            ex.Phase.COPIED,
        ),
        (
            [
                PK,
                _row(2, "orders_status_idx__rb_old", OLD_HIDDEN, 0.0),
                _row(9, "orders_status_idx", ORIGINAL),
            ],
            [],
            ex.Phase.SWAPPED,
        ),
        ([PK, _row(9, "orders_status_idx", ORIGINAL)], [], ex.Phase.DONE),
    ],
)
def test_phase_is_read_from_the_catalog(indexes, changes, phase):
    assert ex.observe_rows(_spec(), indexes, changes).phase is phase


def test_an_index_dropped_outside_the_console_is_an_error():
    with pytest.raises(StepError, match="no longer exists"):
        ex.observe_rows(_spec(), [PK], [])


def test_an_index_renamed_outside_the_console_is_an_error():
    with pytest.raises(StepError, match="renamed"):
        ex.observe_rows(_spec(), [PK, _row(2, "something_else", ORIGINAL)], [])


# --- step 1: check -------------------------------------------------------------------


def test_check_passes_on_an_untouched_index():
    cluster = FakeCluster([PK, _row(2, "orders_status_idx", ORIGINAL)])
    result = _executor(cluster).run_step(_spec(), "check")
    assert result.done
    assert cluster.ddl() == []


def test_check_refuses_a_definition_that_changed_since_the_plan():
    changed = "CREATE INDEX orders_status_idx ON public.orders (status DESC)"
    cluster = FakeCluster([PK, _row(2, "orders_status_idx", changed)])
    with pytest.raises(StepError, match="definition"):
        _executor(cluster).run_step(_spec(), "check")


def test_check_waits_for_another_schema_change_on_the_table():
    cluster = FakeCluster(
        [PK, _row(2, "orders_status_idx", ORIGINAL)],
        changes=[("COLUMN", "new_col", "WRITE_ONLY", "ADD")],
    )
    result = _executor(cluster).run_step(_spec(), "check")
    assert not result.done
    assert "new_col" in result.note


def test_check_waits_while_a_store_is_under_the_disk_floor():
    cluster = FakeCluster(
        [PK, _row(2, "orders_status_idx", ORIGINAL)],
        stores=[(1, 1, 1000, 500), (2, 2, 1000, 150)],
    )
    result = _executor(cluster, disk_free_floor=0.20).run_step(_spec(), "check")
    assert not result.done
    assert "store 2" in result.note


def test_check_refuses_the_wrong_database():
    cluster = FakeCluster([PK, _row(2, "orders_status_idx", ORIGINAL)], database="other")
    with pytest.raises(StepError, match="database"):
        _executor(cluster).run_step(_spec(), "check")


def test_check_after_the_copy_exists_is_already_done():
    cluster = FakeCluster(
        [PK, _row(2, "orders_status_idx", ORIGINAL), _row(9, "orders_status_idx__rb", COPY)],
        changes=[("COLUMN", "new_col", "WRITE_ONLY", "ADD")],
    )
    assert _executor(cluster).run_step(_spec(), "check").done


# --- step 2: create the copy ---------------------------------------------------------


def test_create_issues_one_copy_and_reports_its_job():
    cluster = FakeCluster(
        [PK, _row(2, "orders_status_idx", ORIGINAL)],
        jobs=[
            (
                77,
                "CREATE INDEX orders_status_idx__rb ON shop.public.orders (status ASC)",
                "succeeded",
            )
        ],
    )
    result = _executor(cluster).run_step(_spec(), "create_copy")
    assert cluster.ddl() == [
        'CREATE INDEX "orders_status_idx__rb" ON "shop"."public"."orders" '
        "(status ASC) STORING (total)"
    ]
    assert result.done
    assert result.job_ids == (77,)


def test_create_while_the_copy_is_building_waits_on_its_job():
    cluster = FakeCluster(
        [PK, _row(2, "orders_status_idx", ORIGINAL)],
        changes=[("INDEX", "orders_status_idx__rb", "BACKFILLING", "ADD")],
        jobs=[
            (77, "CREATE INDEX orders_status_idx__rb ON shop.public.orders (status ASC)", "paused")
        ],
    )
    result = _executor(cluster).run_step(_spec(), "create_copy")
    assert cluster.ddl() == []
    assert not result.done
    assert result.job_ids == (77,)


def test_jobs_on_a_same_named_index_of_another_table_are_not_ours():
    cluster = FakeCluster(
        [PK, _row(2, "orders_status_idx", ORIGINAL)],
        changes=[("INDEX", "orders_status_idx__rb", "BACKFILLING", "ADD")],
        jobs=[
            (5, "CREATE INDEX orders_status_idx__rb ON shop.public.archive (status ASC)", "running")
        ],
    )
    assert _executor(cluster).running_jobs(_spec()) == ()


def test_create_after_the_copy_exists_does_nothing():
    cluster = FakeCluster(
        [PK, _row(2, "orders_status_idx", ORIGINAL), _row(9, "orders_status_idx__rb", COPY)]
    )
    assert _executor(cluster).run_step(_spec(), "create_copy").done
    assert cluster.ddl() == []


# --- step 3: verify ------------------------------------------------------------------


def test_verify_accepts_a_matching_copy():
    cluster = FakeCluster(
        [PK, _row(2, "orders_status_idx", ORIGINAL), _row(9, "orders_status_idx__rb", COPY)]
    )
    assert _executor(cluster).run_step(_spec(), "verify").done


def test_verify_refuses_a_copy_that_differs():
    wrong = "CREATE INDEX orders_status_idx__rb ON public.orders (status ASC)"
    cluster = FakeCluster(
        [PK, _row(2, "orders_status_idx", ORIGINAL), _row(9, "orders_status_idx__rb", wrong)]
    )
    with pytest.raises(StepError, match="differs"):
        _executor(cluster).run_step(_spec(), "verify")


def test_verify_waits_while_the_copy_builds():
    cluster = FakeCluster(
        [PK, _row(2, "orders_status_idx", ORIGINAL)],
        changes=[("INDEX", "orders_status_idx__rb", "BACKFILLING", "ADD")],
    )
    assert not _executor(cluster).run_step(_spec(), "verify").done


def test_verify_without_a_copy_is_an_error():
    cluster = FakeCluster([PK, _row(2, "orders_status_idx", ORIGINAL)])
    with pytest.raises(StepError, match="copy"):
        _executor(cluster).run_step(_spec(), "verify")


# --- step 4: hide the old index ------------------------------------------------------


def test_hide_sets_the_old_index_not_visible_and_holds_one_window():
    cluster = FakeCluster(
        [PK, _row(2, "orders_status_idx", ORIGINAL), _row(9, "orders_status_idx__rb", COPY)]
    )
    result = _executor(cluster).run_step(_spec(), "hide_old")
    assert cluster.ddl() == [
        'ALTER INDEX "shop"."public"."orders"@"orders_status_idx" VISIBILITY 0.00'
    ]
    assert result.done and result.hold_for_health_window


def test_hide_is_skipped_for_an_index_that_was_never_visible():
    hidden_copy = COPY + " NOT VISIBLE"
    cluster = FakeCluster(
        [
            PK,
            _row(2, "orders_status_idx", HIDDEN, 0.0),
            _row(9, "orders_status_idx__rb", hidden_copy, 0.0),
        ]
    )
    spec = _spec(create_statement=HIDDEN, visibility=0.0)
    result = _executor(cluster).run_step(spec, "hide_old")
    assert result.done and not result.hold_for_health_window
    assert cluster.ddl() == []


def test_hide_again_after_a_crash_changes_nothing_but_still_holds():
    cluster = FakeCluster(
        [PK, _row(2, "orders_status_idx", HIDDEN, 0.0), _row(9, "orders_status_idx__rb", COPY)]
    )
    result = _executor(cluster).run_step(_spec(), "hide_old")
    assert cluster.ddl() == []
    assert result.done and result.hold_for_health_window


# --- step 5: swap --------------------------------------------------------------------


def test_swap_renames_both_in_one_serializable_transaction_in_its_own_session():
    cluster = FakeCluster(
        [PK, _row(2, "orders_status_idx", HIDDEN, 0.0), _row(9, "orders_status_idx__rb", COPY)]
    )
    _executor(cluster).run_step(_spec(), "swap")
    swap_conn = next(n for n, s, _ in cluster.log if s == sql.SQL_SWAP_SESSION_SETUP)
    statements = [s for n, s, _ in cluster.log if n == swap_conn]
    tail = statements[statements.index(sql.SQL_SWAP_SESSION_SETUP) :]
    assert tail == [
        "SET autocommit_before_ddl = false",
        "BEGIN TRANSACTION ISOLATION LEVEL SERIALIZABLE",
        'ALTER INDEX "shop"."public"."orders"@"orders_status_idx" RENAME TO '
        '"orders_status_idx__rb_old"',
        'ALTER INDEX "shop"."public"."orders"@"orders_status_idx__rb" RENAME TO '
        '"orders_status_idx"',
        "COMMIT",
    ]
    # The session that turned off DDL autocommit is used for nothing else afterwards.
    assert all(
        n != swap_conn
        for n, _, _ in cluster.log[cluster.log.index((swap_conn, "COMMIT", None)) + 1 :]
    )


def test_swap_retries_a_serialization_failure_after_rolling_back():
    cluster = FakeCluster(
        [PK, _row(2, "orders_status_idx", HIDDEN, 0.0), _row(9, "orders_status_idx__rb", COPY)]
    )
    cluster.fail[sql.SQL_COMMIT] = psycopg.errors.SerializationFailure("restart transaction")
    assert _executor(cluster).run_step(_spec(), "swap").done
    statements = [s for _, s, _ in cluster.log]
    assert statements.count(sql.SQL_ROLLBACK) == 1
    assert statements.count(sql.SQL_COMMIT) == 2


def test_swap_after_it_happened_does_nothing_and_holds_for_hinted_indexes():
    cluster = FakeCluster(
        [
            PK,
            _row(2, "orders_status_idx__rb_old", OLD_HIDDEN, 0.0),
            _row(9, "orders_status_idx", ORIGINAL),
        ]
    )
    result = _executor(cluster).run_step(_spec(hinted_by_app=True), "swap")
    assert result.done and result.hold_for_health_window
    assert cluster.ddl() == []


def test_swap_holds_one_window_for_hinted_indexes_only():
    rows = [PK, _row(2, "orders_status_idx", HIDDEN, 0.0), _row(9, "orders_status_idx__rb", COPY)]
    assert (
        _executor(FakeCluster(rows))
        .run_step(_spec(hinted_by_app=True), "swap")
        .hold_for_health_window
    )
    assert not _executor(FakeCluster(rows)).run_step(_spec(), "swap").hold_for_health_window


# --- step 6: drop the old index ------------------------------------------------------


def test_drop_removes_the_old_index():
    cluster = FakeCluster(
        [
            PK,
            _row(2, "orders_status_idx__rb_old", OLD_HIDDEN, 0.0),
            _row(9, "orders_status_idx", ORIGINAL),
        ]
    )
    assert _executor(cluster).run_step(_spec(), "drop_old").done
    assert cluster.ddl() == [
        'DROP INDEX "shop"."public"."orders"@"orders_status_idx__rb_old" RESTRICT'
    ]


def test_drop_blocked_by_a_dependency_leaves_it_hidden_for_a_person():
    cluster = FakeCluster(
        [
            PK,
            _row(2, "orders_status_idx__rb_old", OLD_HIDDEN, 0.0),
            _row(9, "orders_status_idx", ORIGINAL),
        ]
    )
    drop = sql.drop_index(TABLE, "orders_status_idx__rb_old")
    cluster.fail[drop] = psycopg.errors.DependentObjectsStillExist("in use as unique constraint")
    result = _executor(cluster).run_step(_spec(), "drop_old")
    assert result.done
    assert "orders_status_idx__rb_old" in result.manual_action
    assert "CASCADE" not in " ".join(cluster.ddl())


def test_drop_after_it_happened_does_nothing():
    cluster = FakeCluster([PK, _row(9, "orders_status_idx", ORIGINAL)])
    assert _executor(cluster).run_step(_spec(), "drop_old").done
    assert cluster.ddl() == []


# --- restore on stop -----------------------------------------------------------------


@pytest.mark.parametrize(
    "rows",
    [
        [PK, _row(2, "orders_status_idx", HIDDEN, 0.0), _row(9, "orders_status_idx__rb", COPY)],
        [
            PK,
            _row(2, "orders_status_idx__rb_old", OLD_HIDDEN, 0.0),
            _row(9, "orders_status_idx", ORIGINAL),
        ],
    ],
    ids=["before-swap", "after-swap"],
)
def test_restore_makes_the_hidden_old_index_visible_again(rows):
    cluster = FakeCluster(rows)
    notes = _executor(cluster).restore(_spec(visibility=0.5))
    assert len(cluster.ddl()) == 1
    assert cluster.ddl()[0].endswith("VISIBILITY 0.50")
    assert notes


def test_restore_with_nothing_changed_does_nothing():
    cluster = FakeCluster([PK, _row(2, "orders_status_idx", ORIGINAL)])
    assert _executor(cluster).restore(_spec()) == []
    assert cluster.ddl() == []


# --- statistics graph tasks ----------------------------------------------------------


def _stats_spec(action, restore):
    spec = _spec()
    spec.pop("index")
    return spec | {"action": action, "restore": restore}


def test_steps_per_action():
    e = _executor(FakeCluster([]))
    assert e.steps(_spec()) == ("check", "create_copy", "verify", "hide_old", "swap", "drop_old")
    assert e.steps(_stats_spec("stats_off", "reset")) == ("stats_off",)
    assert e.steps(_stats_spec("stats_restore", "reset")) == ("stats_restore",)


def test_stats_off_sets_the_table_option():
    cluster = FakeCluster([], options="")
    assert _executor(cluster).run_step(_stats_spec("stats_off", "reset"), "stats_off").done
    assert cluster.ddl() == [sql.set_table_auto_stats(TABLE, False)]


def test_stats_off_when_already_off_does_nothing():
    cluster = FakeCluster([], options="sql_stats_automatic_collection_enabled=false")
    assert _executor(cluster).run_step(_stats_spec("stats_off", "reset"), "stats_off").done
    assert cluster.ddl() == []


@pytest.mark.parametrize(
    ("restore", "statement"),
    [
        ("reset", sql.reset_table_auto_stats(TABLE)),
        ("true", sql.set_table_auto_stats(TABLE, True)),
    ],
)
def test_stats_restore_puts_back_the_exact_original_form(restore, statement):
    cluster = FakeCluster([], options="sql_stats_automatic_collection_enabled=false")
    spec = _stats_spec("stats_restore", restore)
    assert _executor(cluster).run_step(spec, "stats_restore").done
    assert cluster.ddl() == [statement]


@pytest.mark.parametrize(
    ("restore", "options"),
    [("reset", ""), ("true", "sql_stats_automatic_collection_enabled=true")],
)
def test_stats_restore_when_already_restored_does_nothing(restore, options):
    cluster = FakeCluster([], options=options)
    assert _executor(cluster).run_step(_stats_spec("stats_restore", restore), "stats_restore").done
    assert cluster.ddl() == []


def test_stop_restores_the_table_option_from_either_graph_task():
    for action in ("stats_off", "stats_restore"):
        cluster = FakeCluster([], options="sql_stats_automatic_collection_enabled=false")
        _executor(cluster).restore(_stats_spec(action, "reset"))
        assert cluster.ddl() == [sql.reset_table_auto_stats(TABLE)]


def test_unknown_steps_are_refused():
    with pytest.raises(ValueError):
        _executor(FakeCluster([])).run_step(_spec(), "stats_off")


def test_every_step_closes_its_connection():
    opened = []
    cluster = FakeCluster(
        [PK, _row(2, "orders_status_idx", ORIGINAL), _row(9, "orders_status_idx__rb", COPY)]
    )

    def connect():
        conn = FakeCluster.connect(cluster)
        opened.append(conn)
        return conn

    e = ex.IndexRebuildExecutor(connect)
    for step in ("check", "create_copy", "verify", "hide_old", "swap"):
        e.run_step(_spec(), step)
    assert opened and all(c.closed for c in opened)


def test_our_own_build_is_not_counted_as_another_schema_change():
    observed = ex.observe_rows(
        _spec(),
        [PK, _row(2, "orders_status_idx", ORIGINAL)],
        [
            ("INDEX", "orders_status_idx__rb", "BACKFILLING", "ADD"),
            ("INDEX", "crdb_internal_index_12_name_placeholder", "DELETE_ONLY", "ADD"),
            ("COLUMN", "new_col", "WRITE_ONLY", "ADD"),
        ],
    )
    assert observed.other_changes == ("column new_col (write_only, add)",)
