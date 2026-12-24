"""The control store against a real CockroachDB."""

import threading

import psycopg
import pytest

from jobconsole import model
from jobconsole.control import store


def _run(conn, name="r"):
    cluster = store.create_cluster(conn, name=f"c-{name}-{id(conn)}", conn_secret_ref="ref:test")
    return cluster, store.create_run(conn, cluster, name=name, kind="index_rebuild", policy={})


def _task(name, keys=(), size="small"):
    return model.NewTask(kind="index_rebuild", name=name, size_class=size, resource_keys=keys)


def test_apply_schema_twice_is_harmless(conn):
    store.apply_schema(conn)
    assert store.schema_version(conn) == store.SCHEMA_VERSION


def test_a_newer_schema_is_refused(conn):
    conn.execute(store.sql.SQL_CONTROL_SET_SCHEMA_VERSION, (store.SCHEMA_VERSION + 1,))
    try:
        with pytest.raises(store.SchemaMismatch):
            store.apply_schema(conn)
    finally:
        conn.execute(store.sql.SQL_CONTROL_SET_SCHEMA_VERSION, (store.SCHEMA_VERSION,))


def test_tasks_round_trip(conn):
    _, run = _run(conn, "round-trip")
    spec = {"index": {"name": "orders_status_idx"}, "sizing": {"size_class": "large"}}
    [tid] = store.add_tasks(
        conn,
        run,
        [model.NewTask("index_rebuild", "orders_status_idx", "large", ("table:7",), spec, 5)],
    )
    task = store.get_task(conn, tid)
    assert (task.name, task.size_class, task.resource_keys) == (
        "orders_status_idx",
        "large",
        ("table:7",),
    )
    assert task.spec == spec
    assert task.priority == 5
    assert task.state == "pending"


def test_tasks_carry_their_start_and_finish_times(conn):
    _, run = _run(conn, "times")
    [tid] = store.add_tasks(conn, run, [_task("timed")])
    assert (store.get_task(conn, tid).started_at, store.get_task(conn, tid).finished_at) == (
        None,
        None,
    )
    store.set_task_state(conn, tid, "running")
    started = store.get_task(conn, tid).started_at
    assert started is not None
    store.set_task_state(conn, tid, "succeeded")
    [listed] = store.list_run_tasks(conn, run)
    assert listed.started_at == started
    assert listed.finished_at is not None and listed.finished_at >= started


def test_a_task_waits_for_its_dependency(conn):
    _, run = _run(conn, "deps")
    a, b = store.add_tasks(conn, run, [_task("a"), _task("b")])
    store.add_edges(conn, run, [(b, a)])
    assert [t.id for t in store.list_ready_tasks(conn, run)] == [a]

    store.set_task_state(conn, a, "running")
    assert store.list_ready_tasks(conn, run) == []

    store.set_task_state(conn, a, "failed")
    assert store.list_ready_tasks(conn, run) == []

    store.set_task_state(conn, a, "succeeded")
    assert [t.id for t in store.list_ready_tasks(conn, run)] == [b]


def test_a_running_task_holds_its_resource_keys(conn):
    _, run = _run(conn, "keys")
    a, b, c = store.add_tasks(
        conn,
        run,
        [_task("a", ["table:1"]), _task("b", ["table:1"]), _task("c", ["table:2"])],
    )
    store.set_task_state(conn, a, "running")
    assert {t.id for t in store.list_ready_tasks(conn, run)} == {c}

    store.set_task_state(conn, a, "paused")
    assert {t.id for t in store.list_ready_tasks(conn, run)} == {c}

    store.set_task_state(conn, a, "succeeded")
    assert {t.id for t in store.list_ready_tasks(conn, run)} == {b, c}


def test_ready_tasks_come_highest_priority_first(conn):
    _, run = _run(conn, "priority")
    low, high = store.add_tasks(
        conn,
        run,
        [
            model.NewTask("index_rebuild", "low", "small", priority=1),
            model.NewTask("index_rebuild", "high", "small", priority=9),
        ],
    )
    assert [t.id for t in store.list_ready_tasks(conn, run)] == [high, low]


def test_a_cycle_is_refused_and_nothing_is_written(conn):
    _, run = _run(conn, "cycle")
    a, b = store.add_tasks(conn, run, [_task("a"), _task("b")])
    store.add_edges(conn, run, [(b, a)])
    with pytest.raises(store.CycleError):
        store.add_edges(conn, run, [(a, b)])
    assert store.list_edges(conn, run) == [(b, a)]


def test_desired_state_is_recorded_and_validated(conn):
    _, run = _run(conn, "desired")
    [a] = store.add_tasks(conn, run, [_task("a")])
    store.set_task_desired_state(conn, a, "paused")
    assert store.get_task(conn, a).desired_state == "paused"
    with pytest.raises(ValueError):
        store.set_task_desired_state(conn, a, "succeeded")


def test_events_are_appended_in_order(conn):
    _, run = _run(conn, "events")
    [a] = store.add_tasks(conn, run, [_task("a")])
    store.append_event(conn, run, None, actor="controller", kind="hold", detail={"why": "cpu"})
    store.append_event(conn, run, a, actor="operator", kind="pause", detail={})
    events = store.list_events(conn, run)
    assert [(e.task_id, e.actor, e.kind) for e in events] == [
        (None, "controller", "hold"),
        (a, "operator", "pause"),
    ]
    assert events[0].detail == {"why": "cpu"}


def test_lease_has_one_holder_and_can_be_renewed(conn):
    cluster, _ = _run(conn, "lease")
    assert store.claim_lease(conn, cluster, holder="ctl-1", seconds=30)
    assert not store.claim_lease(conn, cluster, holder="ctl-2", seconds=30)
    assert store.claim_lease(conn, cluster, holder="ctl-1", seconds=30)


def test_an_expired_lease_can_be_taken(conn):
    cluster, _ = _run(conn, "expiry")
    assert store.claim_lease(conn, cluster, holder="ctl-1", seconds=0)
    assert store.claim_lease(conn, cluster, holder="ctl-2", seconds=30)


def test_two_controllers_racing_for_a_lease_one_wins(connect):
    first = connect()
    store.apply_schema(first)
    cluster, _ = _run(first, "race")
    barrier = threading.Barrier(8)
    wins = []
    errors = []

    def contend(holder):
        c = connect()
        barrier.wait()
        try:
            if store.claim_lease(c, cluster, holder=holder, seconds=30):
                wins.append(holder)
        except psycopg.Error as e:  # pragma: no cover - reported below
            errors.append(e)

    threads = [threading.Thread(target=contend, args=(f"ctl-{i}",)) for i in range(8)]
    for t in threads:
        t.start()
    for t in threads:
        t.join()
    assert errors == []
    assert len(wins) == 1


def test_a_cluster_profile_round_trips_and_the_secret_ref_stays_a_reference(conn):
    cluster = store.create_cluster(conn, name=f"c-profile-{id(conn)}", conn_secret_ref="env:X")
    fresh = store.get_cluster(conn, cluster)
    assert fresh.profile == {}
    assert fresh.conn_secret_ref == "env:X"
    profile = {"ok": True, "node_memory_min_bytes": 8_000_000_000, "backups": []}
    store.set_cluster_profile(conn, cluster, profile)
    got = store.get_cluster(conn, cluster)
    assert got.profile == profile
    assert got.name == f"c-profile-{id(conn)}"
    assert cluster in [c.id for c in store.list_clusters(conn)]


def test_a_missing_cluster_is_a_key_error(conn):
    import uuid

    with pytest.raises(KeyError):
        store.get_cluster(conn, uuid.uuid4())


# --- schema version 2: users, sessions, audit, gates ----------------------------------


def test_users_and_sessions(conn):
    import uuid

    name = f"u-{uuid.uuid4().hex[:6]}"
    store.create_user(conn, name, "scrypt$hash", "operator")
    assert store.get_user(conn, name) == (name, "scrypt$hash", "operator")
    assert (name, "operator") in store.list_users(conn)
    with pytest.raises(psycopg.errors.UniqueViolation):
        store.create_user(conn, name, "x", "viewer")
    with pytest.raises(psycopg.errors.CheckViolation):
        store.create_user(conn, f"{name}-r", "x", "root")
    store.create_session(conn, f"h-{name}", name, 60)
    assert store.session_user(conn, f"h-{name}") == (name, "operator")
    store.create_session(conn, f"old-{name}", name, -1)
    assert store.session_user(conn, f"old-{name}") is None
    store.delete_session(conn, f"h-{name}")
    assert store.session_user(conn, f"h-{name}") is None
    assert store.get_user(conn, "nobody-at-all") is None


def test_audit_rows_keep_actor_action_target_and_detail(conn):
    store.append_audit(conn, "ada", "add_cluster", "cluster:x", {"name": "x"})
    last = store.list_audit(conn, limit=1)[0]
    assert (last.actor, last.action, last.target, last.detail) == (
        "ada",
        "add_cluster",
        "cluster:x",
        {"name": "x"},
    )


def test_runs_are_listed_and_approved_only_once(conn):
    cluster, run = _run(conn, "approve")
    info = store.get_run_info(conn, run)
    assert (info.cluster_id, info.name, info.state, info.desired_state) == (
        cluster,
        "approve",
        "planned",
        None,
    )
    assert [r.id for r in store.list_runs(conn, cluster)] == [run]
    assert run in [r.id for r in store.list_runs(conn, None)]
    assert store.approve_run(conn, run) is True
    assert store.approve_run(conn, run) is False
    assert store.get_run_info(conn, run).state == "running"
    assert store.resume_stopped_run(conn, run) is False  # running, not stopped
    store.set_run_state(conn, run, "stopped")
    assert store.resume_stopped_run(conn, run) is True
    info = store.get_run_info(conn, run)
    assert (info.state, info.desired_state) == ("running", "running")


def test_a_run_policy_change_is_what_the_controller_reads_next(conn):
    _, run = _run(conn, "policy")
    store.set_run_policy(conn, run, {"database": "app", "thresholds": {"cpu_pause": 0.95}})
    state, desired, policy = store.get_run(conn, run)
    assert (state, desired) == ("planned", None)
    assert policy == {"database": "app", "thresholds": {"cpu_pause": 0.95}}
    assert store.get_run_info(conn, run).policy == policy


def test_a_task_behind_a_closed_gate_is_not_ready_until_it_opens(conn):
    _, run = _run(conn, "gate")
    a, b = store.add_tasks(conn, run, [_task("a", ("t:1",)), _task("b", ("t:2",))])
    gate = store.add_gate(conn, run, "after pilot", [b])
    [g] = store.list_gates(conn, run)
    assert (g.id, g.name, g.kind, g.state, g.opened_by) == (
        gate,
        "after pilot",
        "manual",
        "closed",
        None,
    )
    assert [t.id for t in store.list_ready_tasks(conn, run)] == [a]
    assert store.open_gate(conn, gate, "otto") is True
    assert store.open_gate(conn, gate, "otto") is False
    assert store.get_gate(conn, gate).opened_by == "otto"
    assert sorted(t.id for t in store.list_ready_tasks(conn, run)) == sorted([a, b])


def test_health_samples_are_listed_since_a_time(conn):
    from datetime import UTC, datetime, timedelta

    cluster, _ = _run(conn, "health")
    t0 = datetime(2026, 12, 22, 12, 0, tzinfo=UTC)
    store.add_health_samples(
        conn,
        cluster,
        [(t0, 1, {"cpu": 0.1}, "green"), (t0 + timedelta(seconds=10), 1, {"cpu": 0.2}, "hold")],
    )
    got = store.list_health_samples(conn, cluster, since=t0 + timedelta(seconds=5))
    assert [(s.node_id, s.metrics, s.level) for s in got] == [(1, {"cpu": 0.2}, "hold")]
    assert len(store.list_health_samples(conn, cluster, since=None)) == 2


def test_a_version_1_control_database_is_upgraded_in_place(connect):
    """A database written before users and gates existed gains them, and its tasks gain
    the gate column, without losing a row."""
    import uuid

    c = connect()
    name = f"jc_v1_{uuid.uuid4().hex[:8]}"
    c.execute(f'CREATE DATABASE "{name}"')
    try:
        old = psycopg.connect(c.info.dsn, dbname=name, autocommit=True)
        for statement in store._SCHEMA_V1:
            old.execute(statement)
        old.execute(store.sql.SQL_CONTROL_SET_SCHEMA_VERSION, (1,))
        cluster, run = _run(old, "v1")
        [tid] = store.add_tasks(old, run, [_task("a")])
        store.apply_schema(old)
        assert store.schema_version(old) == 2
        assert store.get_task(old, tid).name == "a"
        assert [t.id for t in store.list_ready_tasks(old, run)] == [tid]
        old.close()
    finally:
        c.execute(f'DROP DATABASE "{name}" CASCADE')
