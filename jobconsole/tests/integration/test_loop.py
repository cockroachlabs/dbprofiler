"""The controller loop against a real CockroachDB: the control tables, the target and
the index-rebuild executor all live in the suite's disposable database.

Health uses the real metrics and rules with limits loose enough that a busy CI machine
reads green: these tests are about what the loop does, and the rules have their own
tests. The cluster setting used here pauses a schema-change job at a known point; it
runs only against the disposable cluster the integration suite owns, and is reset.
"""

import socket
import threading
import time
import uuid
from concurrent.futures import ThreadPoolExecutor

import psycopg
import pytest

from jobconsole.control import store
from jobconsole.controller import loop as lp
from jobconsole.controller.admission import AdmissionPolicy
from jobconsole.health.rules import Baseline, HealthRules, Thresholds
from jobconsole.processors.index_rebuild import planner
from jobconsole.processors.index_rebuild.executor import IndexRebuildExecutor
from jobconsole.sizing import SizeThresholds

TINY = SizeThresholds(small_below=1, medium_below=2, large_up_to=3)  # every table is huge
LOOSE = Thresholds(
    cpu_hold=2.0,
    cpu_pause=3.0,
    memory_hold=2.0,
    memory_pause=3.0,
    io_hold=50.0,
    io_pause=100.0,
    p99_limit_seconds=60.0,
    disk_free_floor=0.0,
)
QUIET = Baseline(p99_seconds=0.01, qps=0.0, contended_per_s=1e9)


def _table(conn, indexes=("v", "w"), rows=1000, options=""):
    t = f"lp_{uuid.uuid4().hex[:8]}"
    cols = ", ".join(f"{c} INT" for c in indexes)
    idx = ", ".join(f"INDEX {t}_{c}_idx ({c})" for c in indexes)
    with_options = f" WITH ({options})" if options else ""
    conn.execute(f"CREATE TABLE {t} (id INT PRIMARY KEY, {cols}, {idx}){with_options}")
    values = ", ".join("i % 97" for _ in indexes)
    conn.execute(f"INSERT INTO {t} SELECT i, {values} FROM generate_series(1, {rows}) AS i")
    return t


def _plan_for(conn, table, thresholds=TINY):
    """The planner covers the whole database; keep only this table's task."""
    full = planner.plan(planner.read_catalog(conn), thresholds=thresholds)
    keep = [i for i, t in enumerate(full.tasks) if t.spec["table_name"] == table]
    where = {old: new for new, old in enumerate(keep)}
    return planner.Plan(
        database=full.database,
        tasks=[full.tasks[i] for i in keep],
        edges=[(where[a], where[b]) for a, b in full.edges if a in where and b in where],
    )


def _indexes(conn, table):
    return {
        name: (index_id, visibility)
        for index_id, name, visibility in conn.execute(
            "SELECT index_id, index_name, visibility FROM crdb_internal.table_indexes "
            "WHERE descriptor_name = %s AND index_type = 'secondary'",
            (table,),
        )
    }


def _job_status(conn, job_id):
    return conn.execute(
        "SELECT status FROM crdb_internal.jobs WHERE job_id = %s", (job_id,)
    ).fetchone()[0]


def _wait_for_job(conn, job_id, statuses, timeout=60):
    deadline = time.monotonic() + timeout
    while _job_status(conn, job_id) not in statuses:
        assert time.monotonic() < deadline, f"job {job_id} is {_job_status(conn, job_id)}"
        time.sleep(0.2)


def _reloptions(conn, table):
    row = conn.execute(
        "SELECT COALESCE(array_to_string(reloptions, ','), '') FROM pg_catalog.pg_class "
        "WHERE relname = %s",
        (table,),
    ).fetchone()
    return row[0]


class Rig:
    def __init__(self, connect, conn, table, *, policy=None, state="running"):
        self.connect = connect
        self.conn = conn
        self.table = table
        self.cluster = store.create_cluster(
            conn, name=f"c-{uuid.uuid4().hex[:8]}", conn_secret_ref="ref:test"
        )
        self.run_id = store.create_run(
            conn, self.cluster, name=table, kind="index_rebuild", policy={}
        )
        store.set_run_state(conn, self.run_id, state)
        self.task_ids = planner.write_plan(conn, self.run_id, _plan_for(conn, table))
        self.policy = policy or lp.LoopPolicy(
            interval_seconds=0.2, health_window_seconds=0, final_health_window_seconds=0
        )
        self.alerts = []
        self.pool = None
        self.controller = self.make()

    def make(self, holder=None, control_connect=None):
        self.pool = ThreadPoolExecutor(max_workers=4)
        target = lp.SqlTarget(self.connect)
        return lp.Controller(
            control=lp.StoreControl(
                control_connect or self.connect,
                run_id=self.run_id,
                cluster_id=self.cluster,
                holder=holder or f"{socket.gethostname()}-test",
            ),
            target=target,
            executors={"index_rebuild": IndexRebuildExecutor(self.connect, disk_free_floor=0.0)},
            health=lp.RulesHealth(HealthRules(LOOSE, baseline=QUIET)),
            # Memory is judged on live RSS; a node that has just started reports
            # none until its first metrics pass, and admission waits for it.
            admission_policy=AdmissionPolicy(disk_free_floor=0.0, replication_factor=1),
            policy=self.policy,
            submit=self.pool.submit,
            alert=self.alerts.append,
        )

    def tasks(self):
        return {t.name: t for t in store.list_run_tasks(self.conn, self.run_id)}

    def kinds(self):
        return [e.kind for e in store.list_events(self.conn, self.run_id)]

    def tick_until(self, done, timeout=120):
        deadline = time.monotonic() + timeout
        status = ""
        while not done():
            if time.monotonic() > deadline:
                events = store.list_events(self.conn, self.run_id)[-8:]
                tasks = [(x.name, x.state, x.current_step) for x in self.tasks().values()]
                recent = [(e.kind, e.detail) for e in events]
                pytest.fail(f"timed out; last status {status}; tasks {tasks}; events {recent}")
            status = self.controller.tick()
            time.sleep(self.policy.interval_seconds)
        return status

    def drain(self):
        """Let the workers finish, as a process that exits cleanly would."""
        self.pool.shutdown(wait=True)


def test_a_table_is_rebuilt_end_to_end(connect, conn):
    t = _table(connect())
    before = _indexes(conn, t)
    rig = Rig(connect, conn, t)
    rig.tick_until(lambda: store.get_run(conn, rig.run_id)[0] == "finished")
    rig.drain()

    tasks = rig.tasks()
    assert {x.state for x in tasks.values()} == {"succeeded"}
    [task] = tasks.values()  # one task for the table: auto stats off, two rebuilds, restore
    after = _indexes(conn, t)
    assert sorted(after) == sorted(before)  # no __rb or __rb_old left behind
    for name, (index_id, visibility) in after.items():
        assert index_id != before[name][0], f"{name} was not rebuilt"
        assert visibility == 1.0
    assert _reloptions(conn, t) == ""  # the statistics setting is back as it was
    assert len(task.crdb_job_ids) == 2  # one build job per index
    # The steps ran in order: auto stats off, every step of one index, then the next.
    steps = [
        e.detail["step"]
        for e in store.list_events(conn, rig.run_id)
        if e.kind == "step" and e.detail["done"]
    ]
    assert steps == list(IndexRebuildExecutor(connect).steps(task.spec))
    assert rig.kinds()[-1] == "run_finished"


def test_an_index_that_fails_stops_its_table_and_puts_auto_stats_back(connect, conn):
    t = _table(connect())
    rig = Rig(connect, conn, t)
    [task] = rig.tasks().values()
    first, second = (e["index"]["name"] for e in task.spec["indexes"])
    before = _indexes(conn, t)
    conn.execute(f"DROP INDEX {t}@{second}")  # changed since the plan
    rig.tick_until(lambda: store.get_run(conn, rig.run_id)[0] == "finished")
    rig.drain()
    failed = store.get_task(conn, task.id)
    assert failed.state == "failed"
    assert failed.current_step == "2:check"
    assert _reloptions(conn, t) == ""  # put back when the task failed, not left off
    after = _indexes(conn, t)
    assert set(after) == {first}
    assert after[first][0] != before[first][0]  # the first index was still rebuilt
    kinds = rig.kinds()
    assert kinds.index("failed") < kinds.index("restored")


def test_a_restarted_controller_finishes_the_run(connect, conn):
    t = _table(connect())
    before = _indexes(conn, t)
    rig = Rig(connect, conn, t)
    # Stop part way through the table: the first index done, the second under way.
    rig.tick_until(
        lambda: any(
            (x.current_step or "").startswith("2:") and x.state == "running"
            for x in rig.tasks().values()
        )
    )
    rig.drain()
    # A new process, a new holder: the old lease must lapse before it can act.
    rig.policy = lp.LoopPolicy(
        interval_seconds=0.5,
        health_window_seconds=0,
        final_health_window_seconds=0,
        lease_seconds=1,
    )
    conn.execute(
        "UPDATE clusters SET controller_lease_until = now() - INTERVAL '1 second' WHERE id = %s",
        (rig.cluster,),
    )
    rig.controller = rig.make(holder="second-process")
    rig.tick_until(lambda: store.get_run(conn, rig.run_id)[0] == "finished")
    rig.drain()
    assert {x.state for x in rig.tasks().values()} == {"succeeded"}
    assert sorted(_indexes(conn, t)) == sorted(before)


def test_stop_restores_the_hidden_original_and_the_statistics_setting(connect, conn):
    t = _table(connect())
    # A long health window keeps a rebuild at swap with its original hidden.
    policy = lp.LoopPolicy(
        interval_seconds=0.2, health_window_seconds=3600, final_health_window_seconds=3600
    )
    rig = Rig(connect, conn, t, policy=policy)
    rig.tick_until(
        lambda: any(
            x.current_step == "1:swap" and x.state == "running" for x in rig.tasks().values()
        )
    )
    rig.drain()
    [held] = rig.tasks().values()
    name = held.spec["indexes"][0]["index"]["name"]
    # The state a stop must undo: original not visible, statistics off.
    assert _indexes(conn, t)[name][1] == 0.0
    assert _reloptions(conn, t) == "sql_stats_automatic_collection_enabled=false"

    rig.controller.stop("test stop")

    assert _indexes(conn, t)[name][1] == 1.0
    assert _reloptions(conn, t) == ""
    assert store.get_run(conn, rig.run_id)[0] == "stopped"
    assert rig.tasks()[held.name].state == "paused"
    assert rig.alerts == ["Run stopped: test stop"]
    stopped = [e for e in store.list_events(conn, rig.run_id) if e.kind == "stopped"]
    assert stopped[0].detail["restored"]


def test_a_table_with_statistics_already_off_is_rebuilt_and_left_off(connect, conn):
    t = _table(connect(), options="sql_stats_automatic_collection_enabled = false")
    off = "sql_stats_automatic_collection_enabled=false"
    before = _indexes(conn, t)
    rig = Rig(connect, conn, t)
    # The planner leaves a setting the operator chose alone.
    [task] = rig.tasks().values()
    assert task.spec["auto_stats"] == {"turn_off": False, "restore": None}
    # Checked after every tick, not only at the end: no step of the executor may turn
    # automatic statistics back on, even for a moment.
    seen = set()

    def finished():
        seen.add(_reloptions(conn, t))
        return store.get_run(conn, rig.run_id)[0] == "finished"

    rig.tick_until(finished)
    rig.drain()
    assert seen == {off}
    assert {x.state for x in rig.tasks().values()} == {"succeeded"}
    assert sorted(_indexes(conn, t)) == sorted(before)
    assert _reloptions(conn, t) == off


def test_a_stop_leaves_statistics_that_were_already_off_alone(connect, conn):
    t = _table(connect(), options="sql_stats_automatic_collection_enabled = false")
    off = "sql_stats_automatic_collection_enabled=false"
    policy = lp.LoopPolicy(
        interval_seconds=0.2, health_window_seconds=3600, final_health_window_seconds=3600
    )
    rig = Rig(connect, conn, t, policy=policy)
    seen = set()

    def at_swap():
        seen.add(_reloptions(conn, t))
        return any(
            x.current_step == "1:swap" and x.state == "running" for x in rig.tasks().values()
        )

    rig.tick_until(at_swap)
    rig.drain()
    rig.controller.stop("test stop")
    assert seen == {off}
    assert _reloptions(conn, t) == off
    assert all(v == 1.0 for _, v in _indexes(conn, t).values())


@pytest.fixture
def pausepoint(connect, test_db):
    """arm() makes every new schema-change job pause before it runs; disarm() stops
    that. Armed only after the test's tables exist: CREATE TABLE would pause too. On
    the way out it also cancels any schema change of this database still unfinished,
    which would otherwise keep the suite from dropping the database."""
    admin = connect()

    class PausePoint:
        def arm(self):
            admin.execute(
                "SET CLUSTER SETTING jobs.debug.pausepoints = 'newschemachanger.before.exec'"
            )

        def disarm(self):
            admin.execute("RESET CLUSTER SETTING jobs.debug.pausepoints")

    point = PausePoint()
    try:
        yield point
    finally:
        point.disarm()
        _cancel_unfinished(admin, f" {test_db}.")


def _cancel_unfinished(conn, marker):
    """Cancel this database's unfinished schema-change jobs. A job still pausing
    refuses CANCEL JOB, so wait for it to settle first."""
    jobs = conn.execute(
        "SELECT job_id FROM crdb_internal.jobs "
        "WHERE job_type = 'NEW SCHEMA CHANGE' AND strpos(description, %s) > 0 "
        "AND status NOT IN ('succeeded', 'failed', 'canceled', 'revert-failed')",
        (marker,),
    ).fetchall()
    for (job_id,) in jobs:
        _wait_for_job(conn, job_id, ("paused", "running", "succeeded", "failed", "canceled"))
        if _job_status(conn, job_id) in ("paused", "running"):
            conn.execute("CANCEL JOB %s", (job_id,))


def test_a_blocked_build_has_its_job_recorded_paused_and_resumed(connect, conn, pausepoint):
    t = _table(connect(), indexes=("v",))
    rig = Rig(connect, conn, t)
    [task_id] = rig.task_ids
    pausepoint.arm()
    # create_copy blocks on a job the pause point holds: the loop learns its ID anyway.
    rig.tick_until(lambda: store.get_task(conn, task_id).crdb_job_ids)
    [job_id] = store.get_task(conn, task_id).crdb_job_ids
    pausepoint.disarm()

    store.set_task_desired_state(conn, task_id, "paused")
    rig.tick_until(lambda: store.get_task(conn, task_id).state == "paused")
    assert _job_status(conn, job_id) in ("paused", "pause-requested")

    # A job still in pause-requested refuses RESUME JOB for a while; the loop keeps the
    # task paused and tries again each tick until the job has settled.
    store.set_task_desired_state(conn, task_id, "running")
    rig.tick_until(lambda: store.get_run(conn, rig.run_id)[0] == "finished")
    rig.drain()
    assert store.get_task(conn, task_id).state == "succeeded"
    paused = [e for e in store.list_events(conn, rig.run_id) if e.kind == "task_paused"]
    assert paused[0].detail["job_ids"] == [job_id]


def test_a_schema_change_the_console_did_not_start_holds_its_table(connect, conn, pausepoint):
    t = _table(connect(), indexes=("v",))
    rig = Rig(connect, conn, t)
    [task_id] = rig.task_ids
    pausepoint.arm()
    other = connect()
    worker = threading.Thread(
        target=lambda: _swallow(lambda: other.execute(f"CREATE INDEX {t}_extra ON {t} (v)")),
        daemon=True,
    )
    worker.start()
    deadline = time.monotonic() + 30
    while not conn.execute(
        "SELECT 1 FROM crdb_internal.schema_changes WHERE name = %s", (t,)
    ).fetchone():
        assert time.monotonic() < deadline, "the foreign schema change never appeared"
        time.sleep(0.2)
    try:
        rig.tick_until(lambda: "waiting" in rig.kinds())
        assert store.get_task(conn, task_id).state == "pending"
        waiting = [e for e in store.list_events(conn, rig.run_id) if e.kind == "waiting"]
        assert "did not start" in waiting[0].detail["reasons"][0]
    finally:
        other.cancel()
        worker.join(timeout=30)


def test_losing_the_control_database_pauses_own_jobs_and_exits(connect, conn, pausepoint):
    t = _table(connect(), indexes=("v",))
    rig = Rig(connect, conn, t)
    [task_id] = rig.task_ids
    pausepoint.arm()
    rig.tick_until(lambda: store.get_task(conn, task_id).crdb_job_ids)
    [job_id] = store.get_task(conn, task_id).crdb_job_ids
    pausepoint.disarm()
    _wait_for_job(conn, job_id, ("paused",))

    # Record the job-control calls the loop makes, and still send them to the cluster.
    target = rig.controller.target
    sent = []
    real_pause = target.pause_job
    target.pause_job = lambda j: (sent.append(j), real_pause(j))

    def refused():
        raise psycopg.OperationalError("connection refused")

    rig.controller.control._conn.close()
    rig.controller.control._connect = refused
    assert rig.controller.tick() == "control_unavailable"
    assert sent == []
    assert rig.controller.tick() == "exit"
    assert sent == [job_id]  # learned from the cluster, though control is gone
    assert _job_status(conn, job_id) in ("paused", "pause-requested")
    assert any("control database" in a for a in rig.alerts)


def _swallow(fn):
    try:
        fn()
    except psycopg.Error:
        pass


CHART_KEYS = {
    "qps",
    "p50_seconds",
    "p99_seconds",
    "cpu_fraction",
    "memory_fraction",
    "io_overload",
    "disk_free_fraction",
}


def test_the_loop_saves_health_samples_the_charts_can_read(connect, conn):
    t = _table(connect(), rows=10)
    policy = lp.LoopPolicy(
        interval_seconds=0.5,
        health_window_seconds=0,
        final_health_window_seconds=0,
        sample_interval_seconds=0,
    )
    rig = Rig(connect, conn, t, policy=policy)
    store.set_run_desired_state(conn, rig.run_id, "held")  # watch only, start nothing

    def with_qps():
        return [s for s in store.list_health_samples(conn, rig.cluster, None) if "qps" in s.metrics]

    # QPS is a rate, so it needs two readings of a node that has refreshed in between
    # (nodes refresh every 10 s).
    rig.tick_until(with_qps, timeout=60)
    rig.drain()
    samples = store.list_health_samples(conn, rig.cluster, None)
    assert {s.level for s in samples} <= {"green", "hold"}
    sample = with_qps()[-1]
    assert set(sample.metrics) == CHART_KEYS
    m = sample.metrics
    assert m["qps"] >= 0
    assert 0 < m["p50_seconds"] <= m["p99_seconds"]
    assert 0 <= m["cpu_fraction"] <= 1
    assert 0 < m["memory_fraction"] < 1
    assert m["io_overload"] >= 0
    assert 0 < m["disk_free_fraction"] <= 1
    assert store.get_run(conn, rig.run_id)[0] == "running"
    [task] = rig.tasks().values()
    assert task.state == "pending"  # held: watched, not touched
