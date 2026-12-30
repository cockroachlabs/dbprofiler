"""The operator actions: what a person can ask the console to do, through the API or
the CLI. Both are thin layers over this module, so a rule here holds for both.

Every action checks the actor's role (jobconsole.auth), and every change is written to
the audit log with the actor's name. Actions on a run also append an event to the
run's log, so the event log shows who asked and why. Actions never start, pause or
cancel work themselves: they set a desired state, and the controller reconciles toward
it (see controller/loop.py).

Connection strings are resolved from their secret reference only when a target is
opened, and never written anywhere. A target that cannot be reached is reported by the
driver's class name alone: libpq's messages carry the host and the user.

The control database is reached through a Repo: StoreRepo forwards each call to
control.store on a fresh connection; the unit tests use an in-memory one.
"""

from __future__ import annotations

import dataclasses
import os
import socket
from collections import Counter
from collections.abc import Callable, Collection, Mapping, Sequence
from datetime import UTC, datetime
from typing import Any, Protocol, TypeVar
from uuid import UUID

import psycopg

from jobconsole import auth, model, other_jobs, preflight, secret_refs
from jobconsole.control import store
from jobconsole.controller import loop as lp
from jobconsole.controller.admission import AdmissionPolicy
from jobconsole.controller.lanes import Lanes
from jobconsole.health.rules import HealthRules, Thresholds, with_overrides
from jobconsole.processors.index_rebuild import planner
from jobconsole.processors.index_rebuild.executor import IndexRebuildExecutor
from jobconsole.processors.index_rebuild.planner import Plan

SESSION_SECONDS = 12 * 3600
# The other-jobs line is read from the target at most this often, however many people
# have the UI open.
OTHER_JOBS_SECONDS = 15

T = TypeVar("T")


class Denied(PermissionError):
    """The actor's role does not allow this action."""


class NotFound(LookupError):
    """No such cluster, run, task or gate."""


class Conflict(RuntimeError):
    """The request does not fit the current state, such as approving a run twice."""


class TargetUnavailable(RuntimeError):
    """The target cluster could not be reached or queried. The message is only the
    driver's class name. stage is "connect" or "query"; error is that class name."""

    def __init__(self, message: str, *, stage: str = "connect", error: str = "") -> None:
        super().__init__(message)
        self.stage = stage
        self.error = error


@dataclasses.dataclass(frozen=True)
class User:
    name: str
    role: str


# --- the control database -------------------------------------------------------------


class Repo(Protocol):
    def create_user(self, name: str, password_hash: str, role: str) -> None: ...
    def get_user(self, name: str) -> tuple[str, str, str] | None: ...
    def list_users(self) -> list[tuple[str, str]]: ...
    def create_session(self, token_hash: str, user: str, seconds: int) -> None: ...
    def session_user(self, token_hash: str) -> tuple[str, str] | None: ...
    def delete_session(self, token_hash: str) -> None: ...
    def append_audit(
        self, actor: str, action: str, target: str, detail: dict[str, Any]
    ) -> None: ...
    def create_cluster(self, name: str, conn_secret_ref: str) -> UUID: ...
    def get_cluster(self, cluster_id: UUID) -> model.Cluster: ...
    def list_clusters(self) -> list[model.Cluster]: ...
    def set_cluster_profile(self, cluster_id: UUID, profile: dict[str, Any]) -> None: ...
    def create_run(
        self, cluster_id: UUID, *, name: str, kind: str, policy: dict[str, Any]
    ) -> UUID: ...
    def get_run_info(self, run_id: UUID) -> model.RunInfo: ...
    def list_runs(self, cluster_id: UUID | None) -> list[model.RunInfo]: ...
    def approve_run(self, run_id: UUID) -> bool: ...
    def resume_stopped_run(self, run_id: UUID) -> bool: ...
    def set_run_desired_state(self, run_id: UUID, state: str) -> None: ...
    def set_run_policy(self, run_id: UUID, policy: dict[str, Any]) -> None: ...
    def write_plan(self, run_id: UUID, plan: Plan) -> Sequence[UUID]: ...
    def list_run_tasks(self, run_id: UUID) -> list[model.Task]: ...
    def list_edges(self, run_id: UUID) -> list[tuple[UUID, UUID]]: ...
    def get_task(self, task_id: UUID) -> model.Task: ...
    def set_task_desired_state(self, task_id: UUID, state: str) -> None: ...
    def append_event(
        self,
        run_id: UUID,
        task_id: UUID | None,
        *,
        actor: str,
        kind: str,
        detail: dict[str, Any],
    ) -> None: ...
    def list_events(self, run_id: UUID) -> list[model.Event]: ...
    def list_health_samples(
        self, cluster_id: UUID, since: datetime | None
    ) -> list[model.HealthSample]: ...
    def list_gates(self, run_id: UUID) -> list[model.Gate]: ...
    def get_gate(self, gate_id: UUID) -> model.Gate: ...
    def open_gate(self, gate_id: UUID, by: str) -> bool: ...


class StoreRepo:
    """Repo over control.store: one short-lived connection per call."""

    def __init__(self, connect: Callable[[], psycopg.Connection]) -> None:
        self._connect = connect

    def _do(self, fn: Callable[..., T], *args: Any, **kwargs: Any) -> T:
        try:
            with self._connect() as conn:
                return fn(conn, *args, **kwargs)
        except psycopg.errors.UniqueViolation:
            raise Conflict("that name is already taken") from None

    def create_user(self, name: str, password_hash: str, role: str) -> None:
        self._do(store.create_user, name, password_hash, role)

    def get_user(self, name: str) -> tuple[str, str, str] | None:
        return self._do(store.get_user, name)

    def list_users(self) -> list[tuple[str, str]]:
        return self._do(store.list_users)

    def create_session(self, token_hash: str, user: str, seconds: int) -> None:
        self._do(store.create_session, token_hash, user, seconds)

    def session_user(self, token_hash: str) -> tuple[str, str] | None:
        return self._do(store.session_user, token_hash)

    def delete_session(self, token_hash: str) -> None:
        self._do(store.delete_session, token_hash)

    def append_audit(self, actor: str, action: str, target: str, detail: dict[str, Any]) -> None:
        self._do(store.append_audit, actor, action, target, detail)

    def create_cluster(self, name: str, conn_secret_ref: str) -> UUID:
        return self._do(store.create_cluster, name=name, conn_secret_ref=conn_secret_ref)

    def get_cluster(self, cluster_id: UUID) -> model.Cluster:
        return self._do(store.get_cluster, cluster_id)

    def list_clusters(self) -> list[model.Cluster]:
        return self._do(store.list_clusters)

    def set_cluster_profile(self, cluster_id: UUID, profile: dict[str, Any]) -> None:
        self._do(store.set_cluster_profile, cluster_id, profile)

    def create_run(self, cluster_id: UUID, *, name: str, kind: str, policy: dict[str, Any]) -> UUID:
        return self._do(store.create_run, cluster_id, name=name, kind=kind, policy=policy)

    def get_run_info(self, run_id: UUID) -> model.RunInfo:
        return self._do(store.get_run_info, run_id)

    def list_runs(self, cluster_id: UUID | None) -> list[model.RunInfo]:
        return self._do(store.list_runs, cluster_id)

    def approve_run(self, run_id: UUID) -> bool:
        return self._do(store.approve_run, run_id)

    def resume_stopped_run(self, run_id: UUID) -> bool:
        return self._do(store.resume_stopped_run, run_id)

    def set_run_desired_state(self, run_id: UUID, state: str) -> None:
        self._do(store.set_run_desired_state, run_id, state)

    def set_run_policy(self, run_id: UUID, policy: dict[str, Any]) -> None:
        self._do(store.set_run_policy, run_id, policy)

    def write_plan(self, run_id: UUID, plan: Plan) -> Sequence[UUID]:
        return self._do(planner.write_plan, run_id, plan)

    def list_run_tasks(self, run_id: UUID) -> list[model.Task]:
        return self._do(store.list_run_tasks, run_id)

    def list_edges(self, run_id: UUID) -> list[tuple[UUID, UUID]]:
        return self._do(store.list_edges, run_id)

    def get_task(self, task_id: UUID) -> model.Task:
        return self._do(store.get_task, task_id)

    def set_task_desired_state(self, task_id: UUID, state: str) -> None:
        self._do(store.set_task_desired_state, task_id, state)

    def append_event(
        self,
        run_id: UUID,
        task_id: UUID | None,
        *,
        actor: str,
        kind: str,
        detail: dict[str, Any],
    ) -> None:
        self._do(store.append_event, run_id, task_id, actor=actor, kind=kind, detail=detail)

    def list_events(self, run_id: UUID) -> list[model.Event]:
        return self._do(store.list_events, run_id)

    def list_health_samples(
        self, cluster_id: UUID, since: datetime | None
    ) -> list[model.HealthSample]:
        return self._do(store.list_health_samples, cluster_id, since)

    def list_gates(self, run_id: UUID) -> list[model.Gate]:
        return self._do(store.list_gates, run_id)

    def get_gate(self, gate_id: UUID) -> model.Gate:
        return self._do(store.get_gate, gate_id)

    def open_gate(self, gate_id: UUID, by: str) -> bool:
        return self._do(store.open_gate, gate_id, by)


# --- helpers --------------------------------------------------------------------------


def connect_target(url: str, database: str | None) -> psycopg.Connection:
    if database:
        return psycopg.connect(url, dbname=database, autocommit=True)
    return psycopg.connect(url, autocommit=True)


def _default_plan(conn: psycopg.Connection) -> Plan:
    return planner.plan(planner.read_catalog(conn))


def _default_preflight(
    conn: psycopg.Connection, scope: Collection[int] | None = None
) -> preflight.Report:
    return preflight.run(conn, scope=scope)


def jsonable(value: Any) -> Any:
    """Plain JSON values: dataclasses become dicts, UUIDs and times become strings."""
    if dataclasses.is_dataclass(value) and not isinstance(value, type):
        return {f.name: jsonable(getattr(value, f.name)) for f in dataclasses.fields(value)}
    if isinstance(value, dict):
        return {str(k): jsonable(v) for k, v in value.items()}
    if isinstance(value, list | tuple):
        return [jsonable(v) for v in value]
    if isinstance(value, UUID):
        return str(value)
    if isinstance(value, datetime):
        return value.isoformat()
    return value


def _task_json(t: model.Task) -> dict[str, Any]:
    return {
        "id": str(t.id),
        "run_id": str(t.run_id),
        "name": t.name,
        "kind": t.kind,
        "size_class": t.size_class,
        "state": t.state,
        "desired_state": t.desired_state,
        "current_step": t.current_step,
        "attempts": t.attempts,
        "crdb_job_ids": list(t.crdb_job_ids),
        "resource_keys": list(t.resource_keys),
        "priority": t.priority,
        "spec": jsonable(t.spec),
        "started_at": jsonable(t.started_at),
        "finished_at": jsonable(t.finished_at),
    }


def _lanes(events: Sequence[model.Event]) -> dict[str, dict[str, int]]:
    """Lane caps and current concurrency as the controller last reported them. The
    controller keeps lanes in memory; its events say when they change, so replaying
    them from the starting values gives the UI the same numbers."""
    lanes = Lanes()
    caps, current = dict(lanes.caps), dict(lanes.current)
    for e in events:
        if e.kind == "controller_started" and isinstance(e.detail.get("lanes"), dict):
            # A (re)started controller begins from its own caps and current limits.
            started = e.detail["lanes"]
            caps.update({k: int(v) for k, v in started.get("caps", {}).items() if k in caps})
            current.update(
                {k: int(v) for k, v in started.get("current", {}).items() if k in current}
            )
        elif e.kind == "lane_grown" and e.detail.get("lane") in current:
            current[e.detail["lane"]] = int(e.detail["current"])
        elif e.kind == "pause" and isinstance(e.detail.get("lanes"), dict):
            current.update({k: int(v) for k, v in e.detail["lanes"].items() if k in current})
    return {"caps": caps, "current": current}


def _health_windows(events: Sequence[model.Event]) -> tuple[float, float]:
    """The health windows the run's controller uses (between a table's indexes, after
    its last), as it said when it started; the product defaults when no controller has
    started yet."""
    default = lp.LoopPolicy()
    for e in reversed(events):
        if e.kind == "controller_started" and e.detail.get("health_window_seconds"):
            between = float(e.detail["health_window_seconds"])
            final = e.detail.get("final_health_window_seconds")
            return between, float(final) if final else between
    return default.health_window_seconds, default.final_health_window_seconds


def _blackouts(events: Sequence[model.Event], now: float) -> list[dict[str, Any]]:
    """The blackout windows the controller last reported that have not ended yet."""
    for e in reversed(events):
        if e.kind == "blackouts":
            return [
                w
                for w in e.detail.get("windows", [])
                if isinstance(w, dict) and float(w.get("end", 0)) > now
            ]
    return []


def _thresholds(t: Thresholds) -> dict[str, Any]:
    """The hold and pause lines the UI draws on its charts. Fractions, except P99."""
    return {
        "cpu": {"hold": t.cpu_hold, "pause": t.cpu_pause},
        "memory": {"hold": t.memory_hold, "pause": t.memory_pause},
        "io": {"hold": t.io_hold, "pause": t.io_pause},
        "disk_free_floor": t.disk_free_floor,
        "p99_limit_seconds": t.p99_limit_seconds,
        "p99_hold_share": t.p99_hold_share,
    }


# --- the console ----------------------------------------------------------------------


class Console:
    def __init__(
        self,
        repo: Repo,
        *,
        target_connect: Callable[[str, str | None], Any] = connect_target,
        plan_fn: Callable[[Any], Plan] = _default_plan,
        preflight_fn: Callable[..., preflight.Report] = _default_preflight,
        render_fn: Callable[[Plan], str] = planner.render_plan,
        now: Callable[[], datetime] = lambda: datetime.now(UTC),
        other_jobs_fn: Callable[[Any], other_jobs.Reading] = other_jobs.read,
    ) -> None:
        self.repo = repo
        self._target_connect = target_connect
        self._plan = plan_fn
        self._preflight = preflight_fn
        self._render = render_fn
        self._now = now
        self._other_jobs_fn = other_jobs_fn
        self._other_jobs_cache: dict[UUID, tuple[datetime, dict[str, Any]]] = {}
        # The last reading that worked, per run, shown with its time when a read fails.
        self._other_jobs_good: dict[UUID, dict[str, str]] = {}
        # Verifying against this when the user does not exist keeps a wrong name and a
        # wrong password equally slow.
        self._dummy_hash = auth.hash_password(auth.new_token())

    # --- checks ------------------------------------------------------------------------

    @staticmethod
    def _require(actor: User, action: str) -> None:
        if not auth.allowed(actor.role, action):
            raise Denied(f"{actor.name} ({actor.role}) may not {action.replace('_', ' ')}")

    @staticmethod
    def _found(fn: Callable[..., T], *args: Any) -> T:
        try:
            return fn(*args)
        except KeyError:
            raise NotFound(f"not found: {args[0]}") from None

    def _audit(self, actor: User, action: str, target: str, detail: dict[str, Any]) -> None:
        self.repo.append_audit(actor.name, action, target, detail)

    def _on_target(self, cluster: model.Cluster, database: str | None, fn: Callable[[Any], T]) -> T:
        """Open the cluster's target, run fn on it, close it. Driver errors are reported
        by class name only, wherever they happen."""
        url = secret_refs.resolve(cluster.conn_secret_ref)
        try:
            conn = self._target_connect(url, database)
        except psycopg.Error as e:
            kind = type(e).__name__
            raise TargetUnavailable(
                f"cannot connect to {cluster.name}: {kind}", stage="connect", error=kind
            ) from None
        try:
            return fn(conn)
        except psycopg.Error as e:
            kind = type(e).__name__
            raise TargetUnavailable(
                f"query on {cluster.name} failed: {kind}", stage="query", error=kind
            ) from None
        finally:
            conn.close()

    # --- sign-in -----------------------------------------------------------------------

    def login(self, name: str, password: str) -> str | None:
        """A session token, or None if the name or the password is wrong."""
        found = self.repo.get_user(name)
        stored = found[1] if found else self._dummy_hash
        if not auth.verify_password(password, stored) or found is None:
            return None
        token = auth.new_token()
        self.repo.create_session(auth.token_hash(token), name, SESSION_SECONDS)
        self.repo.append_audit(name, "sign_in", f"user:{name}", {})
        return token

    def user_for_token(self, token: str) -> User | None:
        found = self.repo.session_user(auth.token_hash(token))
        return None if found is None else User(*found)

    def logout(self, token: str) -> None:
        self.repo.delete_session(auth.token_hash(token))

    # --- users -------------------------------------------------------------------------

    def create_user(self, actor: User, name: str, password: str, role: str) -> None:
        self._require(actor, "manage_users")
        auth.check_role(role)
        if not name or not name.isprintable():
            raise ValueError("a user name must be printable and not empty")
        self.repo.create_user(name, auth.hash_password(password), role)
        self._audit(actor, "create_user", f"user:{name}", {"role": role})

    def list_users(self, actor: User) -> list[dict[str, str]]:
        self._require(actor, "manage_users")
        return [{"name": n, "role": r} for n, r in self.repo.list_users()]

    # --- clusters ----------------------------------------------------------------------

    def add_cluster(self, actor: User, *, name: str, secret_ref: str) -> UUID:
        self._require(actor, "manage_clusters")
        secret_refs.check_ref(secret_ref)
        cluster_id = self.repo.create_cluster(name, secret_ref)
        self._audit(actor, "add_cluster", f"cluster:{cluster_id}", {"name": name})
        return cluster_id

    def list_clusters(self, actor: User) -> list[dict[str, Any]]:
        self._require(actor, "view")
        return [self._cluster_json(c) for c in self.repo.list_clusters()]

    def cluster(self, actor: User, cluster_id: UUID) -> dict[str, Any]:
        self._require(actor, "view")
        return self._cluster_json(self._found(self.repo.get_cluster, cluster_id))

    @staticmethod
    def _cluster_json(c: model.Cluster) -> dict[str, Any]:
        # The secret reference stays in the control database.
        return {
            "id": str(c.id),
            "name": c.name,
            "health_level": c.health_level,
            "profile": jsonable(c.profile),
        }

    def cluster_id(self, actor: User, name_or_id: str) -> UUID:
        """For the CLI: a cluster by name or by ID."""
        self._require(actor, "view")
        for c in self.repo.list_clusters():
            if c.name == name_or_id or str(c.id) == name_or_id:
                return c.id
        raise NotFound(f"no cluster named {name_or_id}")

    def preflight(
        self, actor: User, cluster_id: UUID, database: str | None = None
    ) -> preflight.Report:
        """Run preflight as the cluster's console user and store the profile."""
        self._require(actor, "manage_clusters")
        cluster = self._found(self.repo.get_cluster, cluster_id)
        report = self._on_target(cluster, database, self._preflight)
        profile = report.profile | {"checked_at": self._now().isoformat()}
        self.repo.set_cluster_profile(cluster_id, profile)
        self._audit(
            actor,
            "preflight",
            f"cluster:{cluster_id}",
            {"ok": report.ok, "problems": profile["problems"], "database": profile["database"]},
        )
        return preflight.Report(checks=report.checks, profile=profile)

    def health(
        self, actor: User, cluster_id: UUID, since: datetime | None = None
    ) -> list[dict[str, Any]]:
        self._require(actor, "view")
        self._found(self.repo.get_cluster, cluster_id)
        return [jsonable(s) for s in self.repo.list_health_samples(cluster_id, since)]

    # --- runs --------------------------------------------------------------------------

    def create_run(
        self, actor: User, cluster_id: UUID, *, name: str, database: str
    ) -> tuple[UUID, str]:
        """Plan an index rebuild of one database (the dry run) and store it as a planned
        run. Nothing changes on the target until an admin approves the plan."""
        self._require(actor, "create_run")
        cluster = self._found(self.repo.get_cluster, cluster_id)
        plan = self._on_target(cluster, database, self._plan)
        run_id = self.repo.create_run(
            cluster_id, name=name, kind=planner.KIND, policy={"database": database}
        )
        self.repo.write_plan(run_id, plan)
        text = self._render(plan)
        detail = {
            "text": text,
            "tasks": len(plan.tasks),
            "warnings": list(plan.warnings),
            "notes": list(plan.notes),
        }
        self.repo.append_event(run_id, None, actor=actor.name, kind="plan_created", detail=detail)
        self._audit(actor, "create_run", f"run:{run_id}", {"name": name, "tasks": len(plan.tasks)})
        return run_id, text

    def plan(self, actor: User, run_id: UUID) -> dict[str, Any]:
        self._require(actor, "view")
        events = self._found(self.repo.list_events, run_id)
        plans = [e for e in events if e.kind == "plan_created"]
        if not plans:
            raise NotFound(f"no plan for run {run_id}")
        return jsonable(plans[-1].detail)

    def approve_run(self, actor: User, run_id: UUID) -> None:
        """Approve the dry-run plan. Needs a passing preflight of the run's database."""
        self._require(actor, "approve_plan")
        run = self._found(self.repo.get_run_info, run_id)
        profile = self.repo.get_cluster(run.cluster_id).profile
        database = run.policy.get("database")
        if not profile:
            raise Conflict("run preflight for this cluster before approving a plan")
        if profile.get("ok") is not True:
            raise Conflict("the last preflight of this cluster found problems; fix and rerun it")
        if database and profile.get("database") != database:
            raise Conflict(f"run preflight against database {database} before approving")
        if not self.repo.approve_run(run_id):
            raise Conflict(f"only a planned run can be approved; this one is {run.state}")
        self.repo.append_event(run_id, None, actor=actor.name, kind="plan_approved", detail={})
        self._audit(actor, "approve_run", f"run:{run_id}", {})

    def set_run_desired(self, actor: User, run_id: UUID, state: str, reason: str = "") -> None:
        model.check_run_desired_state(state)
        self._require(actor, "cancel" if state == "cancelled" else "pause")
        run = self._found(self.repo.get_run_info, run_id)
        if run.state in ("finished", "cancelled"):
            raise Conflict(f"the run is {run.state}")
        # The health rules stopped this run and it waits for a person: resuming it is
        # that person saying they have looked. Its builds' pause counts start over.
        if state == "running" and run.state == "stopped" and self.repo.resume_stopped_run(run_id):
            detail = {"reason": reason}
            self.repo.append_event(
                run_id, None, actor=actor.name, kind="run_resumed", detail=detail
            )
            self._audit(actor, "resume_stopped_run", f"run:{run_id}", detail)
            return
        self.repo.set_run_desired_state(run_id, state)
        detail = {"state": state, "reason": reason}
        self.repo.append_event(run_id, None, actor=actor.name, kind="desired_state", detail=detail)
        self._audit(actor, "set_run_desired_state", f"run:{run_id}", detail)

    def set_run_thresholds(
        self, actor: User, run_id: UUID, changes: Mapping[str, Any], reason: str = ""
    ) -> None:
        """Change a run's thresholds while it goes on: its controller applies them at its
        next tick. None takes an override away. Checked against the bounds before
        anything is saved; only an admin may change them, and each change is logged."""
        self._require(actor, "change_thresholds")
        run = self._found(self.repo.get_run_info, run_id)
        if run.state in ("finished", "cancelled"):
            raise Conflict(f"the run is {run.state}")
        overrides = {**(run.policy.get("thresholds") or {}), **changes}
        overrides = {k: v for k, v in overrides.items() if v is not None}
        with_overrides(Thresholds(), overrides)  # raises ValueError naming what is refused
        self.repo.set_run_policy(run_id, {**run.policy, "thresholds": overrides})
        detail = {"changes": dict(changes), "reason": reason}
        self.repo.append_event(run_id, None, actor=actor.name, kind="thresholds", detail=detail)
        self._audit(actor, "set_run_thresholds", f"run:{run_id}", detail)

    def set_task_desired(self, actor: User, task_id: UUID, state: str, reason: str = "") -> None:
        model.check_desired_state(state)
        self._require(actor, "cancel" if state == "cancelled" else "pause")
        task = self._found(self.repo.get_task, task_id)
        if task.state in model.FINISHED_STATES:
            raise Conflict(f"the task is {task.state}")
        self.repo.set_task_desired_state(task_id, state)
        detail = {"state": state, "reason": reason}
        self.repo.append_event(
            task.run_id, task_id, actor=actor.name, kind="desired_state", detail=detail
        )
        self._audit(actor, "set_task_desired_state", f"task:{task_id}", detail)

    def runs(self, actor: User, cluster_id: UUID | None = None) -> list[dict[str, Any]]:
        self._require(actor, "view")
        return [jsonable(r) for r in self.repo.list_runs(cluster_id)]

    def run(self, actor: User, run_id: UUID) -> dict[str, Any]:
        self._require(actor, "view")
        run = self._found(self.repo.get_run_info, run_id)
        tasks = self.repo.list_run_tasks(run_id)
        cluster = self.repo.get_cluster(run.cluster_id)
        overrides = run.policy.get("thresholds") or {}
        events = self.repo.list_events(run_id)
        between, final = _health_windows(events)
        return jsonable(run) | {
            "task_counts": dict(Counter(t.state for t in tasks)),
            "health_level": cluster.health_level,
            "cluster_name": cluster.name,
            "lanes": _lanes(events),
            # The defaults (service.build_controller) with the run's overrides, which its
            # controller applies live.
            "thresholds": _thresholds(with_overrides(Thresholds(), overrides)),
            "threshold_overrides": overrides,
            "health_window_seconds": between,
            "final_health_window_seconds": final,
            # Epoch seconds: full backups and other windows in which nothing starts.
            "blackouts": _blackouts(events, self._now().timestamp()),
        }

    def tasks(self, actor: User, run_id: UUID) -> list[dict[str, Any]]:
        self._require(actor, "view")
        self._found(self.repo.get_run_info, run_id)
        return [_task_json(t) for t in self.repo.list_run_tasks(run_id)]

    def edges(self, actor: User, run_id: UUID) -> list[dict[str, str]]:
        self._require(actor, "view")
        self._found(self.repo.get_run_info, run_id)
        return [{"task_id": str(t), "depends_on": str(d)} for t, d in self.repo.list_edges(run_id)]

    def other_jobs(self, actor: User, run_id: UUID) -> dict[str, Any]:
        """The jobs on the run's cluster that the console did not start, in one line.
        Read from the target, at most every OTHER_JOBS_SECONDS per run.

        A failed read is answered, not raised: the line says what went wrong, and the
        last good reading, if any, comes with it as "last_seen" so the UI can still show
        it with its time."""
        self._require(actor, "view")
        run = self._found(self.repo.get_run_info, run_id)
        now = self._now()
        cached = self._other_jobs_cache.get(run_id)
        if cached and (now - cached[0]).total_seconds() < OTHER_JOBS_SECONDS:
            return cached[1]
        cluster = self.repo.get_cluster(run.cluster_id)
        try:
            # Jobs and schema changes are cluster-wide: read them without choosing a
            # database. A run's database can also be one no connection may name, such
            # as "*" for a run over every database.
            reading = self._on_target(cluster, None, self._other_jobs_fn)
        except TargetUnavailable as e:
            last = self._other_jobs_good.get(run_id)
            failed: dict[str, Any] = {
                "line": other_jobs.problem_line(cluster.name, e.stage, e.error, OTHER_JOBS_SECONDS),
                "groups": [],
                "checked_at": now.isoformat(),
                "problem": other_jobs.problem_kind(e.stage, e.error),
                "last_seen": last,
            }
            self._other_jobs_cache[run_id] = (now, failed)
            return failed
        tasks = self.repo.list_run_tasks(run_id)
        own_jobs = {j for t in tasks for j in t.crdb_job_ids}
        own_tables = {
            int(key.split(":", 1)[1])
            for t in tasks
            if t.state in model.HOLDING_STATES
            for key in t.resource_keys
            if key.startswith("table:") and key.split(":", 1)[1].isdigit()
        }
        result = other_jobs.summarize(
            reading.jobs,
            reading.schema_changes,
            own_job_ids=own_jobs,
            own_table_ids=own_tables,
            run_active=run.state == "running",
        ) | {"checked_at": now.isoformat(), "problem": None, "last_seen": None}
        self._other_jobs_cache[run_id] = (now, result)
        self._other_jobs_good[run_id] = {"line": result["line"], "checked_at": now.isoformat()}
        return result

    def events(self, actor: User, run_id: UUID) -> list[dict[str, Any]]:
        self._require(actor, "view")
        self._found(self.repo.get_run_info, run_id)
        return [jsonable(e) for e in self.repo.list_events(run_id)]

    # --- gates -------------------------------------------------------------------------

    def gates(self, actor: User, run_id: UUID) -> list[dict[str, Any]]:
        self._require(actor, "view")
        self._found(self.repo.get_run_info, run_id)
        return [jsonable(g) for g in self.repo.list_gates(run_id)]

    def approve_gate(self, actor: User, gate_id: UUID) -> None:
        self._require(actor, "approve_gate")
        gate = self._found(self.repo.get_gate, gate_id)
        if gate.kind != "manual":
            raise Conflict("an automatic gate opens when its rule passes")
        if not self.repo.open_gate(gate_id, actor.name):
            raise Conflict("the gate is already open")
        detail = {"gate": str(gate_id), "name": gate.name}
        self.repo.append_event(
            gate.run_id, None, actor=actor.name, kind="gate_opened", detail=detail
        )
        self._audit(actor, "approve_gate", f"gate:{gate_id}", detail)


# --- the controller for one run -------------------------------------------------------


def build_controller(
    control_connect: Callable[[], psycopg.Connection],
    run_id: UUID,
    *,
    target_connect: Callable[[str, str | None], psycopg.Connection] = connect_target,
    health: lp.Health | None = None,
    admission_base: AdmissionPolicy | None = None,
    loop_policy: lp.LoopPolicy | None = None,
    executor_disk_floor: float = AdmissionPolicy.disk_free_floor,
    **controller_kwargs: Any,
) -> lp.Controller:
    """The controller loop for one approved run, wired to the real control database and
    target.
    controller_kwargs go to the Controller as they are (submit, alert, lanes)."""
    with control_connect() as conn:
        run = store.get_run_info(conn, run_id)
        cluster = store.get_cluster(conn, run.cluster_id)
    url = secret_refs.resolve(cluster.conn_secret_ref)
    database = run.policy.get("database")

    def target() -> psycopg.Connection:
        return target_connect(url, database)

    return lp.Controller(
        control=lp.StoreControl(
            control_connect,
            run_id=run_id,
            cluster_id=cluster.id,
            holder=f"{socket.gethostname()}-{os.getpid()}",
        ),
        target=lp.SqlTarget(target),
        executors={planner.KIND: IndexRebuildExecutor(target, disk_free_floor=executor_disk_floor)},
        health=health or lp.RulesHealth(HealthRules(Thresholds())),
        admission_policy=admission_base or AdmissionPolicy(),
        policy=loop_policy,
        **controller_kwargs,
    )
