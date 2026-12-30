"""The controller loop: the only module that starts, pauses, resumes or cancels work.

Each tick it reads health, the run and its tasks, and acts:

1. Take or renew the cluster lease. Without it, do nothing.
2. Read the run. A planned run waits for its plan to be approved; a stopped run waits
   for a person to resume it; a cancelled or finished run does nothing more.
3. Judge health and record the level when it changes.
4. Collect the steps that finished since the last tick.
5. Reconcile what operators asked for: a cancelled run or task, a paused run or task,
   a held run.
6. Act on health. Stop pauses everything, restores what changed behaviour, alerts and
   waits. Pause halves the lanes and pauses huge, then large work, then re-checks up
   to three times (two minutes apart, five for disk I/O): healthy resumes, still bad
   stops. The same task paused three times by health also stops the run.
7. Admit ready tasks (green only) into free lane slots that pass admission, and start
   the next step of every running task.

Steps run in worker threads: create_copy blocks until its schema-change job ends, and
a paused job blocks it. So the loop learns a building task's job IDs from the
executor's running_jobs() and records them before it pauses, resumes or cancels one.
Only those recorded jobs are ever controlled.

If the control database cannot be written for two ticks in a row, the loop pauses the
jobs it started and exits: it will not run work it cannot record.

Everything outside is reached through four small interfaces (Control, Target, Health,
the executors), so the unit tests drive the loop with fakes and a fake clock.
"""

from __future__ import annotations

import logging
import time
from collections.abc import Callable, Iterable, Mapping, Sequence
from concurrent.futures import Future, ThreadPoolExecutor
from dataclasses import asdict, dataclass, field, replace
from datetime import UTC, datetime
from typing import Any, Protocol
from uuid import UUID

import psycopg

from jobconsole import model, sql
from jobconsole.control import store
from jobconsole.controller import admission
from jobconsole.controller import backups as bk
from jobconsole.controller.lanes import LANE_ORDER, Lanes
from jobconsole.health import metrics
from jobconsole.health.metrics import Snapshot
from jobconsole.health.rules import Baseline, HealthRules, Thresholds, Verdict, with_overrides
from jobconsole.processors.base import (
    FINAL_HEALTH_WINDOW_SECONDS,
    HEALTH_WINDOW_SECONDS,
    Executor,
    RestoreIncomplete,
    StepError,
    StepResult,
)
from jobconsole.sizing import Sizing

log = logging.getLogger(__name__)

ACTOR = "controller"


class ControlUnavailable(RuntimeError):
    """The control database could not be read or written."""


@dataclass(frozen=True)
class RunState:
    state: str
    desired_state: str | None
    # The run's policy; "thresholds" holds an operator's overrides, applied live.
    policy: Mapping[str, Any] = field(default_factory=dict)


@dataclass(frozen=True)
class LoopPolicy:
    interval_seconds: float = 10.0
    lease_seconds: int = 30
    recheck_seconds: float = 120.0
    recheck_io_seconds: float = 300.0
    max_rechecks: int = 3
    max_pauses_per_task: int = 3
    # A step that asks for one health window waits this long at green: between two
    # indexes of a table, and after its last index (when it gives back its lane slot).
    health_window_seconds: float = HEALTH_WINDOW_SECONDS
    final_health_window_seconds: float = FINAL_HEALTH_WINDOW_SECONDS
    # Missed control writes in a row before the loop pauses its jobs and exits.
    control_loss_ticks: int = 2
    # Unexpected errors in a row from one step before its task fails.
    max_step_errors: int = 3
    # How long after admission a build counts against memory on its estimate, before
    # the RSS that nodes report can be trusted to include it.
    memory_ramp_seconds: float = 60.0
    # Health samples for the UI charts are saved at most this often: the design's
    # 30 s metrics cadence, and few enough rows that a 6 h chart stays small.
    sample_interval_seconds: float = 30.0
    # Builds paused while a full backup runs; smaller ones finish, as in a health pause.
    backup_pause_classes: tuple[str, ...] = ("huge", "large")


# --- the interfaces -------------------------------------------------------------------


class Control(Protocol):
    """The control database, for one run. Raises ControlUnavailable when unreachable."""

    def claim_lease(self) -> bool: ...
    def run(self) -> RunState: ...
    def set_run_state(self, state: str) -> None: ...
    def tasks(self) -> list[model.Task]: ...
    def ready_tasks(self) -> list[model.Task]: ...
    def set_task_state(self, task_id: UUID, state: str) -> None: ...
    def set_task_step(self, task_id: UUID, step: str | None, job_ids: Sequence[int]) -> None: ...
    def fail_task(self, task_id: UUID, error: str) -> None: ...
    def append_event(self, task_id: UUID | None, kind: str, detail: dict[str, Any]) -> None: ...
    def list_events(self) -> list[model.Event]: ...
    def set_health(self, level: str) -> None: ...
    def add_health_samples(
        self, ts: datetime, rows: Sequence[tuple[int, dict[str, float], str]]
    ) -> None: ...


class Target(Protocol):
    """The cluster the work runs on."""

    def snapshot(self) -> Snapshot: ...
    def schema_changes(self) -> list[tuple[Any, ...]]: ...
    def backups(self) -> bk.Reading: ...
    def pause_job(self, job_id: int) -> None: ...
    def resume_job(self, job_id: int) -> None: ...
    def cancel_job(self, job_id: int) -> None: ...


class Health(Protocol):
    @property
    def baseline(self) -> Baseline | None: ...
    @property
    def thresholds(self) -> Thresholds: ...
    def set_thresholds(self, thresholds: Thresholds) -> None: ...
    def restore_baseline(self, baseline: Baseline) -> None: ...
    def evaluate(
        self, now: float, snap: Snapshot, *, console_active: bool, in_blackout: bool
    ) -> Verdict: ...


Submit = Callable[[Callable[[], StepResult]], "Future[StepResult]"]


@dataclass
class _Episode:
    """One pause and its re-checks."""

    paused: set[UUID]
    interval: float
    next_check: float
    rechecks: int = 0


def _merge(a: Iterable[int], b: Iterable[int]) -> tuple[int, ...]:
    return tuple(dict.fromkeys([*a, *b]))


def _health_event_key(verdict: Verdict) -> tuple[str, ...]:
    """When the health line the UI shows must be logged again: the level changed, or what
    the run is held for did (the worst finding's metric). Numbers within one reason move
    every reading and are not logged, except the baseline countdown, which moves once a
    minute and is what an operator waits on before the run starts."""
    if not verdict.findings:
        return (verdict.level,)
    worst = verdict.findings[0]
    if worst.metric == "baseline":
        return (verdict.level, worst.metric, worst.reason)
    return (verdict.level, worst.metric)


def _error_kind(e: BaseException) -> str:
    """Only the class name: a driver's message can carry a host, a user or worse."""
    return type(e).__name__


# --- the controller -------------------------------------------------------------------


class Controller:
    def __init__(
        self,
        *,
        control: Control,
        target: Target,
        executors: Mapping[str, Executor],
        health: Health,
        lanes: Lanes | None = None,
        admission_policy: admission.AdmissionPolicy | None = None,
        blackouts: Sequence[admission.Blackout] = (),
        backup_policy: bk.BackupPolicy | None = None,
        policy: LoopPolicy | None = None,
        now: Callable[[], float] = time.time,
        sleep: Callable[[float], None] = time.sleep,
        submit: Submit | None = None,
        alert: Callable[[str], None] | None = None,
    ) -> None:
        self.control = control
        self.target = target
        self.executors = dict(executors)
        self.health = health
        self.lanes = lanes or Lanes()
        self.admission_policy = admission_policy or admission.AdmissionPolicy()
        self.blackouts = list(blackouts)
        self.backup_policy = backup_policy or bk.BackupPolicy()
        self.policy = policy or LoopPolicy()
        self._now = now
        self._sleep = sleep
        if submit is None:
            pool = ThreadPoolExecutor(
                max_workers=sum(self.lanes.caps.values()) + 2, thread_name_prefix="step"
            )
            submit = pool.submit
        self._submit = submit
        self._alert = alert or (lambda message: log.warning("%s", message))

        self._inflight: dict[UUID, tuple[str, Future[StepResult]]] = {}
        self._holds: dict[UUID, float | None] = {}  # task -> when its green window began
        self._hold_seconds: dict[UUID, float] = {}  # task -> how long its window lasts
        # Tasks past their heavy work: a step that says release_slot has finished the
        # task's last build, so the task gives back its lane slot (keeping its resource
        # keys and its disk) and runs its remaining light steps without one.
        self._slot_free: set[UUID] = set()
        # The step whose job each in-flight task has had recorded: a task with several
        # builds starts a new job in each.
        self._jobs_seen: dict[UUID, str] = {}
        self._step_errors: dict[UUID, int] = {}
        self._waiting: dict[UUID, tuple[str, ...]] = {}
        self._ramp_started: dict[UUID, float] = {}  # backfill task -> when it was admitted
        self._pause_counts: dict[UUID, int] | None = None
        self._baseline_logged = False
        self._episode: _Episode | None = None
        self._level: str | None = None
        self._health_key: tuple[str, ...] | None = None
        # The reading behind the last saved health sample, and when it was saved.
        self._sample_base: Snapshot | None = None
        self._sampled_at: float | None = None
        self._control_misses = 0
        self._job_failures: set[tuple[int, str]] = set()
        # Tasks holding jobs, as last known, for pausing them when control is lost.
        self._holding: dict[UUID, model.Task] = {}
        # Backups the console did not start, read each tick; empty if they cannot be.
        self._backups = bk.Reading()
        self._backup_blackouts: list[admission.Blackout] = []
        self._blackouts_key: tuple[tuple[str, int, int], ...] | None = None
        self._backup_jobs: tuple[int, ...] = ()
        self._backups_failed = False
        # Thresholds the controller started with, and the run's overrides now applied.
        self._base_thresholds: Thresholds | None = None
        self._overrides: dict[str, Any] | None = None

    # --- running -----------------------------------------------------------------------

    def run(self, max_ticks: int | None = None) -> str:
        """Tick until the run finishes or is cancelled, or the loop must exit."""
        ticks = 0
        while True:
            status = self.tick()
            ticks += 1
            if status in ("exit", "finished", "cancelled"):
                return status
            if max_ticks is not None and ticks >= max_ticks:
                return status
            self._sleep(self.policy.interval_seconds)

    def tick(self) -> str:
        now = self._now()
        snap = self.target.snapshot()
        try:
            status = self._tick(now, snap)
        except ControlUnavailable as e:
            self._control_misses += 1
            log.warning("control database unavailable (%s)", e)
            if self._control_misses >= self.policy.control_loss_ticks:
                self._lost_control()
                return "exit"
            return "control_unavailable"
        self._control_misses = 0
        return status

    def _tick(self, now: float, snap: Snapshot) -> str:
        c = self.control
        if not c.claim_lease():
            return "no_lease"
        run = c.run()
        if run.state == "planned":
            return "waiting_for_approval"
        if run.state != "running":
            return run.state
        self._apply_thresholds(run.policy.get("thresholds") or {})
        self._apply_backup_lengths(run.policy.get("backup_seconds") or {})
        tasks = c.tasks()
        if self._pause_counts is None:
            self._seed(c.list_events(), tasks)
        self._remember(tasks)
        self._read_backups()
        backing_up = self._backups.running()
        verdict = self.health.evaluate(
            now,
            snap,
            # Steps in flight, not tasks marked running: a resumed task that waits for a
            # health window runs nothing, and counting it would keep a controller that
            # restarts mid-run from ever learning the baseline it needs to go green.
            console_active=bool(self._inflight),
            in_blackout=bool(backing_up)
            or any(b.start <= now < b.end for b in self._all_blackouts()),
        )
        self._save_sample(now, snap, verdict.level)
        if not self._baseline_logged and self.health.baseline is not None:
            # Logged so a restarted controller judges health from it at once.
            c.append_event(None, "baseline", asdict(self.health.baseline))
            self._baseline_logged = True
        if verdict.level != self._level:
            self._level = verdict.level
            c.set_health(verdict.level)
        key = _health_event_key(verdict)
        if key != self._health_key:
            self._health_key = key
            c.append_event(None, "health", {"level": verdict.level, "reason": verdict.reason})
        self._log_backups(backing_up)

        self._collect({t.id: t for t in tasks})
        tasks = c.tasks()

        if run.desired_state == "cancelled":
            self._cancel_run(tasks)
            return "cancelled"
        if verdict.level == "stop":
            self.stop(verdict.reason, tasks)
            return "stopped"

        self._reconcile_tasks(tasks)
        if run.desired_state == "paused":
            for t in c.tasks():
                if t.state == "running":
                    self._pause_task(t, by="operator", reason="the run was paused")
            return "paused"
        tasks = c.tasks()
        if self._episode is None and verdict.level in ("green", "hold"):
            for t in tasks:
                if (
                    t.state == "paused"
                    and t.desired_state != "paused"
                    and not self._held_for_backup(t)
                ):
                    self._resume_task(t, by="controller")
            tasks = c.tasks()
        if self._backups.full_running():
            for t in tasks:
                if self._in_lane(t) and self._held_for_backup(t):
                    self._pause_task(t, by="backup", reason="a full backup is running")
            tasks = c.tasks()

        if self._act_on_health(verdict, tasks, now) == "stopped":
            return "stopped"
        tasks = c.tasks()

        if all(t.state in model.FINISHED_STATES for t in tasks):
            c.set_run_state("finished")
            c.append_event(
                None,
                "run_finished",
                {s: sum(t.state == s for t in tasks) for s in model.FINISHED_STATES},
            )
            return "finished"

        may_admit = (
            verdict.level == "green"
            and self._episode is None
            and run.desired_state not in ("held", "paused")
            and not backing_up
        )
        queued = self._admit(tasks, snap, now) if may_admit else self._queued(c.ready_tasks())
        grown = self.lanes.observe(now, verdict.level if may_admit else "hold", queued)
        if grown:
            c.append_event(
                None, "lane_grown", {"lane": grown, "current": self.lanes.current[grown]}
            )
        tasks = c.tasks()
        self._remember(tasks)
        self._record_jobs(tasks)
        self._advance(tasks, verdict, now)
        return "running"

    # --- thresholds an operator changes while the run goes on --------------------------

    def _apply_thresholds(self, overrides: Mapping[str, Any]) -> None:
        """Apply the run's threshold overrides when they change: on top of what the
        controller started with, from this reading on. The service checks them before
        saving; ones that still cannot apply are reported and the last good ones kept."""
        overrides = dict(overrides)
        if overrides == self._overrides:
            return
        if self._base_thresholds is None:
            self._base_thresholds = self.health.thresholds
        if not overrides and self._overrides is None:
            self._overrides = {}
            return
        try:
            t = with_overrides(self._base_thresholds, overrides)
        except ValueError as e:  # its words are the console's own
            self._overrides = overrides
            self._event(None, "thresholds_refused", {"error": str(e), "overrides": overrides})
            return
        self.health.set_thresholds(t)
        self.admission_policy = replace(self.admission_policy, memory_hold=t.memory_hold)
        self._overrides = overrides
        self._event(None, "thresholds_applied", {"overrides": overrides})

    # --- backups the console did not start ---------------------------------------------

    def _apply_backup_lengths(self, lengths: Mapping[str, Any]) -> None:
        """Operator-set full backup lengths, in seconds by schedule label, from the run's
        policy ("backup_seconds"). Values that are not positive numbers are ignored."""
        clean = {
            str(k): float(v)
            for k, v in lengths.items()
            if isinstance(v, int | float) and not isinstance(v, bool) and v > 0
        }
        if clean != dict(self.backup_policy.overrides):
            self.backup_policy = replace(self.backup_policy, overrides=clean)

    def _read_backups(self) -> None:
        """Read backup schedules and jobs. If they cannot be read, the run goes on without
        them, as it would with no backups, and says so once until a read succeeds."""
        try:
            self._backups = self.target.backups()
        except Exception as e:  # noqa: BLE001 - reported; work is still guarded by health
            self._backups = bk.Reading()
            if not self._backups_failed:
                self._backups_failed = True
                self._event(None, "backups_unknown", {"error": _error_kind(e)})
        else:
            self._backups_failed = False
        self._backup_blackouts = bk.blackouts(self._backups, self.backup_policy, self._now())
        self._log_blackouts()

    def _log_blackouts(self) -> None:
        """One event when the blackout windows change, for the UI's timeline. A due
        backup's window slides every tick until its job appears, so ends count only to
        five minutes."""
        windows = sorted(self._all_blackouts(), key=lambda b: b.start)
        key = tuple((b.label, round(b.start / 60), round(b.end / 300)) for b in windows)
        if key == self._blackouts_key:
            return
        self._blackouts_key = key
        self._event(
            None,
            "blackouts",
            {"windows": [{"start": b.start, "end": b.end, "label": b.label} for b in windows]},
        )

    def _all_blackouts(self) -> list[admission.Blackout]:
        return self.blackouts + self._backup_blackouts

    def _held_for_backup(self, task: model.Task) -> bool:
        """Whether a task must stay paused: a full backup runs and it is a big build."""
        return task.size_class in self.policy.backup_pause_classes and bool(
            self._backups.full_running()
        )

    def _log_backups(self, running: Sequence[bk.Job]) -> None:
        """One run-level event when backups start or end, not one per waiting task."""
        ids = tuple(j.job_id for j in running)
        if ids == self._backup_jobs:
            return
        if ids:
            full = any(self._backups.is_full(j) for j in running)
            self._event(None, "backup_running", {"job_ids": list(ids), "full": full})
        else:
            self._event(None, "backup_ended", {"job_ids": list(self._backup_jobs)})
        self._backup_jobs = ids

    # --- bookkeeping -------------------------------------------------------------------

    def _save_sample(self, now: float, snap: Snapshot, level: str) -> None:
        """Save this reading for the UI charts, one row per fresh node, at most once per
        sample interval. QPS is each node's rate since the last saved reading."""
        if self._sampled_at is not None and now - self._sampled_at < (
            self.policy.sample_interval_seconds
        ):
            return
        rows = metrics.chart_metrics(self._sample_base, snap)
        if not rows:
            return
        ts = datetime.fromtimestamp(now, UTC)
        self.control.add_health_samples(ts, [(n, m, level) for n, m in sorted(rows.items())])
        self._sample_base = snap
        self._sampled_at = now

    def _seed(self, events: Sequence[model.Event], tasks: Iterable[model.Task]) -> None:
        """Rebuild what a restart lost from the event log: the health baseline, health
        pause counts since a person last resumed a stopped run, and which running tasks
        gave back their lane slot or are still waiting out a window. A window that was
        under way starts again: never skipped, at worst repeated."""
        self._pause_counts = {}
        last: dict[UUID, str] = {}
        windowed: set[UUID] = set()
        held_final: dict[UUID, bool] = {}
        for e in events:
            if e.task_id is None:
                if e.kind == "run_resumed":
                    self._pause_counts = {}
                elif e.kind == "baseline":
                    self.health.restore_baseline(Baseline(**e.detail))
                    self._baseline_logged = True
                continue
            last[e.task_id] = e.kind
            if e.kind == "held_for_health_window":
                if e.detail.get("release_slot"):
                    windowed.add(e.task_id)
                held_final[e.task_id] = bool(e.detail.get("release_slot"))
            if e.kind == "task_paused" and e.detail.get("by") == "health":
                self._pause_counts[e.task_id] = self._pause_counts.get(e.task_id, 0) + 1
        for t in tasks:
            if t.state not in model.HOLDING_STATES:
                continue
            if t.id in windowed:
                self._slot_free.add(t.id)
            if last.get(t.id) == "held_for_health_window":
                self._holds[t.id] = None
                self._hold_seconds[t.id] = self._window_seconds(final=held_final.get(t.id, False))
        # What this controller runs with, for the UI's estimates and lane limits: they
        # can differ from the product defaults (a test's short health window, other caps).
        self._event(
            None,
            "controller_started",
            {
                "health_window_seconds": self.policy.health_window_seconds,
                "final_health_window_seconds": self.policy.final_health_window_seconds,
                "lanes": {"caps": dict(self.lanes.caps), "current": dict(self.lanes.current)},
            },
        )

    def _in_lane(self, task: model.Task) -> bool:
        """Whether a task takes a slot in its lane: running, and not past its build."""
        return task.state == "running" and task.id not in self._slot_free

    def _remember(self, tasks: Iterable[model.Task]) -> None:
        self._holding = {t.id: t for t in tasks if t.state in model.HOLDING_STATES}

    def _executor(self, task: model.Task) -> Executor | None:
        return self.executors.get(task.kind)

    def _event(self, task: model.Task | None, kind: str, detail: dict[str, Any]) -> None:
        self.control.append_event(task.id if task else None, kind, detail)

    def _jobs(self, task: model.Task) -> tuple[int, ...]:
        """Unfinished jobs of a task, recorded before they are returned. Falls back to
        the recorded IDs if the target cannot be asked."""
        ex = self._executor(task)
        if ex is None:
            return task.crdb_job_ids
        try:
            live = tuple(ex.running_jobs(task.spec))
        except Exception as e:  # noqa: BLE001 - the target may be down; use what is recorded
            self._event(task, "jobs_unknown", {"error": _error_kind(e)})
            return task.crdb_job_ids
        merged = _merge(task.crdb_job_ids, live)
        if merged != task.crdb_job_ids:
            self.control.set_task_step(task.id, task.current_step, merged)
        return live

    def _control_jobs(self, task: model.Task, jobs: Iterable[int], verb: str) -> bool:
        """Pause, resume or cancel jobs; True if every call succeeded. A failure is
        reported once per job and verb until a later call on that job succeeds."""
        act = {
            "pause": self.target.pause_job,
            "resume": self.target.resume_job,
            "cancel": self.target.cancel_job,
        }[verb]
        ok = True
        for job_id in jobs:
            try:
                act(job_id)
            except Exception as e:  # noqa: BLE001 - reported, and the loop carries on
                ok = False
                if (job_id, verb) not in self._job_failures:
                    self._job_failures.add((job_id, verb))
                    self._event(
                        task, f"job_{verb}_failed", {"job_id": job_id, "error": _error_kind(e)}
                    )
            else:
                self._job_failures.discard((job_id, verb))
        return ok

    # --- collecting finished steps -----------------------------------------------------

    def _collect(self, by_id: Mapping[UUID, model.Task]) -> None:
        for task_id, (step, future) in list(self._inflight.items()):
            if not future.done():
                continue
            del self._inflight[task_id]
            task = by_id.get(task_id)
            if task is None or task.state in model.FINISHED_STATES:
                continue
            error = future.exception()
            if isinstance(error, StepError):
                self._fail(task, str(error), step)
            elif error is not None:
                count = self._step_errors.get(task_id, 0) + 1
                self._step_errors[task_id] = count
                if count >= self.policy.max_step_errors:
                    self._fail(task, f"{step}: {_error_kind(error)} ({count} times)", step)
                else:
                    self._event(
                        task,
                        "step_error",
                        {"step": step, "error": _error_kind(error), "count": count},
                    )
            else:
                self._step_errors.pop(task_id, None)
                self._apply(task, step, future.result())

    def _apply(self, task: model.Task, step: str, result: StepResult) -> None:
        c = self.control
        jobs = _merge(task.crdb_job_ids, result.job_ids)
        self._event(
            task,
            "step",
            {"step": step, "done": result.done, "note": result.note, "job_ids": list(jobs)},
        )
        if result.manual_action:
            self._event(task, "manual_action", {"action": result.manual_action})
            self._alert(f"Manual action needed for {task.name}: {result.manual_action}")
        if not result.done:
            if jobs != task.crdb_job_ids:
                c.set_task_step(task.id, step, jobs)
            return
        ex = self._executor(task)
        steps = ex.steps(task.spec) if ex else ()
        following = steps[steps.index(step) + 1 :] if step in steps else ()
        if not following:
            c.set_task_step(task.id, step, jobs)
            c.set_task_state(task.id, "succeeded")
            self._event(task, "succeeded", {})
            self._holds.pop(task.id, None)
            self._hold_seconds.pop(task.id, None)
            self._slot_free.discard(task.id)
            return
        c.set_task_step(task.id, following[0], jobs)
        if result.release_slot:
            self._slot_free.add(task.id)
        if result.hold_for_health_window:
            seconds = self._window_seconds(final=result.release_slot)
            self._holds[task.id] = None
            self._hold_seconds[task.id] = seconds
            self._event(
                task,
                "held_for_health_window",
                {
                    "next_step": following[0],
                    "seconds": seconds,
                    "release_slot": task.id in self._slot_free,
                },
            )

    def _window_seconds(self, *, final: bool) -> float:
        """A health window's length: the long one after a table's last index (the window
        in which it gives back its lane slot), the short one between its indexes."""
        if final:
            return self.policy.final_health_window_seconds
        return self.policy.health_window_seconds

    def _fail(self, task: model.Task, error: str, step: str | None) -> None:
        """Fail a task, and if it had started, put back at once what it changed (a
        hidden index, a table's statistics setting): nothing else will run on its
        table until a person looks, so nothing should be left changed meanwhile."""
        self.control.fail_task(task.id, error)
        self._event(task, "failed", {"step": step, "error": error})
        self._alert(f"Task {task.name} failed: {error}")
        self._holds.pop(task.id, None)
        self._hold_seconds.pop(task.id, None)
        self._slot_free.discard(task.id)
        if task.state in model.HOLDING_STATES:
            self._restore([task])

    # --- operator requests -------------------------------------------------------------

    def _reconcile_tasks(self, tasks: Iterable[model.Task]) -> None:
        for t in tasks:
            if t.desired_state == "cancelled" and t.state not in model.FINISHED_STATES:
                self._cancel_task(t)
            elif t.desired_state == "paused" and t.state == "running":
                self._pause_task(t, by="operator", reason="an operator paused the task")

    def _cancel_task(self, task: model.Task) -> None:
        jobs = self._jobs(task) if task.state in model.HOLDING_STATES else ()
        self._control_jobs(task, jobs, "cancel")
        restored = self._restore([task]) if task.state in model.HOLDING_STATES else []
        self.control.set_task_state(task.id, "cancelled")
        self._event(task, "task_cancelled", {"job_ids": list(jobs), "restored": restored})
        self._inflight.pop(task.id, None)
        self._holds.pop(task.id, None)
        self._hold_seconds.pop(task.id, None)
        self._slot_free.discard(task.id)

    def _cancel_run(self, tasks: Sequence[model.Task]) -> None:
        for t in tasks:
            if t.state in model.HOLDING_STATES:
                self._control_jobs(t, self._jobs(t), "cancel")
        restored = self._restore(self._to_restore(tasks))
        for t in tasks:
            if t.state not in model.FINISHED_STATES:
                self.control.set_task_state(t.id, "cancelled")
        self.control.set_run_state("cancelled")
        self._event(None, "run_cancelled", {"restored": restored})
        self._inflight.clear()
        self._episode = None

    # --- pause, resume, stop -----------------------------------------------------------

    def _pause_task(self, task: model.Task, *, by: str, reason: str) -> None:
        jobs = self._jobs(task)
        self._control_jobs(task, jobs, "pause")
        self.control.set_task_state(task.id, "paused")
        self._event(task, "task_paused", {"by": by, "reason": reason, "job_ids": list(jobs)})

    def _resume_task(self, task: model.Task, *, by: str) -> bool:
        """Resume a task's jobs, then the task. If a job refuses (one still pausing
        refuses RESUME JOB), the task stays paused and the next tick tries again: a
        task called running over a paused job would wait on it forever."""
        jobs = self._jobs(task)
        if not self._control_jobs(task, jobs, "resume"):
            return False
        self.control.set_task_state(task.id, "running")
        self._event(task, "task_resumed", {"by": by, "job_ids": list(jobs)})
        return True

    def _act_on_health(self, verdict: Verdict, tasks: Sequence[model.Task], now: float) -> str:
        episode = self._episode
        if episode is None:
            if verdict.level == "pause":
                return self._start_pause(verdict, tasks, now)
            return ""
        if now < episode.next_check:
            return ""
        if verdict.level in ("green", "hold"):
            resumed = []
            for t in tasks:
                if (
                    t.id in episode.paused
                    and t.state == "paused"
                    and t.desired_state != "paused"
                    and not self._held_for_backup(t)
                    and self._resume_task(t, by="health")
                ):
                    resumed.append(t)
            for cls in LANE_ORDER:
                running = sum(
                    1
                    for t in tasks
                    if t.size_class == cls
                    and (self._in_lane(t) or (t in resumed and t.id not in self._slot_free))
                )
                self.lanes.make_room(cls, running)
            self._event(None, "resumed", {"rechecks": episode.rechecks + 1, "level": verdict.level})
            self._episode = None
            return ""
        episode.rechecks += 1
        if episode.rechecks >= self.policy.max_rechecks:
            self.stop(f"Still unhealthy after {episode.rechecks} re-checks: {verdict.reason}")
            return "stopped"
        episode.next_check = now + episode.interval
        self._event(None, "recheck", {"count": episode.rechecks, "reason": verdict.reason})
        return ""

    def _start_pause(self, verdict: Verdict, tasks: Sequence[model.Task], now: float) -> str:
        self.lanes.halve()
        running: dict[str, list[model.Task]] = {cls: [] for cls in LANE_ORDER}
        for t in tasks:
            if self._in_lane(t):
                running[t.size_class].append(t)
        chosen = self.lanes.to_pause(running)
        io = any(f.metric == "io" for f in verdict.findings)
        interval = self.policy.recheck_io_seconds if io else self.policy.recheck_seconds
        self._episode = _Episode({t.id for t in chosen}, interval, now + interval)
        self._event(
            None,
            "pause",
            {
                "reason": verdict.reason,
                "paused": [t.name for t in chosen],
                "lanes": dict(self.lanes.current),
            },
        )
        counts = self._pause_counts if self._pause_counts is not None else {}
        for t in chosen:
            self._pause_task(t, by="health", reason=verdict.reason)
            counts[t.id] = counts.get(t.id, 0) + 1
            if counts[t.id] >= self.policy.max_pauses_per_task:
                self.stop(f"{t.name} paused {counts[t.id]} times by health; last: {verdict.reason}")
                return "stopped"
        return ""

    def stop(self, reason: str, tasks: Sequence[model.Task] | None = None) -> None:
        """Pause every job the console started, restore what changed behaviour, alert,
        and leave the run stopped for a person to look at."""
        tasks = self.control.tasks() if tasks is None else tasks
        for t in tasks:
            if t.state == "running":
                self._pause_task(t, by="stop", reason=reason)
        restored = self._restore(self._to_restore(tasks))
        self.control.set_run_state("stopped")
        self._event(None, "stopped", {"reason": reason, "restored": restored})
        self._alert(f"Run stopped: {reason}")
        self._episode = None
        self._pause_counts = None  # read again from the log if a person resumes the run

    @staticmethod
    def _to_restore(tasks: Sequence[model.Task]) -> list[model.Task]:
        """Tasks whose changes may still alter behaviour: those in flight, and failed
        ones (restored when they failed; tried again in case that did not finish). A
        succeeded table task put its own statistics setting back as its last step."""
        return [t for t in tasks if t.state in ("running", "paused", "failed")]

    def _restore(self, tasks: Iterable[model.Task]) -> list[str]:
        done: list[str] = []
        for t in tasks:
            ex = self._executor(t)
            if ex is None:
                continue
            try:
                notes = ex.restore(t.spec)
            except RestoreIncomplete as e:
                # Its words are the console's own, so they may be shown.
                self._event(t, "restore_failed", {"error": _error_kind(e), "left": list(e.left)})
                self._alert(f"Could not put back {', '.join(e.left)} on {t.name}; check it by hand")
                done.extend(e.restored)
                continue
            except Exception as e:  # noqa: BLE001 - one failure must not stop the others
                self._event(t, "restore_failed", {"error": _error_kind(e)})
                self._alert(f"Could not restore {t.name} ({_error_kind(e)}); check it by hand")
                continue
            self._event(t, "restored", {"notes": list(notes)})
            done.extend(notes)
        return done

    def _lost_control(self) -> None:
        """The control database is gone: pause what the console started, then exit."""
        for t in self._holding.values():
            if t.state != "running":
                continue
            ex = self._executor(t)
            jobs: Iterable[int] = t.crdb_job_ids
            if ex is not None:
                try:
                    jobs = _merge(t.crdb_job_ids, ex.running_jobs(t.spec))
                except Exception:  # noqa: BLE001, S110 - pause what is known
                    pass
            for job_id in jobs:
                try:
                    self.target.pause_job(job_id)
                except Exception as e:  # noqa: BLE001
                    log.warning("could not pause job %s (%s)", job_id, _error_kind(e))
        self._alert(
            "Lost the control database for "
            f"{self.policy.control_loss_ticks} intervals: paused own jobs and exited"
        )

    # --- admission and steps -----------------------------------------------------------

    @staticmethod
    def _queued(ready: Iterable[model.Task]) -> dict[str, float]:
        queued: dict[str, float] = {}
        for t in ready:
            try:
                seconds = Sizing.from_spec(t.spec).est_seconds
            except (KeyError, ValueError, TypeError):
                continue
            queued[t.size_class] = queued.get(t.size_class, 0) + seconds
        return queued

    def _admit(self, tasks: Sequence[model.Task], snap: Snapshot, now: float) -> dict[str, float]:
        c = self.control
        policy = self.admission_policy
        holding = [t for t in tasks if t.state in model.HOLDING_STATES]
        held = {k: t.name for t in holding for k in t.resource_keys}
        running = {
            cls: sum(t.size_class == cls and self._in_lane(t) for t in tasks) for cls in LANE_ORDER
        }
        pending_disk = 0.0
        for t in holding:
            try:
                s = Sizing.from_spec(t.spec)
            except (KeyError, ValueError, TypeError):
                continue
            pending_disk += s.disk_bytes * policy.replication_factor
        running_ids = {t.id for t in tasks if t.state == "running"}
        self._ramp_started = {
            tid: at
            for tid, at in self._ramp_started.items()
            if tid in running_ids and now - at < self.policy.memory_ramp_seconds
        }
        ramping = len(self._ramp_started)
        try:
            foreign = admission.foreign_locks(self.target.schema_changes(), own_keys=held)
        except Exception as e:  # noqa: BLE001 - without it no table is known to be free
            self._event(None, "admission_skipped", {"error": _error_kind(e)})
            return self._queued(c.ready_tasks())

        queued: dict[str, float] = {}
        for t in c.ready_tasks():
            try:
                sizing = Sizing.from_spec(t.spec)
            except (KeyError, ValueError, TypeError):
                self._fail(t, "the task has no valid sizing block", None)
                continue
            ex = self._executor(t)
            if ex is None:
                self._fail(t, f"no executor for task kind {t.kind!r}", None)
                continue
            if self.lanes.free_slots(t.size_class, running=running[t.size_class]) == 0:
                queued[t.size_class] = queued.get(t.size_class, 0) + sizing.est_seconds
                continue
            decision = admission.check(
                sizing,
                t.resource_keys,
                now=now,
                stores=snap.stores,
                nodes=snap.nodes,
                stale_nodes=snap.stale_nodes,
                load=admission.Load(
                    pending_disk_bytes=pending_disk,
                    ramping_backfills=ramping,
                    held_keys=held,
                    foreign_keys=foreign,
                ),
                policy=policy,
                blackouts=self._all_blackouts(),
            )
            if not decision.admitted:
                queued[t.size_class] = queued.get(t.size_class, 0) + sizing.est_seconds
                # Log a refusal when its kind changes, not its numbers: memory and
                # disk readings move every tick, and each would otherwise be news.
                kinds = tuple(r.split(":", 1)[0] for r in decision.reasons)
                if self._waiting.get(t.id) != kinds:
                    self._waiting[t.id] = kinds
                    self._event(t, "waiting", {"reasons": list(decision.reasons)})
                continue
            self._waiting.pop(t.id, None)
            first = ex.steps(t.spec)[0]
            c.set_task_step(t.id, first, t.crdb_job_ids)
            c.set_task_state(t.id, "running")
            self._event(t, "admitted", {"size_class": t.size_class, "first_step": first})
            running[t.size_class] += 1
            held.update(dict.fromkeys(t.resource_keys, t.name))
            pending_disk += sizing.disk_bytes * policy.replication_factor
            if sizing.backfill:
                self._ramp_started[t.id] = now
                ramping += 1
        return queued

    def _record_jobs(self, tasks: Iterable[model.Task]) -> None:
        """Learn the job a blocking step started, while it still blocks. Asked once per
        tick until the step's job shows up, then not again for that step."""
        for t in tasks:
            inflight = self._inflight.get(t.id)
            if inflight is None or t.state != "running":
                self._jobs_seen.pop(t.id, None)
                continue
            step = inflight[0]
            if self._jobs_seen.get(t.id) == step:
                continue
            if self._jobs(t):
                self._jobs_seen[t.id] = step

    def _advance(self, tasks: Iterable[model.Task], verdict: Verdict, now: float) -> None:
        for t in tasks:
            if t.state != "running" or t.id in self._inflight:
                continue
            if t.id in self._holds:
                started = self._holds[t.id]
                if verdict.level != "green":
                    self._holds[t.id] = None
                    continue
                if started is None:
                    self._holds[t.id] = started = now
                seconds = self._hold_seconds.get(t.id, self.policy.health_window_seconds)
                if now - started < seconds:
                    continue
                del self._holds[t.id]
                self._hold_seconds.pop(t.id, None)
            ex = self._executor(t)
            if ex is None:
                self._fail(t, f"no executor for task kind {t.kind!r}", t.current_step)
                continue
            step = t.current_step or ex.steps(t.spec)[0]
            if t.current_step is None:
                self.control.set_task_step(t.id, step, t.crdb_job_ids)
            spec = t.spec
            self._inflight[t.id] = (
                step,
                self._submit(lambda ex=ex, spec=spec, step=step: ex.run_step(spec, step)),
            )


# --- real adapters --------------------------------------------------------------------


class StoreControl:
    """Control over the control database, for one run. Opens a connection when it
    has none and drops it after any error, so the next tick reconnects."""

    def __init__(
        self,
        connect: Callable[[], psycopg.Connection],
        *,
        run_id: UUID,
        cluster_id: UUID,
        holder: str,
        lease_seconds: int = LoopPolicy.lease_seconds,
    ) -> None:
        self._connect = connect
        self._conn: psycopg.Connection | None = None
        self.run_id = run_id
        self.cluster_id = cluster_id
        self.holder = holder
        self.lease_seconds = lease_seconds

    def _do(self, fn: Callable[[psycopg.Connection], Any]) -> Any:
        try:
            if self._conn is None or self._conn.closed:
                self._conn = self._connect()
            return fn(self._conn)
        except psycopg.Error as e:
            if self._conn is not None:
                self._conn.close()
            self._conn = None
            raise ControlUnavailable(_error_kind(e)) from None

    def claim_lease(self) -> bool:
        return self._do(
            lambda conn: store.claim_lease(
                conn, self.cluster_id, holder=self.holder, seconds=self.lease_seconds
            )
        )

    def run(self) -> RunState:
        state, desired, policy = self._do(lambda conn: store.get_run(conn, self.run_id))
        return RunState(state, desired, policy or {})

    def set_run_state(self, state: str) -> None:
        self._do(lambda conn: store.set_run_state(conn, self.run_id, state))

    def tasks(self) -> list[model.Task]:
        return self._do(lambda conn: store.list_run_tasks(conn, self.run_id))

    def ready_tasks(self) -> list[model.Task]:
        return self._do(lambda conn: store.list_ready_tasks(conn, self.run_id))

    def set_task_state(self, task_id: UUID, state: str) -> None:
        self._do(lambda conn: store.set_task_state(conn, task_id, state))

    def set_task_step(self, task_id: UUID, step: str | None, job_ids: Sequence[int]) -> None:
        self._do(lambda conn: store.set_task_step(conn, task_id, step, job_ids))

    def fail_task(self, task_id: UUID, error: str) -> None:
        self._do(lambda conn: store.fail_task(conn, task_id, error))

    def append_event(self, task_id: UUID | None, kind: str, detail: dict[str, Any]) -> None:
        self._do(
            lambda conn: store.append_event(
                conn, self.run_id, task_id, actor=ACTOR, kind=kind, detail=detail
            )
        )

    def list_events(self) -> list[model.Event]:
        return self._do(lambda conn: store.list_events(conn, self.run_id))

    def set_health(self, level: str) -> None:
        self._do(lambda conn: store.set_cluster_health(conn, self.cluster_id, level))

    def add_health_samples(
        self, ts: datetime, rows: Sequence[tuple[int, dict[str, float], str]]
    ) -> None:
        samples = [(ts, node_id, m, level) for node_id, m, level in rows]
        self._do(lambda conn: store.add_health_samples(conn, self.cluster_id, samples))


class SqlTarget:
    """The target cluster over SQL, with its own connection for watching and job control."""

    def __init__(
        self, connect: Callable[[], psycopg.Connection], *, timeout_seconds: float = 5.0
    ) -> None:
        self._connect = connect
        self._conn: psycopg.Connection | None = None
        self.timeout_seconds = timeout_seconds

    def _conn_ok(self) -> psycopg.Connection:
        if self._conn is None or self._conn.closed:
            self._conn = self._connect()
        return self._conn

    def _drop(self) -> None:
        if self._conn is not None:
            self._conn.close()
        self._conn = None

    def snapshot(self) -> Snapshot:
        try:
            conn = self._conn_ok()
        except psycopg.Error as e:
            return Snapshot.unavailable(f"{_error_kind(e)}: connection failed")
        snap = metrics.read_snapshot(conn, timeout_seconds=self.timeout_seconds)
        if snap.status == "unavailable":
            self._drop()
        return snap

    def _run(self, statement: str, params: tuple[Any, ...] = ()) -> list[tuple[Any, ...]]:
        try:
            cur = self._conn_ok().execute(statement, params)
            return cur.fetchall() if cur.description else []
        except psycopg.Error:
            self._drop()
            raise

    def schema_changes(self) -> list[tuple[Any, ...]]:
        return self._run(sql.SQL_TARGET_SCHEMA_CHANGES)

    def backups(self) -> bk.Reading:
        return bk.from_rows(
            self._run(sql.SQL_TARGET_BACKUP_SCHEDULES), self._run(sql.SQL_TARGET_BACKUP_JOBS)
        )

    def pause_job(self, job_id: int) -> None:
        self._run(sql.SQL_PAUSE_OWN_JOB, (job_id,))

    def resume_job(self, job_id: int) -> None:
        self._run(sql.SQL_RESUME_OWN_JOB, (job_id,))

    def cancel_job(self, job_id: int) -> None:
        self._run(sql.SQL_CANCEL_OWN_JOB, (job_id,))


@dataclass
class RulesHealth:
    """Health from the rules: rates between consecutive snapshots, the baseline learned
    from quiet readings, and the two-reading rule for pause."""

    rules: HealthRules
    _previous: Snapshot | None = field(default=None, init=False)

    def evaluate(
        self, now: float, snap: Snapshot, *, console_active: bool, in_blackout: bool
    ) -> Verdict:
        rates = metrics.cluster_rates(self._previous, snap) if self._previous else {}
        if snap.status != "unavailable":
            self._previous = snap
        self.rules.observe_quiet(
            now, snap, rates, in_blackout=in_blackout, console_active=console_active
        )
        return self.rules.evaluate(snap, rates)

    @property
    def baseline(self) -> Baseline | None:
        return self.rules.baseline

    def restore_baseline(self, baseline: Baseline) -> None:
        self.rules.restore_baseline(baseline)

    @property
    def thresholds(self) -> Thresholds:
        return self.rules.policy

    def set_thresholds(self, thresholds: Thresholds) -> None:
        self.rules.set_policy(thresholds)
