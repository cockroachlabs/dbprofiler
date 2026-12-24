"""The index-rebuild executor against a real CockroachDB.

Each safety property is shown together with the failure it guards against, so each
test is known to be able to fail: plain renames break hinted queries where the
transactional swap does not; a naive re-run breaks where the phase-aware re-run
finishes; a rebuild triggers a statistics refresh where turning automatic statistics
off for the table suppresses it.

The DDL, CREATE STATISTICS and cluster setting used here to build fixtures run only
against the disposable database and cluster the integration suite owns.
"""

import threading
import time
import uuid

import psycopg
import pytest

from jobconsole.processors.base import StepError
from jobconsole.processors.index_rebuild import planner
from jobconsole.processors.index_rebuild.executor import (
    REBUILD_STEPS,
    IndexRebuildExecutor,
    drop_keeping_foreign_keys,
    step_name,
    swap_names,
)
from jobconsole.sizing import SizeThresholds

TINY = SizeThresholds(small_below=1, medium_below=2, large_up_to=3)  # every table is huge


def _table(conn, *, indexes=("v",), rows=1000, options=""):
    t = f"rb_{uuid.uuid4().hex[:8]}"
    cols = ", ".join(f"{c} INT" for c in indexes)
    idx = ", ".join(f"INDEX {t}_{c}_idx ({c})" for c in indexes)
    with_options = f" WITH ({options})" if options else ""
    conn.execute(f"CREATE TABLE {t} (id INT PRIMARY KEY, {cols}, {idx}){with_options}")
    values = ", ".join("i % 97" for _ in indexes)
    conn.execute(f"INSERT INTO {t} SELECT i, {values} FROM generate_series(1, {rows}) AS i")
    return t


def _tasks(conn, table, thresholds=None):
    result = planner.plan(planner.read_catalog(conn), thresholds=thresholds)
    return [t for t in result.tasks if t.spec["table_name"] == table]


def _rebuild_spec(conn, table, index):
    """The table's planned task, narrowed to rebuilding one index."""
    [task] = _tasks(conn, table)
    [entry] = [e for e in task.spec["indexes"] if e["index"]["name"] == index]
    return task.spec | {"indexes": [entry], "auto_stats": {"turn_off": False, "restore": None}}


def _ix(spec, n=1):
    return spec["indexes"][n - 1]


def _first(k):
    """The first k rebuild steps of a one-index task."""
    return tuple(step_name(1, s) for s in REBUILD_STEPS[:k])


def _indexes(conn, table):
    return {
        name: (index_id, visibility, statement)
        for index_id, name, visibility, statement in conn.execute(
            "SELECT index_id, index_name, visibility, create_statement "
            "FROM crdb_internal.table_indexes "
            "WHERE descriptor_name = %s AND index_type = 'secondary'",
            (table,),
        )
    }


def _schema_changes(conn, table):
    return conn.execute(
        "SELECT target_name FROM crdb_internal.schema_changes WHERE name = %s", (table,)
    ).fetchall()


def _run_all(executor, spec, steps=None, timeout=120):
    steps = executor.steps(spec) if steps is None else steps
    results = []
    for step in steps:
        deadline = time.monotonic() + timeout
        while True:
            result = executor.run_step(spec, step)
            if result.done:
                break
            assert time.monotonic() < deadline, f"{step} never finished: {result.note}"
            time.sleep(1)
        results.append(result)
    return results


def _assert_rebuilt_cleanly(conn, table, spec):
    found = _indexes(conn, table)
    assert set(found) == {e["index"]["name"] for e in spec["indexes"]}, found  # no leftovers
    for entry in spec["indexes"]:
        index = entry["index"]
        index_id, visibility, statement = found[index["name"]]
        assert index_id != index["index_id"]  # really rebuilt
        assert statement == index["create_statement"]  # definition intact
        assert visibility == index["visibility"]
    assert _schema_changes(conn, table) == []


# --- the happy path and crash recovery -----------------------------------------------


def test_a_rebuild_replaces_the_index_under_the_same_name(connect):
    conn = connect()
    t = _table(conn)
    spec = _rebuild_spec(conn, t, f"{t}_v_idx")
    results = _run_all(IndexRebuildExecutor(connect), spec)
    assert results[1].job_ids  # create_copy reports the job it started
    assert results[3].hold_for_health_window  # hide_old holds one window
    _assert_rebuilt_cleanly(conn, t, spec)


def test_a_table_task_rebuilds_every_index_in_turn(connect):
    conn = connect()
    t = _table(conn, indexes=("a", "b", "c"))
    [task] = _tasks(conn, t)
    assert len(task.spec["indexes"]) == 3
    _run_all(IndexRebuildExecutor(connect), task.spec)
    _assert_rebuilt_cleanly(conn, t, task.spec)


@pytest.mark.parametrize("crash_after", [3, 6, 7, 12])
def test_a_table_task_rerun_after_a_crash_skips_the_indexes_already_rebuilt(connect, crash_after):
    conn = connect()
    t = _table(conn, indexes=("a", "b"))
    [task] = _tasks(conn, t)
    executor = IndexRebuildExecutor(connect)
    steps = executor.steps(task.spec)
    _run_all(executor, task.spec, steps[:crash_after])
    rebuilt = _indexes(conn, t)
    rerun = IndexRebuildExecutor(connect)
    _run_all(rerun, task.spec)
    _assert_rebuilt_cleanly(conn, t, task.spec)
    if crash_after >= 6:  # the first index was finished: the re-run did not rebuild it
        first = _ix(task.spec)["index"]["name"]
        assert _indexes(conn, t)[first] == rebuilt[first]


@pytest.mark.parametrize("crash_after", range(1, len(REBUILD_STEPS) + 1))
def test_a_rerun_after_a_crash_at_any_step_finishes_cleanly(connect, crash_after):
    conn = connect()
    t = _table(conn)
    spec = _rebuild_spec(conn, t, f"{t}_v_idx")

    _run_all(IndexRebuildExecutor(connect), spec, _first(crash_after))
    # A new executor, as after a restart, runs every step again from the start.
    rerun = IndexRebuildExecutor(connect)
    _run_all(rerun, spec)
    _assert_rebuilt_cleanly(conn, t, spec)

    # Running a finished task again changes nothing: no second rebuild.
    before = _indexes(conn, t)
    _run_all(rerun, spec)
    assert _indexes(conn, t) == before


def test_a_naive_rerun_without_phase_checks_fails(connect):
    """What the phase checks guard against: repeating a step's statement blindly."""
    conn = connect()
    t = _table(conn)
    spec = _rebuild_spec(conn, t, f"{t}_v_idx")
    _run_all(IndexRebuildExecutor(connect), spec, _first(5))
    table = (spec["database"], spec["schema"], t)
    entry = _ix(spec)
    with pytest.raises(psycopg.errors.DuplicateTable):
        swap_names(
            connect(),
            table,
            entry["index"]["name"],
            copy=entry["copy_name"],
            old=entry["old_name"],
        )


def test_a_crash_while_the_copy_builds_resumes_on_the_same_job(connect):
    conn = connect()
    t = _table(conn)
    spec = _rebuild_spec(conn, t, f"{t}_v_idx")
    first = IndexRebuildExecutor(connect)
    _run_all(first, spec, _first(1))

    sessions = []

    def tracked():
        c = connect()
        sessions.append(c.execute("SHOW session_id").fetchone()[0])
        return c

    crashed = []
    rerun = IndexRebuildExecutor(connect)
    conn.execute("SET CLUSTER SETTING jobs.debug.pausepoints = 'newschemachanger.before.exec'")
    try:
        worker = threading.Thread(
            target=lambda: crashed.append(_swallow(IndexRebuildExecutor(tracked), spec)),
            daemon=True,
        )
        worker.start()
        deadline = time.monotonic() + 30
        while not rerun.running_jobs(spec):
            assert time.monotonic() < deadline, "the copy's job never appeared"
            time.sleep(0.2)
        # End the session that is waiting on the build, as a crash would. A query cancel
        # is not enough: it is lost when it arrives before the statement starts waiting
        # on the job, and the statement then waits on the paused job forever.
        conn.execute("CANCEL SESSION %s", (sessions[-1],))
        worker.join(timeout=30)
        assert not worker.is_alive(), "the cancelled session never returned"
        assert crashed and isinstance(crashed[0], psycopg.Error), crashed

        waiting = rerun.run_step(spec, "1:create_copy")
        assert not waiting.done, waiting
        assert len(waiting.job_ids) == 1, waiting
        assert not rerun.run_step(spec, "1:verify").done
    finally:
        conn.execute("RESET CLUSTER SETTING jobs.debug.pausepoints")
    # The pausepoint asks for a pause; RESUME is refused until the job has paused.
    _wait_for_job_status(conn, waiting.job_ids[0], "paused")
    conn.execute("RESUME JOB %s", (waiting.job_ids[0],))

    _run_all(rerun, spec)
    _assert_rebuilt_cleanly(conn, t, spec)


def _wait_for_job_status(conn, job_id, status, timeout=60):
    deadline = time.monotonic() + timeout
    while True:
        [(now,)] = conn.execute("SELECT status FROM [SHOW JOB %s]", (job_id,)).fetchall()
        if now == status:
            return
        assert time.monotonic() < deadline, f"job {job_id} stayed {now}, never {status}"
        time.sleep(0.2)


def _swallow(executor, spec):
    try:
        executor.run_step(spec, "1:create_copy")
    except Exception as e:  # the crash this test causes
        return e
    return None


def test_stop_makes_the_hidden_original_visible_again(connect):
    conn = connect()
    t = _table(conn)
    spec = _rebuild_spec(conn, t, f"{t}_v_idx")
    executor = IndexRebuildExecutor(connect)
    _run_all(executor, spec, _first(4))
    assert _indexes(conn, t)[f"{t}_v_idx"][1] == 0.0
    assert executor.restore(spec)
    assert _indexes(conn, t)[f"{t}_v_idx"][1] == 1.0
    assert executor.restore(spec) == []  # nothing left to restore


def test_an_index_dropped_since_the_plan_stops_the_task(connect):
    conn = connect()
    t = _table(conn)
    spec = _rebuild_spec(conn, t, f"{t}_v_idx")
    conn.execute(f"DROP INDEX {t}@{t}_v_idx")
    with pytest.raises(StepError):
        IndexRebuildExecutor(connect).run_step(spec, "1:check")


def _fks(conn, table):
    """(referencing table, constraint, index id it resolves to) for each foreign key
    that points at the table."""
    return sorted(
        conn.execute(
            "SELECT r.name, d.dependson_name, d.dependson_index_id "
            'FROM "".crdb_internal.backward_dependencies AS d '
            'JOIN "".crdb_internal.tables AS r ON r.table_id = d.descriptor_id '
            "WHERE d.dependson_type = 'fk' AND d.dependson_id = %s::REGCLASS::OID::INT",
            (table,),
        ).fetchall()
    )


@pytest.mark.parametrize(
    "unique",
    ["code INT UNIQUE", "code INT, CONSTRAINT {t}_code_key UNIQUE (code)"],
    ids=["column", "constraint"],
)
def test_a_unique_index_declared_with_its_table_is_rebuilt_and_still_enforced(connect, unique):
    # A plain DROP refuses these even with no foreign key; the guarded CASCADE drops it.
    conn = connect()
    t = f"rb_{uuid.uuid4().hex[:8]}"
    conn.execute(f"CREATE TABLE {t} (id INT PRIMARY KEY, {unique.format(t=t)})")
    conn.execute(f"INSERT INTO {t} SELECT i, i FROM generate_series(1, 100) AS i")
    spec = _rebuild_spec(conn, t, f"{t}_code_key")
    results = _run_all(IndexRebuildExecutor(connect), spec)
    assert all(not r.manual_action for r in results), [r.manual_action for r in results]
    _assert_rebuilt_cleanly(conn, t, spec)
    with pytest.raises(psycopg.errors.UniqueViolation):
        conn.execute(f"INSERT INTO {t} VALUES (1000, 1)")


def test_foreign_keys_move_to_the_rebuilt_unique_index(connect):
    conn = connect()
    t = f"rb_{uuid.uuid4().hex[:8]}"
    conn.execute(
        f"CREATE TABLE {t} (id INT PRIMARY KEY, code INT, CONSTRAINT {t}_code_key UNIQUE (code))"
    )
    conn.execute(f"INSERT INTO {t} SELECT i, i FROM generate_series(1, 100) AS i")
    conn.execute(f"CREATE TABLE {t}_child (id INT PRIMARY KEY, code INT REFERENCES {t} (code))")
    conn.execute(f"ALTER TABLE {t} ADD COLUMN parent INT REFERENCES {t} (code)")  # self
    spec = _rebuild_spec(conn, t, f"{t}_code_key")
    assert sorted(f["constraint"] for f in _ix(spec)["referenced_by"]) == [
        f"{t}_child_code_fkey",
        f"{t}_parent_fkey",
    ]
    old_id = _ix(spec)["index"]["index_id"]
    results = _run_all(IndexRebuildExecutor(connect), spec)
    assert all(not r.manual_action for r in results), [r.manual_action for r in results]
    assert "2 foreign keys" in results[-1].note
    _assert_rebuilt_cleanly(conn, t, spec)
    new_id = _indexes(conn, t)[f"{t}_code_key"][0]
    assert _fks(conn, t) == sorted(
        [(t, f"{t}_parent_fkey", new_id), (f"{t}_child", f"{t}_child_code_fkey", new_id)]
    )
    assert new_id != old_id
    # Still enforced.
    with pytest.raises(psycopg.errors.ForeignKeyViolation):
        conn.execute(f"INSERT INTO {t}_child VALUES (1, 5000)")


def test_the_guarded_cascade_rolls_back_when_a_foreign_key_would_be_lost(connect):
    # No copy to take the foreign key over: a CASCADE would drop it. The guard sees it
    # inside the transaction and rolls back, leaving index and key as they were.
    conn = connect()
    t = f"rb_{uuid.uuid4().hex[:8]}"
    conn.execute(
        f"CREATE TABLE {t} (id INT PRIMARY KEY, code INT, CONSTRAINT {t}_code_key UNIQUE (code))"
    )
    conn.execute(f"CREATE TABLE {t}_child (id INT PRIMARY KEY, code INT REFERENCES {t} (code))")
    before = _fks(conn, t)
    index_id = _indexes(conn, t)[f"{t}_code_key"][0]
    table_id = conn.execute("SELECT %s::REGCLASS::OID::INT", (t,)).fetchone()[0]
    database = conn.execute("SELECT current_database()").fetchone()[0]
    with connect() as session:
        outcome = drop_keeping_foreign_keys(
            session, (database, "public", t), f"{t}_code_key", table_id=table_id, index_id=index_id
        )
    assert not outcome.dropped
    assert outcome.lost == (f"{database}.public.{t}_child.{t}_child_code_fkey",)
    assert f"{t}_code_key" in _indexes(conn, t)
    assert _fks(conn, t) == before


def test_the_guarded_cascade_refuses_while_a_function_names_the_index(connect):
    conn = connect()
    t = f"rb_{uuid.uuid4().hex[:8]}"
    conn.execute(f"CREATE TABLE {t} (id INT PRIMARY KEY, code INT UNIQUE)")
    conn.execute(
        f"CREATE FUNCTION {t}_fn() RETURNS INT LANGUAGE SQL AS "
        f"'SELECT code FROM {t}@{t}_code_key LIMIT 1'"
    )
    index_id = _indexes(conn, t)[f"{t}_code_key"][0]
    table_id = conn.execute("SELECT %s::REGCLASS::OID::INT", (t,)).fetchone()[0]
    database = conn.execute("SELECT current_database()").fetchone()[0]
    with connect() as session:
        outcome = drop_keeping_foreign_keys(
            session, (database, "public", t), f"{t}_code_key", table_id=table_id, index_id=index_id
        )
    assert not outcome.dropped
    assert outcome.blocked_by == (f"{database}.public.{t}_fn",)
    assert f"{t}_code_key" in _indexes(conn, t)


def test_control_an_unguarded_cascade_drops_the_foreign_key(connect):
    conn = connect()
    t = f"rb_{uuid.uuid4().hex[:8]}"
    conn.execute(
        f"CREATE TABLE {t} (id INT PRIMARY KEY, code INT, CONSTRAINT {t}_code_key UNIQUE (code))"
    )
    conn.execute(f"CREATE TABLE {t}_child (id INT PRIMARY KEY, code INT REFERENCES {t} (code))")
    conn.execute(f"DROP INDEX {t}@{t}_code_key CASCADE")
    assert _fks(conn, t) == []


# --- the swap is atomic for hinted queries -------------------------------------------


def _poll_while(connect, query, action):
    stop = threading.Event()
    errors, done = [], [0]

    def poll():
        c = connect()
        c.prepare_threshold = None
        while not stop.is_set():
            try:
                c.execute(query).fetchall()
                done[0] += 1
            except psycopg.Error as e:
                errors.append(str(e).splitlines()[0])

    pollers = [threading.Thread(target=poll, daemon=True) for _ in range(4)]
    for p in pollers:
        p.start()
    try:
        time.sleep(0.5)
        action()
        time.sleep(0.5)
    finally:
        stop.set()
        for p in pollers:
            p.join(timeout=30)
    return errors, done[0]


def _swap_fixture(conn):
    t = _table(conn)
    name = f"{t}_v_idx"
    conn.execute(f"CREATE INDEX {name}__rb ON {t} (v)")
    return t, name


def test_swaps_in_one_transaction_never_hide_a_hinted_index(connect, test_db):
    conn = connect()
    t, name = _swap_fixture(conn)
    table = (test_db, "public", t)

    def twenty_swaps():
        for _ in range(20):
            with connect() as session:
                swap_names(session, table, name, copy=f"{name}__rb", old=f"{name}__rb_old")
            conn.execute(f"ALTER INDEX {t}@{name}__rb_old RENAME TO {name}__rb")

    errors, queries = _poll_while(connect, f"SELECT id FROM {t}@{name} WHERE v = 5", twenty_swaps)
    assert queries > 0
    assert errors == []


def test_control_plain_renames_do_hide_a_hinted_index(connect):
    """The failure the transactional swap prevents, so the test above can fail."""
    conn = connect()
    t, name = _swap_fixture(conn)

    def twenty_plain_swaps():
        session = connect()
        session.execute("SET autocommit_before_ddl = true")
        for _ in range(20):
            session.execute(f"ALTER INDEX {t}@{name} RENAME TO {name}__rb_old")
            session.execute(f"ALTER INDEX {t}@{name}__rb RENAME TO {name}")
            session.execute(f"ALTER INDEX {t}@{name}__rb_old RENAME TO {name}__rb")

    errors, _ = _poll_while(connect, f"SELECT id FROM {t}@{name} WHERE v = 5", twenty_plain_swaps)
    assert any("not found" in e for e in errors), errors[:3]


# --- automatic statistics around a table's rebuilds -----------------------------------


def _big_task(conn, table):
    [task] = _tasks(conn, table, thresholds=TINY)
    return task.spec


def _options(conn, table):
    return conn.execute(
        "SELECT reloptions FROM pg_catalog.pg_class WHERE relname = %s", (table,)
    ).fetchone()[0]


def _latest_stats(conn, table):
    row = conn.execute(f"SELECT max(created) FROM [SHOW STATISTICS FOR TABLE {table}]").fetchone()
    return row[0]


def _wait_for_auto_stats(conn, tables, timeout=240):
    deadline = time.monotonic() + timeout
    for t in tables:
        while not conn.execute(
            f"SELECT 1 FROM [SHOW STATISTICS FOR TABLE {t}] WHERE statistics_name = '__auto__'"
        ).fetchone():
            assert time.monotonic() < deadline, f"{t} never got automatic statistics"
            time.sleep(2)


def test_turning_auto_stats_off_suppresses_the_refresh_and_restores_the_original_form(connect):
    conn = connect()
    control = _table(conn, indexes=("a", "b"), rows=2000)
    treated = _table(conn, indexes=("a", "b"), rows=2000)
    # A brand-new table still gets its first automatic refresh after the option is
    # turned off (measured on v25.4.0). Real tables are long past that, so let both
    # settle first, as a table being rebuilt would have.
    _wait_for_auto_stats(conn, (control, treated))

    spec = _big_task(conn, treated)
    assert spec["auto_stats"] == {"turn_off": True, "restore": "reset"}
    executor = IndexRebuildExecutor(connect)
    steps = executor.steps(spec)
    assert steps[0] == "stats_off" and steps[-1] == "stats_restore"

    # Auto stats off, then every step of the first index.
    _run_all(executor, spec, steps[:7])
    assert _options(conn, treated) == ["sql_stats_automatic_collection_enabled=false"]
    baseline = {t: _latest_stats(conn, t) for t in (control, treated)}
    _run_all(executor, _rebuild_spec(conn, control, f"{control}_a_idx"))

    # The control shows the refresh a rebuild triggers; without it this test could
    # pass against a cluster that never refreshes at all.
    deadline = time.monotonic() + 240
    while _latest_stats(conn, control) == baseline[control]:
        assert time.monotonic() < deadline, "the control rebuild triggered no refresh"
        time.sleep(2)
    assert _latest_stats(conn, treated) == baseline[treated]

    _run_all(executor, spec, steps[7:])  # the second index, then the restore
    assert _options(conn, treated) is None  # RESET, not "= true"
    _assert_rebuilt_cleanly(conn, treated, spec)


def test_auto_stats_restore_puts_back_an_explicit_value(connect):
    conn = connect()
    t = _table(conn, indexes=("a", "b"), options="sql_stats_automatic_collection_enabled = true")
    spec = _big_task(conn, t)
    assert spec["auto_stats"]["restore"] == "true"
    executor = IndexRebuildExecutor(connect)
    _run_all(executor, spec, ("stats_off", "1:check", "1:create_copy", "1:verify", "1:hide_old"))
    assert _options(conn, t) == ["sql_stats_automatic_collection_enabled=false"]
    # A stop part way through puts back both the hidden index and the explicit value.
    notes = executor.restore(spec)
    assert len(notes) == 2
    assert _options(conn, t) == ["sql_stats_automatic_collection_enabled=true"]
    assert all(visibility == 1.0 for _, visibility, _ in _indexes(conn, t).values())


def test_a_table_with_auto_stats_already_off_is_never_turned_on(connect):
    conn = connect()
    t = _table(conn, indexes=("a", "b"), options="sql_stats_automatic_collection_enabled = false")
    spec = _big_task(conn, t)
    assert spec["auto_stats"] == {"turn_off": False, "restore": None}
    executor = IndexRebuildExecutor(connect)
    steps = executor.steps(spec)
    _run_all(executor, spec, steps[:4])
    executor.restore(spec)
    assert _options(conn, t) == ["sql_stats_automatic_collection_enabled=false"]
    _run_all(executor, spec)
    assert _options(conn, t) == ["sql_stats_automatic_collection_enabled=false"]
