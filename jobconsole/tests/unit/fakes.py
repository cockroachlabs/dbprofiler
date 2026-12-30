"""Fakes for the service, API and CLI tests: the control store in memory, with the
same rules as control/store.py where the service depends on them."""

from __future__ import annotations

import uuid
from datetime import UTC, datetime
from typing import Any

from jobconsole import model
from jobconsole import preflight as pf
from jobconsole.health.metrics import Snapshot
from jobconsole.processors.index_rebuild.planner import Plan

PLANTED = "postgresql://example-user:example-password@db.invalid:26257/example-db"


def _now() -> datetime:
    return datetime(2026, 12, 22, 12, 0, tzinfo=UTC)


class FakeRepo:
    def __init__(self) -> None:
        self.users: dict[str, tuple[str, str]] = {}
        self.sessions: dict[str, tuple[str, float]] = {}
        self.audit: list[dict[str, Any]] = []
        self.clusters: dict[uuid.UUID, model.Cluster] = {}
        self.runs: dict[uuid.UUID, model.RunInfo] = {}
        self.tasks: dict[uuid.UUID, model.Task] = {}
        self.events: list[model.Event] = []
        self.samples: list[model.HealthSample] = []
        self.gates: dict[uuid.UUID, model.Gate] = {}
        self.edges: list[tuple[uuid.UUID, uuid.UUID]] = []
        self.clock = 1_000_000.0

    # users and sessions
    def create_user(self, name: str, password_hash: str, role: str) -> None:
        if name in self.users:
            raise ValueError(f"user {name} exists")
        self.users[name] = (password_hash, role)

    def get_user(self, name: str) -> tuple[str, str, str] | None:
        found = self.users.get(name)
        return None if found is None else (name, found[0], found[1])

    def list_users(self) -> list[tuple[str, str]]:
        return sorted((n, r) for n, (_, r) in self.users.items())

    def create_session(self, token_hash: str, user: str, seconds: int) -> None:
        self.sessions[token_hash] = (user, self.clock + seconds)

    def session_user(self, token_hash: str) -> tuple[str, str] | None:
        found = self.sessions.get(token_hash)
        if found is None or found[1] <= self.clock:
            return None
        return found[0], self.users[found[0]][1]

    def delete_session(self, token_hash: str) -> None:
        self.sessions.pop(token_hash, None)

    def append_audit(self, actor: str, action: str, target: str, detail: dict[str, Any]) -> None:
        self.audit.append({"actor": actor, "action": action, "target": target, "detail": detail})

    # clusters
    def create_cluster(self, name: str, conn_secret_ref: str) -> uuid.UUID:
        if any(c.name == name for c in self.clusters.values()):
            raise ValueError(f"cluster {name} exists")
        cid = uuid.uuid4()
        self.clusters[cid] = model.Cluster(cid, name, conn_secret_ref, {}, None)
        return cid

    def get_cluster(self, cluster_id: uuid.UUID) -> model.Cluster:
        return self.clusters[cluster_id]

    def list_clusters(self) -> list[model.Cluster]:
        return sorted(self.clusters.values(), key=lambda c: c.name)

    def set_cluster_profile(self, cluster_id: uuid.UUID, profile: dict[str, Any]) -> None:
        c = self.clusters[cluster_id]
        self.clusters[cluster_id] = model.Cluster(c.id, c.name, c.conn_secret_ref, profile, None)

    # runs and tasks
    def create_run(
        self, cluster_id: uuid.UUID, *, name: str, kind: str, policy: dict[str, Any]
    ) -> uuid.UUID:
        rid = uuid.uuid4()
        self.runs[rid] = model.RunInfo(rid, cluster_id, name, kind, policy, "planned", None, _now())
        return rid

    def get_run_info(self, run_id: uuid.UUID) -> model.RunInfo:
        return self.runs[run_id]

    def list_runs(self, cluster_id: uuid.UUID | None) -> list[model.RunInfo]:
        return [r for r in self.runs.values() if cluster_id is None or r.cluster_id == cluster_id]

    def approve_run(self, run_id: uuid.UUID) -> bool:
        r = self.runs[run_id]
        if r.state != "planned":
            return False
        self.runs[run_id] = _replace(r, state="running")
        return True

    def resume_stopped_run(self, run_id: uuid.UUID) -> bool:
        r = self.runs[run_id]
        if r.state != "stopped":
            return False
        self.runs[run_id] = _replace(r, state="running", desired_state="running")
        return True

    def set_run_policy(self, run_id: uuid.UUID, policy: dict[str, Any]) -> None:
        self.runs[run_id] = _replace(self.runs[run_id], policy=dict(policy))

    def set_run_desired_state(self, run_id: uuid.UUID, state: str) -> None:
        model.check_run_desired_state(state)
        self.runs[run_id] = _replace(self.runs[run_id], desired_state=state)

    def write_plan(self, run_id: uuid.UUID, plan: Plan) -> list[uuid.UUID]:
        ids = []
        for t in plan.tasks:
            tid = uuid.uuid4()
            self.tasks[tid] = model.Task(
                tid,
                run_id,
                t.kind,
                t.name,
                t.size_class,
                tuple(t.resource_keys),
                t.spec,
                t.priority,
                "pending",
                None,
                None,
                0,
            )
            ids.append(tid)
        self.edges.extend((ids[t], ids[d]) for t, d in plan.edges)
        return ids

    def list_edges(self, run_id: uuid.UUID) -> list[tuple[uuid.UUID, uuid.UUID]]:
        return sorted((t, d) for t, d in self.edges if self.tasks[t].run_id == run_id)

    def list_run_tasks(self, run_id: uuid.UUID) -> list[model.Task]:
        return [t for t in self.tasks.values() if t.run_id == run_id]

    def get_task(self, task_id: uuid.UUID) -> model.Task:
        return self.tasks[task_id]

    def set_task_desired_state(self, task_id: uuid.UUID, state: str) -> None:
        model.check_desired_state(state)
        self.tasks[task_id] = _replace(self.tasks[task_id], desired_state=state)

    # events, health, gates
    def append_event(
        self,
        run_id: uuid.UUID,
        task_id: uuid.UUID | None,
        *,
        actor: str,
        kind: str,
        detail: dict[str, Any],
    ) -> None:
        self.events.append(model.Event(run_id, task_id, _now(), actor, kind, detail))

    def list_events(self, run_id: uuid.UUID) -> list[model.Event]:
        return [e for e in self.events if e.run_id == run_id]

    def list_health_samples(
        self, cluster_id: uuid.UUID, since: datetime | None
    ) -> list[model.HealthSample]:
        return [
            s
            for s in self.samples
            if s.cluster_id == cluster_id and (since is None or s.ts >= since)
        ]

    def list_gates(self, run_id: uuid.UUID) -> list[model.Gate]:
        return [g for g in self.gates.values() if g.run_id == run_id]

    def get_gate(self, gate_id: uuid.UUID) -> model.Gate:
        return self.gates[gate_id]

    def open_gate(self, gate_id: uuid.UUID, by: str) -> bool:
        g = self.gates[gate_id]
        if g.state == "open":
            return False
        self.gates[gate_id] = _replace(g, state="open", opened_by=by, opened_at=_now())
        return True


def _replace(obj: Any, **changes: Any) -> Any:
    import dataclasses

    return dataclasses.replace(obj, **changes)


class FakeTarget:
    """Stands in for target connections: records what was asked, or fails like a
    driver whose message carries the connection string."""

    def __init__(self, fail: bool = False) -> None:
        self.fail = fail
        self.opened: list[tuple[str, str | None]] = []

    def __call__(self, url: str, database: str | None) -> Any:
        import psycopg

        self.opened.append((url, database))
        if self.fail:
            raise psycopg.OperationalError(f'connection to server at "{url}" failed')
        return FakeConnection()


class FakeConnection:
    closed = False

    def close(self) -> None:
        self.closed = True

    def __enter__(self) -> FakeConnection:
        return self

    def __exit__(self, *exc: Any) -> None:
        self.close()


def good_report(checked_at: str = "") -> pf.Report:
    facts = pf.Facts(
        user="jobconsole_ctl",
        database="app",
        version="CockroachDB CCL v25.4.0 (x86_64-pc-linux-gnu)",
        is_admin=False,
        session={
            "autocommit_before_ddl": "on",
            "default_transaction_read_only": "off",
            "statement_timeout": "0",
        },
        system_privileges=dict.fromkeys(pf.SYSTEM_PRIVILEGES, True),
        tables=(pf.TablePrivileges(110, "public", "orders", True, True),),
        snapshot=Snapshot.unavailable("x"),
        settings={"backfill_buffer": "512 MiB", "cluster_auto_stats": True},
        backups=(),
    )
    report = pf.evaluate(facts, checked_at=checked_at)
    # Metrics are faked as unavailable above; pretend they passed so the report is ok.
    checks = tuple(
        pf.Check(c.name, "pass", c.detail) if c.name in ("metrics", "disk") else c
        for c in report.checks
    )
    return pf.Report(checks=checks, profile=report.profile | {"ok": True, "problems": []})


def bad_report() -> pf.Report:
    report = good_report()
    checks = tuple(
        pf.Check(c.name, "fail", "missing", ("GRANT SYSTEM VIEWJOB TO jobconsole_ctl;",))
        if c.name == "privilege VIEWJOB"
        else c
        for c in report.checks
    )
    return pf.Report(checks=checks, profile=report.profile | {"ok": False})
