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


@pytest.fixture(autouse=True)
def _no_retry_waits(monkeypatch):
    monkeypatch.setattr(ex, "_retry_delay", lambda attempt: 0.0)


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
        "database": "shop",
        "schema": "public",
        "table_name": "orders",
        "table": "shop.public.orders",
        "table_id": 110,
        "index": base,
        "copy_name": base["name"] + "__rb",
        "old_name": base["name"] + "__rb_old",
    }


def _task(*views, turn_off=False, restore=None):
    """A table task holding the given per-index views, in order."""
    first = views[0]
    table = {k: v for k, v in first.items() if k not in ("index", "copy_name", "old_name")}
    return table | {
        "action": "rebuild_table",
        "indexes": [
            {"index": v["index"], "copy_name": v["copy_name"], "old_name": v["old_name"]}
            for v in views
        ],
        "auto_stats": {"turn_off": turn_off, "restore": restore if turn_off else None},
    }


def _one(**index):
    """A table task that rebuilds one index."""
    return _task(_spec(**index))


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
        self.fks = []  # foreign keys pointing at the table, as SQL_EXEC_INBOUND_FKS gives
        self.dependents = []  # views and functions naming an index

    def connect(self):
        self.connections += 1
        return FakeConn(self, self.connections)

    def ddl(self):
        return [s for _, s, _ in self.log if s.split()[0] in ("CREATE", "ALTER", "DROP")]


class FakeInfo:
    def __init__(self):
        self.transaction_status = psycopg.pq.TransactionStatus.IDLE


class FakeConn:
    """An autocommit connection. It tracks the transaction state as CockroachDB does
    with autocommit_before_ddl off: a failed COMMIT ends the transaction, a failed
    statement leaves it aborted, and COMMIT or ROLLBACK with no transaction open is an
    error (NoActiveSqlTransaction)."""

    def __init__(self, cluster, number):
        self.cluster = cluster
        self.number = number
        self.closed = False
        self.info = FakeInfo()

    def __enter__(self):
        return self

    def __exit__(self, *exc):
        self.closed = True

    def execute(self, query, params=None):
        c = self.cluster
        c.log.append((self.number, query, params))
        status = psycopg.pq.TransactionStatus
        in_txn = self.info.transaction_status != status.IDLE
        if query in (sql.SQL_COMMIT, sql.SQL_ROLLBACK) and not in_txn:
            raise psycopg.errors.NoActiveSqlTransaction("there is no transaction in progress")
        if query in c.fail:
            error = c.fail.pop(query)
            if query == sql.SQL_COMMIT:
                self.info.transaction_status = status.IDLE
            elif in_txn:
                self.info.transaction_status = status.INERROR
            raise error
        if query == sql.SQL_BEGIN_SERIALIZABLE:
            self.info.transaction_status = status.INTRANS
        elif query in (sql.SQL_COMMIT, sql.SQL_ROLLBACK):
            self.info.transaction_status = status.IDLE
        answers = {
            sql.SQL_CURRENT_DATABASE: [(c.database,)],
            sql.SQL_EXEC_TABLE_INDEXES: c.indexes,
            sql.SQL_EXEC_SCHEMA_CHANGES: c.changes,
            sql.SQL_EXEC_INDEX_JOBS: c.jobs,
            sql.SQL_EXEC_TABLE_OPTIONS: [(c.options,)],
            sql.SQL_EXEC_STORE_SPACE: c.stores,
            sql.SQL_EXEC_INBOUND_FKS: c.fks,
            sql.SQL_EXEC_INDEX_DEPENDENTS: c.dependents,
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
    result = _executor(cluster).run_step(_one(), "1:check")
    assert result.done
    assert cluster.ddl() == []


def test_check_refuses_a_definition_that_changed_since_the_plan():
    changed = "CREATE INDEX orders_status_idx ON public.orders (status DESC)"
    cluster = FakeCluster([PK, _row(2, "orders_status_idx", changed)])
    with pytest.raises(StepError, match="definition"):
        _executor(cluster).run_step(_one(), "1:check")


def test_check_waits_for_another_schema_change_on_the_table():
    cluster = FakeCluster(
        [PK, _row(2, "orders_status_idx", ORIGINAL)],
        changes=[("COLUMN", "new_col", "WRITE_ONLY", "ADD")],
    )
    result = _executor(cluster).run_step(_one(), "1:check")
    assert not result.done
    assert "new_col" in result.note


def test_check_waits_while_a_store_is_under_the_disk_floor():
    cluster = FakeCluster(
        [PK, _row(2, "orders_status_idx", ORIGINAL)],
        stores=[(1, 1, 1000, 500), (2, 2, 1000, 150)],
    )
    result = _executor(cluster, disk_free_floor=0.20).run_step(_one(), "1:check")
    assert not result.done
    assert "store 2" in result.note


def test_check_refuses_the_wrong_database():
    cluster = FakeCluster([PK, _row(2, "orders_status_idx", ORIGINAL)], database="other")
    with pytest.raises(StepError, match="database"):
        _executor(cluster).run_step(_one(), "1:check")


def test_check_after_the_copy_exists_is_already_done():
    cluster = FakeCluster(
        [PK, _row(2, "orders_status_idx", ORIGINAL), _row(9, "orders_status_idx__rb", COPY)],
        changes=[("COLUMN", "new_col", "WRITE_ONLY", "ADD")],
    )
    assert _executor(cluster).run_step(_one(), "1:check").done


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
    result = _executor(cluster).run_step(_one(), "1:create_copy")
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
    result = _executor(cluster).run_step(_one(), "1:create_copy")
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
    assert _executor(cluster).running_jobs(_one()) == ()


def test_create_after_the_copy_exists_does_nothing():
    cluster = FakeCluster(
        [PK, _row(2, "orders_status_idx", ORIGINAL), _row(9, "orders_status_idx__rb", COPY)]
    )
    assert _executor(cluster).run_step(_one(), "1:create_copy").done
    assert cluster.ddl() == []


# --- step 3: verify ------------------------------------------------------------------


def test_verify_accepts_a_matching_copy():
    cluster = FakeCluster(
        [PK, _row(2, "orders_status_idx", ORIGINAL), _row(9, "orders_status_idx__rb", COPY)]
    )
    assert _executor(cluster).run_step(_one(), "1:verify").done


def test_verify_refuses_a_copy_that_differs():
    wrong = "CREATE INDEX orders_status_idx__rb ON public.orders (status ASC)"
    cluster = FakeCluster(
        [PK, _row(2, "orders_status_idx", ORIGINAL), _row(9, "orders_status_idx__rb", wrong)]
    )
    with pytest.raises(StepError, match="differs"):
        _executor(cluster).run_step(_one(), "1:verify")


def test_verify_waits_while_the_copy_builds():
    cluster = FakeCluster(
        [PK, _row(2, "orders_status_idx", ORIGINAL)],
        changes=[("INDEX", "orders_status_idx__rb", "BACKFILLING", "ADD")],
    )
    assert not _executor(cluster).run_step(_one(), "1:verify").done


def test_verify_without_a_copy_is_an_error():
    cluster = FakeCluster([PK, _row(2, "orders_status_idx", ORIGINAL)])
    with pytest.raises(StepError, match="copy"):
        _executor(cluster).run_step(_one(), "1:verify")


# --- step 4: hide the old index ------------------------------------------------------


def test_hide_sets_the_old_index_not_visible_and_holds_one_window():
    cluster = FakeCluster(
        [PK, _row(2, "orders_status_idx", ORIGINAL), _row(9, "orders_status_idx__rb", COPY)]
    )
    result = _executor(cluster).run_step(_one(), "1:hide_old")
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
    spec = _one(create_statement=HIDDEN, visibility=0.0)
    result = _executor(cluster).run_step(spec, "1:hide_old")
    assert result.done and not result.hold_for_health_window
    assert cluster.ddl() == []


def test_hide_again_after_a_crash_changes_nothing_but_still_holds():
    cluster = FakeCluster(
        [PK, _row(2, "orders_status_idx", HIDDEN, 0.0), _row(9, "orders_status_idx__rb", COPY)]
    )
    result = _executor(cluster).run_step(_one(), "1:hide_old")
    assert cluster.ddl() == []
    assert result.done and result.hold_for_health_window


# --- step 5: swap --------------------------------------------------------------------


def test_swap_renames_both_in_one_serializable_transaction_in_its_own_session():
    cluster = FakeCluster(
        [PK, _row(2, "orders_status_idx", HIDDEN, 0.0), _row(9, "orders_status_idx__rb", COPY)]
    )
    _executor(cluster).run_step(_one(), "1:swap")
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
    assert _executor(cluster).run_step(_one(), "1:swap").done
    statements = [s for _, s, _ in cluster.log]
    # The failed COMMIT already ended the transaction: a ROLLBACK then would raise
    # NoActiveSqlTransaction and hide the retry.
    assert statements.count(sql.SQL_ROLLBACK) == 0
    assert statements.count(sql.SQL_COMMIT) == 2


def test_swap_retries_a_serialization_failure_inside_the_transaction():
    cluster = FakeCluster(
        [PK, _row(2, "orders_status_idx", HIDDEN, 0.0), _row(9, "orders_status_idx__rb", COPY)]
    )
    rename = sql.rename_index(
        ("shop", "public", "orders"), "orders_status_idx", "orders_status_idx__rb_old"
    )
    cluster.fail[rename] = psycopg.errors.SerializationFailure("restart transaction")
    assert _executor(cluster).run_step(_one(), "1:swap").done
    statements = [s for _, s, _ in cluster.log]
    assert statements.count(sql.SQL_ROLLBACK) == 1
    assert statements.count(sql.SQL_COMMIT) == 1


def test_swap_after_it_happened_does_nothing_and_holds_for_hinted_indexes():
    cluster = FakeCluster(
        [
            PK,
            _row(2, "orders_status_idx__rb_old", OLD_HIDDEN, 0.0),
            _row(9, "orders_status_idx", ORIGINAL),
        ]
    )
    result = _executor(cluster).run_step(_one(hinted_by_app=True), "1:swap")
    assert result.done and result.hold_for_health_window
    assert cluster.ddl() == []


def test_swap_holds_one_window_for_hinted_indexes_only():
    rows = [PK, _row(2, "orders_status_idx", HIDDEN, 0.0), _row(9, "orders_status_idx__rb", COPY)]
    assert (
        _executor(FakeCluster(rows))
        .run_step(_one(hinted_by_app=True), "1:swap")
        .hold_for_health_window
    )
    assert not _executor(FakeCluster(rows)).run_step(_one(), "1:swap").hold_for_health_window


# --- step 6: drop the old index ------------------------------------------------------


def test_drop_removes_the_old_index():
    cluster = FakeCluster(
        [
            PK,
            _row(2, "orders_status_idx__rb_old", OLD_HIDDEN, 0.0),
            _row(9, "orders_status_idx", ORIGINAL),
        ]
    )
    assert _executor(cluster).run_step(_one(), "1:drop_old").done
    assert cluster.ddl() == [
        'DROP INDEX "shop"."public"."orders"@"orders_status_idx__rb_old" RESTRICT'
    ]


SWAPPED = [
    PK,
    _row(2, "orders_status_idx__rb_old", OLD_HIDDEN, 0.0),
    _row(9, "orders_status_idx", ORIGINAL),
]
RESTRICT = 'DROP INDEX "shop"."public"."orders"@"orders_status_idx__rb_old" RESTRICT'
CASCADE = 'DROP INDEX "shop"."public"."orders"@"orders_status_idx__rb_old" CASCADE'


def _fk(index_id, name="line_items_order_fkey", table="line_items", table_id=111):
    return (table_id, name, index_id, "shop", "public", table)


def _refused(**kwargs):
    """A swapped cluster whose plain DROP of the old index is refused."""
    cluster = FakeCluster(SWAPPED, **kwargs)
    cluster.fail[RESTRICT] = psycopg.errors.DependentObjectsStillExist(
        "index is in use as unique constraint"
    )
    return cluster


def _session(cluster):
    """The statements sent on the connection that ran the CASCADE."""
    [number] = {n for n, s, _ in cluster.log if s == CASCADE} or {None}
    if number is None:
        number = max(n for n, _, _ in cluster.log)
    return [s for n, s, _ in cluster.log if n == number]


def test_a_refused_drop_is_retried_with_a_cascade_that_moves_every_foreign_key():
    cluster = _refused()
    cluster.fks = [_fk(2), _fk(2, "orders_parent_fkey", "orders", 110)]

    def cascade(query):
        if query == CASCADE:  # the foreign keys now resolve to the copy
            cluster.fks = [_fk(9), _fk(9, "orders_parent_fkey", "orders", 110)]

    cluster.on_ddl = cascade
    result = _executor(cluster).run_step(_one(), "1:drop_old")
    assert result.done and not result.manual_action
    assert "2 foreign keys" in result.note
    assert _session(cluster) == [
        sql.SQL_SWAP_SESSION_SETUP,
        sql.SQL_BEGIN_SERIALIZABLE,
        sql.SQL_EXEC_INDEX_DEPENDENTS,
        sql.SQL_EXEC_INBOUND_FKS,
        CASCADE,
        sql.SQL_EXEC_INBOUND_FKS,
        sql.SQL_COMMIT,
    ]


def test_a_cascade_with_no_foreign_keys_drops_the_index():
    # A unique index declared in CREATE TABLE refuses a plain DROP even with none.
    cluster = _refused()
    result = _executor(cluster).run_step(_one(), "1:drop_old")
    assert result.done and not result.manual_action
    assert CASCADE in cluster.ddl()
    assert sql.SQL_COMMIT in _session(cluster)


@pytest.mark.parametrize(
    "after",
    [
        [],  # dropped
        [_fk(2)],  # still on the old index: the drop would leave it nothing
    ],
    ids=["dropped", "not-moved"],
)
def test_a_cascade_that_would_lose_a_foreign_key_is_rolled_back(after):
    cluster = _refused()
    cluster.fks = [_fk(2)]

    def cascade(query):
        if query == CASCADE:
            cluster.fks = after

    cluster.on_ddl = cascade
    result = _executor(cluster).run_step(_one(), "1:drop_old")
    assert result.done
    assert "shop.public.line_items.line_items_order_fkey" in result.manual_action
    assert "orders_status_idx__rb_old" in result.manual_action
    session = _session(cluster)
    assert session[-1] == sql.SQL_ROLLBACK
    assert sql.SQL_COMMIT not in session


def test_no_cascade_while_a_view_or_function_names_the_old_index():
    cluster = _refused()
    cluster.dependents = [(160, "shop", "public", "status_report")]
    result = _executor(cluster).run_step(_one(), "1:drop_old")
    assert result.done
    assert "shop.public.status_report" in result.manual_action
    assert CASCADE not in cluster.ddl()
    assert _session(cluster)[-1] == sql.SQL_ROLLBACK


def test_a_cascade_whose_commit_fails_to_serialize_is_retried():
    # Seen on a busy cluster: the CASCADE's COMMIT fails, which ends the transaction.
    # The ROLLBACK that used to follow raised NoActiveSqlTransaction and hid the real
    # error, and the step failed instead of retrying.
    cluster = _refused()
    cluster.fail[sql.SQL_COMMIT] = psycopg.errors.SerializationFailure("restart transaction")
    result = _executor(cluster).run_step(_one(), "1:drop_old")
    assert result.done and not result.manual_action
    session = _session(cluster)
    assert session.count(CASCADE) == 2
    assert session.count(sql.SQL_COMMIT) == 2
    assert sql.SQL_ROLLBACK not in session


def test_a_cascade_commit_error_that_cannot_be_retried_is_raised_as_itself():
    cluster = _refused()
    cluster.fail[sql.SQL_COMMIT] = psycopg.errors.QueryCanceled("query execution canceled")
    with pytest.raises(psycopg.errors.QueryCanceled):
        _executor(cluster).run_step(_one(), "1:drop_old")
    assert sql.SQL_ROLLBACK not in _session(cluster)


def test_a_cascade_statement_error_rolls_back_and_raises_as_itself():
    cluster = _refused()
    cluster.fail[CASCADE] = psycopg.errors.QueryCanceled("query execution canceled")
    with pytest.raises(psycopg.errors.QueryCanceled):
        _executor(cluster).run_step(_one(), "1:drop_old")
    assert _session(cluster)[-1] == sql.SQL_ROLLBACK


def test_a_cascade_gives_up_after_repeated_serialization_failures():
    cluster = _refused()

    class CommitAlwaysFails(dict):
        def __contains__(self, key):
            return key == sql.SQL_COMMIT or dict.__contains__(self, key)

        def pop(self, key, *default):
            if key == sql.SQL_COMMIT:
                return psycopg.errors.SerializationFailure("restart transaction")
            return dict.pop(self, key, *default)

    cluster.fail = CommitAlwaysFails(cluster.fail)
    with pytest.raises(psycopg.errors.SerializationFailure):
        _executor(cluster).run_step(_one(), "1:drop_old")
    session = _session(cluster)
    assert session.count(sql.SQL_COMMIT) == ex.SWAP_ATTEMPTS
    assert sql.SQL_ROLLBACK not in session


def test_drop_after_it_happened_does_nothing():
    cluster = FakeCluster([PK, _row(9, "orders_status_idx", ORIGINAL)])
    assert _executor(cluster).run_step(_one(), "1:drop_old").done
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
    notes = _executor(cluster).restore(_one(visibility=0.5))
    assert len(cluster.ddl()) == 1
    assert cluster.ddl()[0].endswith("VISIBILITY 0.50")
    assert notes


def test_restore_with_nothing_changed_does_nothing():
    cluster = FakeCluster([PK, _row(2, "orders_status_idx", ORIGINAL)])
    assert _executor(cluster).restore(_one()) == []
    assert cluster.ddl() == []


# --- one task per table -------------------------------------------------------------

CUSTOMER = "CREATE INDEX orders_customer_idx ON public.orders (customer_id ASC)"
CUSTOMER_COPY = "CREATE INDEX orders_customer_idx__rb ON public.orders (customer_id ASC)"
REBUILD = ("check", "create_copy", "verify", "hide_old", "swap", "drop_old")


def _two(**task):
    return _task(
        _spec(),
        _spec(name="orders_customer_idx", index_id=3, create_statement=CUSTOMER),
        **task,
    )


def _stats_task(restore):
    return _task(_spec(), turn_off=True, restore=restore)


def test_steps_rebuild_each_index_in_turn():
    e = _executor(FakeCluster([]))
    assert e.steps(_one()) == tuple(f"1:{s}" for s in REBUILD)
    assert e.steps(_two()) == tuple(f"1:{s}" for s in REBUILD) + tuple(f"2:{s}" for s in REBUILD)


def test_steps_turn_auto_stats_off_first_and_restore_last_when_planned():
    steps = _executor(FakeCluster([])).steps(_two(turn_off=True, restore="reset"))
    assert steps[0] == "stats_off"
    assert steps[1:-1] == tuple(f"{n}:{s}" for n in (1, 2) for s in REBUILD)
    assert steps[-1] == "stats_restore"


def test_a_step_works_on_its_own_index_and_names_it():
    cluster = FakeCluster(
        [PK, _row(2, "orders_status_idx", ORIGINAL), _row(3, "orders_customer_idx", CUSTOMER)],
        jobs=[(77, "CREATE INDEX orders_customer_idx__rb ON shop.public.orders (x)", "succeeded")],
    )
    result = _executor(cluster).run_step(_two(), "2:create_copy")
    assert result.done
    assert cluster.ddl() == [
        sql.create_index_copy(
            sql.parse_create_index(CUSTOMER), database="shop", copy_name="orders_customer_idx__rb"
        )
    ]
    assert result.note.startswith("orders_customer_idx: create_copy")
    assert result.job_ids == (77,)


def test_running_jobs_cover_every_index_of_the_table():
    cluster = FakeCluster(
        [PK],
        jobs=[
            (5, "CREATE INDEX orders_status_idx__rb ON shop.public.orders (status)", "running"),
            (6, "CREATE INDEX orders_customer_idx__rb ON shop.public.orders (c)", "paused"),
            (7, "CREATE INDEX orders_customer_idx__rb ON shop.public.orders (c)", "succeeded"),
        ],
    )
    assert sorted(_executor(cluster).running_jobs(_two())) == [5, 6]


def test_only_the_last_index_gives_back_the_lane_slot_in_its_window():
    rows = [
        PK,
        _row(2, "orders_status_idx", ORIGINAL),
        _row(8, "orders_status_idx__rb", COPY),
        _row(3, "orders_customer_idx", CUSTOMER),
        _row(9, "orders_customer_idx__rb", CUSTOMER_COPY),
    ]
    e = _executor(FakeCluster(rows))
    first = e.run_step(_two(), "1:hide_old")
    last = e.run_step(_two(), "2:hide_old")
    assert first.hold_for_health_window and not first.release_slot
    assert last.hold_for_health_window and last.release_slot


def test_a_one_index_table_gives_back_its_slot_in_its_window():
    rows = [PK, _row(2, "orders_status_idx", ORIGINAL), _row(9, "orders_status_idx__rb", COPY)]
    assert _executor(FakeCluster(rows)).run_step(_one(), "1:hide_old").release_slot


def test_unknown_steps_are_refused():
    e = _executor(FakeCluster([]))
    for step in ("stats_off", "check", "3:check", "1:explode", "x:check"):
        with pytest.raises(ValueError):
            e.run_step(_two(), step)


# --- automatic statistics around the rebuilds ---------------------------------------


def test_stats_off_sets_the_table_option():
    cluster = FakeCluster([], options="")
    assert _executor(cluster).run_step(_stats_task("reset"), "stats_off").done
    assert cluster.ddl() == [sql.set_table_auto_stats(TABLE, False)]


def test_stats_off_when_already_off_does_nothing():
    cluster = FakeCluster([], options="sql_stats_automatic_collection_enabled=false")
    assert _executor(cluster).run_step(_stats_task("reset"), "stats_off").done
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
    assert _executor(cluster).run_step(_stats_task(restore), "stats_restore").done
    assert cluster.ddl() == [statement]


@pytest.mark.parametrize(
    ("restore", "options"),
    [("reset", ""), ("true", "sql_stats_automatic_collection_enabled=true")],
)
def test_stats_restore_when_already_restored_does_nothing(restore, options):
    cluster = FakeCluster([], options=options)
    assert _executor(cluster).run_step(_stats_task(restore), "stats_restore").done
    assert cluster.ddl() == []


# --- restore on stop, cancel or failure ---------------------------------------------


def test_restore_puts_back_the_table_option_and_every_hidden_index():
    cluster = FakeCluster(
        [
            PK,
            _row(2, "orders_status_idx__rb_old", OLD_HIDDEN, 0.0),
            _row(8, "orders_status_idx", ORIGINAL),
            _row(3, "orders_customer_idx", CUSTOMER + " NOT VISIBLE", 0.0),
            _row(9, "orders_customer_idx__rb", CUSTOMER_COPY),
        ],
        options="sql_stats_automatic_collection_enabled=false",
    )
    notes = _executor(cluster).restore(_two(turn_off=True, restore="reset"))
    assert cluster.ddl() == [
        sql.alter_index_visibility(TABLE, "orders_status_idx__rb_old", 1.0),
        sql.alter_index_visibility(TABLE, "orders_customer_idx", 1.0),
        sql.reset_table_auto_stats(TABLE),
    ]
    assert len(notes) == 3


def test_restore_never_touches_auto_stats_the_task_did_not_turn_off():
    cluster = FakeCluster(
        [PK, _row(2, "orders_status_idx", ORIGINAL)],
        options="sql_stats_automatic_collection_enabled=false",
    )
    assert _executor(cluster).restore(_one()) == []
    assert cluster.ddl() == []


def test_restore_skips_an_index_dropped_since_the_plan():
    cluster = FakeCluster(
        [PK, _row(2, "orders_status_idx", ORIGINAL)],
        options="sql_stats_automatic_collection_enabled=false",
    )
    notes = _executor(cluster).restore(_two(turn_off=True, restore="reset"))
    assert cluster.ddl() == [sql.reset_table_auto_stats(TABLE)]
    assert notes == ["restored sql_stats_automatic_collection_enabled (reset)"]


def test_restore_finds_a_hidden_original_by_its_id_whatever_its_name():
    renamed = "CREATE INDEX elsewhere ON public.orders (status ASC) STORING (total) NOT VISIBLE"
    cluster = FakeCluster([PK, _row(2, "elsewhere", renamed, 0.0)])
    assert _executor(cluster).restore(_one())
    assert cluster.ddl() == [sql.alter_index_visibility(TABLE, "elsewhere", 1.0)]


def test_restore_carries_on_past_a_failure_and_says_what_is_left():
    cluster = FakeCluster(
        [PK, _row(2, "orders_status_idx", HIDDEN, 0.0), _row(9, "orders_status_idx__rb", COPY)],
        options="sql_stats_automatic_collection_enabled=false",
    )
    hide = sql.alter_index_visibility(TABLE, "orders_status_idx", 1.0)
    cluster.fail[hide] = psycopg.OperationalError("server said db.invalid:26257 refused")
    with pytest.raises(ex.RestoreIncomplete) as caught:
        _executor(cluster).restore(_task(_spec(), turn_off=True, restore="reset"))
    # The table option was still put back after the index failed.
    assert cluster.ddl()[-1] == sql.reset_table_auto_stats(TABLE)
    assert caught.value.left == ("visibility of orders_status_idx",)
    assert caught.value.restored == ("restored sql_stats_automatic_collection_enabled (reset)",)
    # Only the console's own words: never the server's message.
    assert "db.invalid" not in str(caught.value)


def test_restore_reports_auto_stats_left_off():
    cluster = FakeCluster(
        [PK, _row(2, "orders_status_idx", ORIGINAL)],
        options="sql_stats_automatic_collection_enabled=false",
    )
    cluster.fail[sql.reset_table_auto_stats(TABLE)] = psycopg.OperationalError("boom")
    with pytest.raises(ex.RestoreIncomplete) as caught:
        _executor(cluster).restore(_stats_task("reset"))
    assert caught.value.left == ("auto stats",)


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
        e.run_step(_one(), f"1:{step}")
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
