"""Reads and writes of the control database.

Every function takes an open psycopg connection in autocommit mode. Statements come
from jobconsole.sql; nothing here writes SQL of its own.
"""

from __future__ import annotations

import time
from collections.abc import Callable, Iterable, Sequence
from typing import Any, TypeVar
from uuid import UUID

import psycopg
from psycopg.types.json import Jsonb

from jobconsole import model, sql

SCHEMA_VERSION = 2

# Version 1, kept so a test can build an old database and prove the upgrade.
_SCHEMA_V1 = (
    sql.SQL_CONTROL_DDL_SCHEMA_VERSION,
    sql.SQL_CONTROL_DDL_CLUSTERS,
    sql.SQL_CONTROL_DDL_RUNS,
    sql.SQL_CONTROL_DDL_TASKS,
    sql.SQL_CONTROL_DDL_TASK_EDGES,
    sql.SQL_CONTROL_DDL_EVENTS,
    sql.SQL_CONTROL_DDL_HEALTH_SAMPLES,
    sql.SQL_CONTROL_DDL_SUGGESTIONS,
)
_SCHEMA = (
    *_SCHEMA_V1,
    sql.SQL_CONTROL_DDL_USERS,
    sql.SQL_CONTROL_DDL_SESSIONS,
    sql.SQL_CONTROL_DDL_AUDIT,
    sql.SQL_CONTROL_DDL_GATES,
    sql.SQL_CONTROL_DDL_TASK_GATE,
)

T = TypeVar("T")


class SchemaMismatch(RuntimeError):
    """The control database was written by a newer console."""


class CycleError(ValueError):
    """Adding these edges would make the dependency graph cyclic."""


def _retrying(fn: Callable[[], T], attempts: int = 8) -> T:
    """Run fn, retrying CockroachDB serialization failures (SQLSTATE 40001)."""
    for attempt in range(attempts):
        try:
            return fn()
        except psycopg.errors.SerializationFailure:
            if attempt == attempts - 1:
                raise
            time.sleep(0.01 * 2**attempt)
    raise AssertionError("unreachable")


# --- schema ---------------------------------------------------------------------------


def schema_version(conn: psycopg.Connection) -> int | None:
    row = conn.execute(sql.SQL_CONTROL_GET_SCHEMA_VERSION).fetchone()
    return row[0] if row else None


def apply_schema(conn: psycopg.Connection) -> None:
    """Create the control tables if missing. Refuses a database a newer console wrote."""
    conn.execute(sql.SQL_CONTROL_DDL_SCHEMA_VERSION)
    found = schema_version(conn)
    if found is not None and found > SCHEMA_VERSION:
        raise SchemaMismatch(
            f"control database is at schema version {found}; "
            f"this console understands up to {SCHEMA_VERSION}"
        )
    for statement in _SCHEMA[1:]:
        conn.execute(statement)
    conn.execute(sql.SQL_CONTROL_SET_SCHEMA_VERSION, (SCHEMA_VERSION,))


# --- clusters and runs ----------------------------------------------------------------


def create_cluster(conn: psycopg.Connection, *, name: str, conn_secret_ref: str) -> UUID:
    """Register a cluster. conn_secret_ref names where its connection string is kept;
    the string itself never enters the control database."""
    return conn.execute(sql.SQL_CONTROL_INSERT_CLUSTER, (name, conn_secret_ref)).fetchone()[0]


def get_cluster(conn: psycopg.Connection, cluster_id: UUID) -> model.Cluster:
    row = conn.execute(sql.SQL_CONTROL_GET_CLUSTER, (cluster_id,)).fetchone()
    if row is None:
        raise KeyError(cluster_id)
    return model.Cluster(*row)


def list_clusters(conn: psycopg.Connection) -> list[model.Cluster]:
    return [model.Cluster(*r) for r in conn.execute(sql.SQL_CONTROL_LIST_CLUSTERS)]


def set_cluster_profile(
    conn: psycopg.Connection, cluster_id: UUID, profile: dict[str, Any]
) -> None:
    """Record what preflight found: nodes, memory, disk, settings, backups."""
    conn.execute(sql.SQL_CONTROL_SET_CLUSTER_PROFILE, (Jsonb(profile), cluster_id))


def create_run(
    conn: psycopg.Connection, cluster_id: UUID, *, name: str, kind: str, policy: dict[str, Any]
) -> UUID:
    row = conn.execute(sql.SQL_CONTROL_INSERT_RUN, (cluster_id, name, kind, Jsonb(policy)))
    return row.fetchone()[0]


# --- tasks and edges ------------------------------------------------------------------


def _task(row: Sequence[Any]) -> model.Task:
    return model.Task(
        id=row[0],
        run_id=row[1],
        kind=row[2],
        name=row[3],
        size_class=row[4],
        resource_keys=tuple(row[5]),
        spec=row[6],
        priority=row[7],
        state=row[8],
        desired_state=row[9],
        current_step=row[10],
        attempts=row[11],
        crdb_job_ids=tuple(int(j) for j in row[12]),
        started_at=row[13],
        finished_at=row[14],
    )


def add_tasks(conn: psycopg.Connection, run_id: UUID, tasks: Iterable[model.NewTask]) -> list[UUID]:
    """Insert tasks in one transaction and return their IDs in the same order."""
    ids = []
    with conn.transaction():
        for t in tasks:
            row = conn.execute(
                sql.SQL_CONTROL_INSERT_TASK,
                (
                    run_id,
                    t.kind,
                    t.name,
                    t.size_class,
                    list(t.resource_keys),
                    Jsonb(t.spec),
                    t.priority,
                ),
            ).fetchone()
            ids.append(row[0])
    return ids


def get_task(conn: psycopg.Connection, task_id: UUID) -> model.Task:
    row = conn.execute(sql.SQL_CONTROL_GET_TASK, (task_id,)).fetchone()
    if row is None:
        raise KeyError(task_id)
    return _task(row)


def list_edges(conn: psycopg.Connection, run_id: UUID) -> list[tuple[UUID, UUID]]:
    return [tuple(r) for r in conn.execute(sql.SQL_CONTROL_LIST_EDGES, (run_id,))]


def add_edges(conn: psycopg.Connection, run_id: UUID, edges: Iterable[tuple[UUID, UUID]]) -> None:
    """Add (task, depends_on) edges within one run, all or nothing.

    Refuses an edge between tasks of different runs, and any set of edges that would
    make the run's graph cyclic.
    """
    edges = list(edges)
    with conn.transaction():
        nodes = list({n for edge in edges for n in edge})
        found = {r[0] for r in conn.execute(sql.SQL_CONTROL_TASKS_IN_RUN, (run_id, nodes))}
        missing = set(nodes) - found
        if missing:
            raise ValueError(f"tasks not in run {run_id}: {sorted(map(str, missing))}")
        cycle = model.find_cycle(list_edges(conn, run_id) + edges)
        if cycle is not None:
            raise CycleError("dependency cycle: " + " -> ".join(map(str, cycle)))
        for task_id, depends_on in edges:
            conn.execute(sql.SQL_CONTROL_INSERT_EDGE, (task_id, depends_on))


def set_task_state(conn: psycopg.Connection, task_id: UUID, state: str) -> None:
    model.check_task_state(state)
    conn.execute(sql.SQL_CONTROL_SET_TASK_STATE, (state, state, state, task_id))


def set_task_desired_state(conn: psycopg.Connection, task_id: UUID, state: str) -> None:
    model.check_desired_state(state)
    conn.execute(sql.SQL_CONTROL_SET_TASK_DESIRED_STATE, (state, task_id))


def list_run_tasks(conn: psycopg.Connection, run_id: UUID) -> list[model.Task]:
    return [_task(r) for r in conn.execute(sql.SQL_CONTROL_LIST_RUN_TASKS, (run_id,))]


def set_task_step(
    conn: psycopg.Connection, task_id: UUID, step: str | None, job_ids: Sequence[int]
) -> None:
    conn.execute(sql.SQL_CONTROL_SET_TASK_STEP, (step, list(job_ids), task_id))


def fail_task(conn: psycopg.Connection, task_id: UUID, error: str) -> None:
    conn.execute(sql.SQL_CONTROL_FAIL_TASK, (error, task_id))


def get_run(conn: psycopg.Connection, run_id: UUID) -> tuple[str, str | None, dict[str, Any]]:
    """(state, desired_state, policy) of a run."""
    row = conn.execute(sql.SQL_CONTROL_GET_RUN, (run_id,)).fetchone()
    if row is None:
        raise KeyError(run_id)
    return row[0], row[1], row[2] or {}


def set_run_policy(conn: psycopg.Connection, run_id: UUID, policy: dict[str, Any]) -> None:
    conn.execute(sql.SQL_CONTROL_SET_RUN_POLICY, (Jsonb(policy), run_id))


def set_run_state(conn: psycopg.Connection, run_id: UUID, state: str) -> None:
    model.check_run_state(state)
    conn.execute(sql.SQL_CONTROL_SET_RUN_STATE, (state, run_id))


def set_run_desired_state(conn: psycopg.Connection, run_id: UUID, state: str) -> None:
    model.check_run_desired_state(state)
    conn.execute(sql.SQL_CONTROL_SET_RUN_DESIRED_STATE, (state, run_id))


def get_run_info(conn: psycopg.Connection, run_id: UUID) -> model.RunInfo:
    row = conn.execute(sql.SQL_CONTROL_GET_RUN_INFO, (run_id,)).fetchone()
    if row is None:
        raise KeyError(run_id)
    return model.RunInfo(*row)


def list_runs(conn: psycopg.Connection, cluster_id: UUID | None) -> list[model.RunInfo]:
    """Newest first; every cluster's when cluster_id is None."""
    rows = conn.execute(sql.SQL_CONTROL_LIST_RUNS, (cluster_id, cluster_id))
    return [model.RunInfo(*r) for r in rows]


def approve_run(conn: psycopg.Connection, run_id: UUID) -> bool:
    """Approve a planned run's dry-run plan. False if it was not planned."""
    return conn.execute(sql.SQL_CONTROL_APPROVE_RUN, (run_id,)).fetchone() is not None


def resume_stopped_run(conn: psycopg.Connection, run_id: UUID) -> bool:
    """Let a run the health rules stopped go on. False if it was not stopped."""
    return conn.execute(sql.SQL_CONTROL_RESUME_STOPPED_RUN, (run_id,)).fetchone() is not None


def set_cluster_health(conn: psycopg.Connection, cluster_id: UUID, level: str) -> None:
    conn.execute(sql.SQL_CONTROL_SET_CLUSTER_HEALTH, (level, cluster_id))


def list_ready_tasks(conn: psycopg.Connection, run_id: UUID) -> list[model.Task]:
    return [_task(r) for r in conn.execute(sql.SQL_CONTROL_LIST_READY_TASKS, (run_id,))]


# --- events and the lease -------------------------------------------------------------


def append_event(
    conn: psycopg.Connection,
    run_id: UUID,
    task_id: UUID | None,
    *,
    actor: str,
    kind: str,
    detail: dict[str, Any],
) -> None:
    conn.execute(sql.SQL_CONTROL_INSERT_EVENT, (run_id, task_id, actor, kind, Jsonb(detail)))


def list_events(conn: psycopg.Connection, run_id: UUID) -> list[model.Event]:
    return [model.Event(*r) for r in conn.execute(sql.SQL_CONTROL_LIST_EVENTS, (run_id,))]


def claim_lease(conn: psycopg.Connection, cluster_id: UUID, *, holder: str, seconds: int) -> bool:
    """Take or renew the controller lease on a cluster. True if holder now has it."""

    def attempt() -> bool:
        row = conn.execute(
            sql.SQL_CONTROL_CLAIM_LEASE, (holder, seconds, cluster_id, holder)
        ).fetchone()
        return row is not None

    return _retrying(attempt)


# --- users, sessions and the audit log ------------------------------------------------


def create_user(conn: psycopg.Connection, name: str, password_hash: str, role: str) -> None:
    conn.execute(sql.SQL_CONTROL_INSERT_USER, (name, password_hash, role))


def get_user(conn: psycopg.Connection, name: str) -> tuple[str, str, str] | None:
    """(name, password_hash, role), or None."""
    row = conn.execute(sql.SQL_CONTROL_GET_USER, (name,)).fetchone()
    return None if row is None else (row[0], row[1], row[2])


def list_users(conn: psycopg.Connection) -> list[tuple[str, str]]:
    return [(r[0], r[1]) for r in conn.execute(sql.SQL_CONTROL_LIST_USERS)]


def create_session(conn: psycopg.Connection, token_hash: str, user: str, seconds: int) -> None:
    conn.execute(sql.SQL_CONTROL_INSERT_SESSION, (token_hash, user, seconds))


def session_user(conn: psycopg.Connection, token_hash: str) -> tuple[str, str] | None:
    """(name, role) of an unexpired session, or None."""
    row = conn.execute(sql.SQL_CONTROL_SESSION_USER, (token_hash,)).fetchone()
    return None if row is None else (row[0], row[1])


def delete_session(conn: psycopg.Connection, token_hash: str) -> None:
    conn.execute(sql.SQL_CONTROL_DELETE_SESSION, (token_hash,))


def append_audit(
    conn: psycopg.Connection, actor: str, action: str, target: str, detail: dict[str, Any]
) -> None:
    conn.execute(sql.SQL_CONTROL_INSERT_AUDIT, (actor, action, target, Jsonb(detail)))


def list_audit(conn: psycopg.Connection, *, limit: int = 100) -> list[model.AuditEntry]:
    """Newest first."""
    return [model.AuditEntry(*r) for r in conn.execute(sql.SQL_CONTROL_LIST_AUDIT, (limit,))]


# --- gates ----------------------------------------------------------------------------


def add_gate(
    conn: psycopg.Connection,
    run_id: UUID,
    name: str,
    task_ids: Sequence[UUID],
    *,
    kind: str = "manual",
    rule: str | None = None,
) -> UUID:
    """A closed gate in front of task_ids. Only manual gates for now: nothing evaluates
    an automatic gate's rule yet."""
    if kind != "manual":
        raise ValueError("only manual gates are supported so far")
    with conn.transaction():
        gate_id = conn.execute(sql.SQL_CONTROL_INSERT_GATE, (run_id, name, kind, rule)).fetchone()[
            0
        ]
        conn.execute(sql.SQL_CONTROL_SET_TASK_GATE, (gate_id, run_id, list(task_ids)))
    return gate_id


def get_gate(conn: psycopg.Connection, gate_id: UUID) -> model.Gate:
    row = conn.execute(sql.SQL_CONTROL_GET_GATE, (gate_id,)).fetchone()
    if row is None:
        raise KeyError(gate_id)
    return model.Gate(*row)


def list_gates(conn: psycopg.Connection, run_id: UUID) -> list[model.Gate]:
    return [model.Gate(*r) for r in conn.execute(sql.SQL_CONTROL_LIST_GATES, (run_id,))]


def open_gate(conn: psycopg.Connection, gate_id: UUID, by: str) -> bool:
    """Open a closed gate. False if it was already open."""
    return conn.execute(sql.SQL_CONTROL_OPEN_GATE, (by, gate_id)).fetchone() is not None


# --- health samples -------------------------------------------------------------------


def add_health_samples(
    conn: psycopg.Connection,
    cluster_id: UUID,
    samples: Iterable[tuple[Any, int, dict[str, Any], str]],
) -> None:
    """(ts, node_id, metrics, level) rows for one cluster."""
    with conn.transaction():
        for ts, node_id, metrics, level in samples:
            conn.execute(
                sql.SQL_CONTROL_INSERT_HEALTH_SAMPLE,
                (cluster_id, ts, node_id, Jsonb(metrics), level),
            )


def list_health_samples(
    conn: psycopg.Connection, cluster_id: UUID, since: Any | None, *, limit: int = 10_000
) -> list[model.HealthSample]:
    rows = conn.execute(sql.SQL_CONTROL_LIST_HEALTH_SAMPLES, (cluster_id, since, since, limit))
    return [model.HealthSample(*r) for r in rows]
