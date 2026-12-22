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
