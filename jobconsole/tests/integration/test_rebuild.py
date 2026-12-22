"""The index-rebuild executor against a real CockroachDB.

Each safety property is shown together with the failure it guards against, so each
test is known to be able to fail: plain renames break hinted queries where the
transactional swap does not; a naive re-run breaks where the phase-aware re-run
finishes; a rebuild triggers a statistics refresh where the graph suppresses it.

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
    [task] = [
        t
        for t in _tasks(conn, table)
        if t.spec["action"] == "rebuild_index" and t.spec["index"]["name"] == index
    ]
    return task.spec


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


def _run_all(executor, spec, steps=REBUILD_STEPS, timeout=120):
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
    name = spec["index"]["name"]
    found = _indexes(conn, table)
    assert set(found) == {name}, found  # no __rb, no __rb_old
    index_id, visibility, statement = found[name]
    assert index_id != spec["index"]["index_id"]  # really rebuilt
    assert statement == spec["index"]["create_statement"]  # definition intact
    assert visibility == spec["index"]["visibility"]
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


@pytest.mark.parametrize("crash_after", range(1, len(REBUILD_STEPS) + 1))
def test_a_rerun_after_a_crash_at_any_step_finishes_cleanly(connect, crash_after):
    conn = connect()
    t = _table(conn)
    spec = _rebuild_spec(conn, t, f"{t}_v_idx")

    _run_all(IndexRebuildExecutor(connect), spec, REBUILD_STEPS[:crash_after])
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
    _run_all(IndexRebuildExecutor(connect), spec, REBUILD_STEPS[:5])
    table = (spec["database"], spec["schema"], t)
    with pytest.raises(psycopg.errors.DuplicateTable):
        swap_names(
            connect(), table, spec["index"]["name"], copy=spec["copy_name"], old=spec["old_name"]
        )


def test_a_crash_while_the_copy_builds_resumes_on_the_same_job(connect):
    conn = connect()
    t = _table(conn)
    spec = _rebuild_spec(conn, t, f"{t}_v_idx")
    first = IndexRebuildExecutor(connect)
    _run_all(first, spec, REBUILD_STEPS[:1])

    opened = []

    def tracked():
        c = connect()
        opened.append(c)
        return c

    crashed = []
    conn.execute("SET CLUSTER SETTING jobs.debug.pausepoints = 'newschemachanger.before.exec'")
    try:
        worker = threading.Thread(
            target=lambda: crashed.append(_swallow(IndexRebuildExecutor(tracked), spec)),
            daemon=True,
        )
        worker.start()
        rerun = IndexRebuildExecutor(connect)
        deadline = time.monotonic() + 30
        while not rerun.running_jobs(spec):
            assert time.monotonic() < deadline, "the copy's job never appeared"
            time.sleep(0.2)
        # Kill the session that is waiting on the build, as a crash would.
        opened[-1].cancel()
        worker.join(timeout=30)
        assert crashed and isinstance(crashed[0], psycopg.Error)

        waiting = rerun.run_step(spec, "create_copy")
        assert not waiting.done
        assert len(waiting.job_ids) == 1
        assert not rerun.run_step(spec, "verify").done
    finally:
        conn.execute("RESET CLUSTER SETTING jobs.debug.pausepoints")
    conn.execute("RESUME JOB %s", (waiting.job_ids[0],))

    _run_all(rerun, spec)
    _assert_rebuilt_cleanly(conn, t, spec)


def _swallow(executor, spec):
    try:
        executor.run_step(spec, "create_copy")
    except Exception as e:  # the crash this test causes
        return e
    return None


def test_stop_makes_the_hidden_original_visible_again(connect):
    conn = connect()
    t = _table(conn)
    spec = _rebuild_spec(conn, t, f"{t}_v_idx")
    executor = IndexRebuildExecutor(connect)
    _run_all(executor, spec, REBUILD_STEPS[:4])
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
        IndexRebuildExecutor(connect).run_step(spec, "check")


def test_a_unique_index_backing_a_constraint_is_left_for_a_person(connect):
    conn = connect()
    t = f"rb_{uuid.uuid4().hex[:8]}"
    conn.execute(
        f"CREATE TABLE {t} (id INT PRIMARY KEY, code INT, UNIQUE INDEX {t}_code_key (code))"
    )
    conn.execute(f"INSERT INTO {t} SELECT i, i FROM generate_series(1, 100) AS i")
    spec = _rebuild_spec(conn, t, f"{t}_code_key")
    results = _run_all(IndexRebuildExecutor(connect), spec)
    assert spec["old_name"] in results[-1].manual_action
    found = _indexes(conn, t)
    assert set(found) == {spec["index"]["name"], spec["old_name"]}
    assert found[spec["old_name"]][1] == 0.0  # left hidden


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


# --- statistics graph ----------------------------------------------------------------


def _graph(conn, table):
    tasks = _tasks(conn, table, thresholds=TINY)
    by_action = {}
    for task in tasks:
        by_action.setdefault(task.spec["action"], []).append(task.spec)
    return by_action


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


def test_statistics_graph_suppresses_the_refresh_and_restores_the_original_form(connect):
    conn = connect()
    control = _table(conn, indexes=("a", "b"), rows=2000)
    treated = _table(conn, indexes=("a", "b"), rows=2000)
    # A brand-new table still gets its first automatic refresh after the option is
    # turned off (measured on v25.4.0). Real tables are long past that, so let both
    # settle first, as a table being rebuilt would have.
    _wait_for_auto_stats(conn, (control, treated))

    graph = _graph(conn, treated)
    assert set(graph) == {"stats_off", "rebuild_index", "stats_restore"}
    assert graph["stats_restore"][0]["restore"] == "reset"
    executor = IndexRebuildExecutor(connect)

    _run_all(executor, graph["stats_off"][0], ("stats_off",))
    assert _options(conn, treated) == ["sql_stats_automatic_collection_enabled=false"]
    baseline = {t: _latest_stats(conn, t) for t in (control, treated)}

    _run_all(executor, _rebuild_spec(conn, control, f"{control}_a_idx"))
    [treated_a] = [s for s in graph["rebuild_index"] if s["index"]["name"] == f"{treated}_a_idx"]
    _run_all(executor, treated_a)

    # The control shows the refresh a rebuild triggers; without it this test could
    # pass against a cluster that never refreshes at all.
    deadline = time.monotonic() + 240
    while _latest_stats(conn, control) == baseline[control]:
        assert time.monotonic() < deadline, "the control rebuild triggered no refresh"
        time.sleep(2)
    assert _latest_stats(conn, treated) == baseline[treated]

    _run_all(executor, graph["stats_restore"][0], ("stats_restore",))
    assert _options(conn, treated) is None  # RESET, not "= true"


def test_statistics_restore_puts_back_an_explicit_value(connect):
    conn = connect()
    t = _table(conn, indexes=("a", "b"), options="sql_stats_automatic_collection_enabled = true")
    graph = _graph(conn, t)
    assert graph["stats_restore"][0]["restore"] == "true"
    executor = IndexRebuildExecutor(connect)
    _run_all(executor, graph["stats_off"][0], ("stats_off",))
    assert _options(conn, t) == ["sql_stats_automatic_collection_enabled=false"]
    # A stop before the graph finishes restores from the off task's own record.
    assert executor.restore(graph["stats_off"][0])
    assert _options(conn, t) == ["sql_stats_automatic_collection_enabled=true"]
