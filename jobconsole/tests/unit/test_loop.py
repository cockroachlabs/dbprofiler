"""The controller loop, driven with a fake clock, fake health, a fake target, a fake
control store and a fake executor. Nothing here needs a database."""

from __future__ import annotations

import dataclasses
import uuid
from concurrent.futures import Future
from datetime import UTC, datetime

import pytest

from jobconsole import model
from jobconsole.controller import backups as bk
from jobconsole.controller import loop as lp
from jobconsole.controller.admission import AdmissionPolicy, Blackout
from jobconsole.controller.lanes import Lanes
from jobconsole.health.metrics import NodeSample, Snapshot, StoreSample
from jobconsole.health.rules import Baseline, Finding, Thresholds, Verdict
from jobconsole.processors.base import StepError, StepResult
from jobconsole.processors.index_rebuild.executor import RestoreIncomplete
from jobconsole.sizing import GB, Sizing

PLANTED = "postgresql://example-user:example-password@db.invalid:26257/example-db"
MIN = 60.0


# --- fakes ----------------------------------------------------------------------------


class Clock:
    def __init__(self, t: float = 1_000_000.0) -> None:
        self.t = t
        self.slept: list[float] = []

    def __call__(self) -> float:
        return self.t

    def sleep(self, seconds: float) -> None:
        self.slept.append(seconds)
        self.t += seconds

    def advance(self, seconds: float) -> None:
        self.t += seconds


class FakeControl:
    """The control database in memory, with the same ready-task rule as the store."""

    def __init__(self, run_state: str = "running") -> None:
        self.run_id = uuid.uuid4()
        self.run_state = run_state
        self.run_desired: str | None = None
        self.run_policy: dict = {}
        self.tasks_by_id: dict[uuid.UUID, model.Task] = {}
        self.order: list[uuid.UUID] = []
        self.started: dict[uuid.UUID, int] = {}
        self.edges: list[tuple[uuid.UUID, uuid.UUID]] = []
        self.errors: dict[uuid.UUID, str] = {}
        self.events: list[model.Event] = []
        self.health: list[str] = []
        self.samples: list[tuple] = []
        self.lease = True
        self.down = False

    def _up(self) -> None:
        if self.down:
            raise lp.ControlUnavailable("ConnectionTimeout")

    def add(self, task: model.NewTask, depends_on=()) -> uuid.UUID:
        tid = uuid.uuid4()
        self.tasks_by_id[tid] = model.Task(
            id=tid,
            run_id=self.run_id,
            kind=task.kind,
            name=task.name,
            size_class=task.size_class,
            resource_keys=tuple(task.resource_keys),
            spec=dict(task.spec),
            priority=task.priority,
            state="pending",
            desired_state=None,
            current_step=None,
            attempts=0,
        )
        self.order.append(tid)
        self.edges += [(tid, d) for d in depends_on]
        return tid

    def task(self, tid) -> model.Task:
        return self.tasks_by_id[tid]

    def kinds(self, task_id=None) -> list[str]:
        return [e.kind for e in self.events if task_id is None or e.task_id == task_id]

    # the Control protocol

    def claim_lease(self) -> bool:
        self._up()
        return self.lease

    def run(self) -> lp.RunState:
        self._up()
        return lp.RunState(
            state=self.run_state, desired_state=self.run_desired, policy=dict(self.run_policy)
        )

    def set_run_state(self, state: str) -> None:
        self._up()
        self.run_state = state

    def tasks(self) -> list[model.Task]:
        self._up()
        return sorted(
            (self.tasks_by_id[t] for t in self.order),
            key=lambda t: (t.id not in self.started, self.started.get(t.id, 0)),
        )

    def ready_tasks(self) -> list[model.Task]:
        self._up()
        holding = [t for t in self.tasks_by_id.values() if t.state in model.HOLDING_STATES]
        ready = []
        for tid in self.order:
            t = self.tasks_by_id[tid]
            if t.state != "pending":
                continue
            deps = [d for task_id, d in self.edges if task_id == tid]
            if any(self.tasks_by_id[d].state != "succeeded" for d in deps):
                continue
            if any(set(h.resource_keys) & set(t.resource_keys) for h in holding):
                continue
            ready.append(t)
        return sorted(ready, key=lambda t: -t.priority)

    def set_task_state(self, task_id, state: str) -> None:
        self._up()
        model.check_task_state(state)
        if state == "running" and task_id not in self.started:
            self.started[task_id] = len(self.started)
        self.tasks_by_id[task_id] = dataclasses.replace(self.tasks_by_id[task_id], state=state)

    def set_task_step(self, task_id, step, job_ids) -> None:
        self._up()
        self.tasks_by_id[task_id] = dataclasses.replace(
            self.tasks_by_id[task_id], current_step=step, crdb_job_ids=tuple(job_ids)
        )

    def fail_task(self, task_id, error: str) -> None:
        self._up()
        self.errors[task_id] = error
        self.tasks_by_id[task_id] = dataclasses.replace(self.tasks_by_id[task_id], state="failed")

    def append_event(self, task_id, kind: str, detail: dict) -> None:
        self._up()
        self.events.append(
            model.Event(
                run_id=self.run_id,
                task_id=task_id,
                ts=None,
                actor="controller",
                kind=kind,
                detail=detail,
            )
        )

    def list_events(self) -> list[model.Event]:
        self._up()
        return list(self.events)

    def set_health(self, level: str) -> None:
        self._up()
        self.health.append(level)

    def add_health_samples(self, ts, rows) -> None:
        self._up()
        self.samples += [(ts, node_id, m, level) for node_id, m, level in rows]


def _store(available=80 * GB, capacity=100 * GB):
    return StoreSample(
        node_id=1,
        store_id=1,
        age_seconds=1.0,
        io_overload=0.0,
        l0_sublevels=0.0,
        capacity_bytes=capacity,
        available_bytes=available,
    )


def _node(rss=2 * GB, total=64 * GB):
    return NodeSample(
        node_id=1,
        updated_epoch=1.0,
        age_seconds=1.0,
        cpu_fraction=0.1,
        rss_bytes=rss,
        total_mem_bytes=total,
        query_count=0.0,
        contended_count=0.0,
        p99_seconds=0.01,
        rtt_seconds=0.001,
        live_nodes=1.0,
    )


class FakeTarget:
    def __init__(self) -> None:
        self.snap = Snapshot(status="ok", nodes=(_node(),), stores=(_store(),))
        self.changes: list[tuple] = []
        self.paused: list[int] = []
        self.resumed: list[int] = []
        self.cancelled: list[int] = []
        self.fail_pause = False
        self.fail_resume = 0
        self.backup_reading = bk.Reading()
        self.backup_error: Exception | None = None
        self.backup_reads = 0

    def snapshot(self) -> Snapshot:
        return self.snap

    def schema_changes(self) -> list[tuple]:
        return list(self.changes)

    def backups(self) -> bk.Reading:
        self.backup_reads += 1
        if self.backup_error is not None:
            raise self.backup_error
        return self.backup_reading

    def pause_job(self, job_id: int) -> None:
        if self.fail_pause:
            raise RuntimeError(f"cannot reach {PLANTED}")
        self.paused.append(job_id)

    def resume_job(self, job_id: int) -> None:
        if self.fail_resume:
            self.fail_resume -= 1
            raise RuntimeError("job with state pause-requested cannot be resumed")
        self.resumed.append(job_id)

    def cancel_job(self, job_id: int) -> None:
        self.cancelled.append(job_id)


class FakeHealth:
    def __init__(self) -> None:
        self.verdict = Verdict("green", "Healthy")
        self.calls: list[dict] = []
        self.baseline: Baseline | None = None
        self.thresholds = Thresholds(p99_limit_seconds=0.037)
        self.set_calls: list[Thresholds] = []

    def set_thresholds(self, thresholds: Thresholds) -> None:
        self.thresholds = thresholds
        self.set_calls.append(thresholds)

    def restore_baseline(self, baseline: Baseline) -> None:
        self.baseline = self.baseline or baseline

    def set(self, level: str, reason: str = "", metric: str = "cpu") -> None:
        reason = reason or f"{level} reading"
        self.verdict = Verdict(level, reason, (Finding(level, metric, reason),))

    def evaluate(self, now, snap, *, console_active, in_blackout) -> Verdict:
        self.calls.append({"console_active": console_active, "in_blackout": in_blackout})
        return self.verdict


class FakeExecutor:
    kind = "fake"

    def __init__(self) -> None:
        self.script: dict[tuple[str, str], list] = {}
        self.calls: list[tuple[str, str]] = []
        self.jobs: dict[str, tuple[int, ...]] = {}
        self.restored: list[str] = []
        self.restore_left: dict[str, tuple[str, ...]] = {}

    def steps(self, spec):
        return tuple(spec.get("steps", ("check", "work")))

    def run_step(self, spec, step):
        self.calls.append((spec["name"], step))
        queue = self.script.get((spec["name"], step))
        if queue:
            result = queue.pop(0)
            if isinstance(result, BaseException):
                raise result
            return result
        return StepResult(done=True, note=f"{step} ok")

    def running_jobs(self, spec):
        return self.jobs.get(spec["name"], ())

    def restore(self, spec):
        self.restored.append(spec["name"])
        left = self.restore_left.get(spec["name"])
        if left:
            raise RestoreIncomplete(left, ())
        return [f"restored {spec['name']}"]


def inline(fn):
    """Runs a step at once, as if it returned before the next tick."""
    future: Future = Future()
    try:
        future.set_result(fn())
    except Exception as e:  # noqa: BLE001 - handed to the controller as-is
        future.set_exception(e)
    return future


class HeldRunner:
    """Runs nothing until the test releases it, like a step that blocks on its job."""

    def __init__(self) -> None:
        self.pending: list[tuple[Future, object]] = []

    def __call__(self, fn):
        future: Future = Future()
        self.pending.append((future, fn))
        return future

    def release_all(self) -> None:
        for future, fn in self.pending:
            try:
                future.set_result(fn())
            except Exception as e:  # noqa: BLE001 - handed to the controller as-is
                future.set_exception(e)
        self.pending.clear()


def _new(name, size_class="small", keys=None, disk=0, backfill=False, est=60, steps=None, prio=0):
    sizing = Sizing(
        size_class=size_class,
        work_bytes=1,
        est_seconds=est,
        reason="r",
        disk_bytes=disk,
        backfill=backfill,
    )
    spec = {"name": name, "sizing": sizing.to_json()}
    if steps is not None:
        spec["steps"] = list(steps)
    return model.NewTask(
        kind="fake",
        name=name,
        size_class=size_class,
        resource_keys=keys if keys is not None else (f"table:{name}",),
        spec=spec,
        priority=prio,
    )


class World:
    def __init__(self, run_state="running", **kwargs) -> None:
        self.clock = Clock()
        self.control = FakeControl(run_state)
        self.target = FakeTarget()
        self.health = FakeHealth()
        self.executor = FakeExecutor()
        self.alerts: list[str] = []
        kwargs.setdefault("submit", inline)
        kwargs.setdefault("admission_policy", AdmissionPolicy(disk_free_floor=0.2))
        self.kwargs = kwargs
        self.controller = self.make()

    def make(self, **overrides) -> lp.Controller:
        args = dict(self.kwargs) | overrides
        return lp.Controller(
            control=self.control,
            target=self.target,
            executors={"fake": self.executor},
            health=self.health,
            now=self.clock,
            sleep=self.clock.sleep,
            alert=self.alerts.append,
            **args,
        )

    def tick(self, n: int = 1) -> str:
        status = ""
        for _ in range(n):
            status = self.controller.tick()
            self.clock.advance(10)
        return status


# --- health samples for the charts ----------------------------------------------------


def test_each_reading_is_saved_for_the_charts_with_the_level():
    w = World()
    w.health.set("hold")
    w.tick()
    [(ts, node, m, level)] = w.control.samples
    assert ts == datetime.fromtimestamp(1_000_000.0, UTC)
    assert (node, level) == (1, "hold")
    assert m["cpu_fraction"] == 0.1
    assert m["p99_seconds"] == 0.01
    assert m["memory_fraction"] == 2 / 64
    assert m["disk_free_fraction"] == 0.8
    assert m["io_overload"] == 0.0
    assert "qps" not in m  # no earlier reading yet


def _waiting_world(**kwargs) -> World:
    """A run with one task that never starts, so it never finishes."""
    w = World(**kwargs)
    w.control.add(_new("a"))
    w.health.set("hold")
    return w


def test_samples_are_saved_every_30_seconds_with_qps_from_the_last_sample():
    w = _waiting_world()
    w.tick()  # t0: saved
    node = w.target.snap.nodes[0]
    w.target.snap = dataclasses.replace(
        w.target.snap, nodes=(dataclasses.replace(node, updated_epoch=31.0, query_count=600.0),)
    )
    w.tick(2)  # t0+10, t0+20: too soon
    assert len(w.control.samples) == 1
    w.tick()  # t0+30
    assert len(w.control.samples) == 2
    _, _, m, _ = w.control.samples[1]
    assert m["qps"] == 20.0  # 600 queries over the node's own 30 s


def test_no_sample_is_saved_from_an_unavailable_reading():
    w = _waiting_world()
    w.target.snap = Snapshot.unavailable("ConnectionTimeout")
    w.tick()
    assert w.control.samples == []
    w.target.snap = Snapshot(status="ok", nodes=(_node(),), stores=(_store(),))
    w.tick()  # the next good reading is saved at once, not 30 s later
    assert len(w.control.samples) == 1


def test_samples_need_the_lease_and_a_running_run():
    w = World(run_state="planned")
    w.tick()
    assert w.control.samples == []
    w.control.run_state = "running"
    w.control.lease = False
    w.tick()
    assert w.control.samples == []


def test_samples_are_saved_while_the_run_is_held_or_paused():
    w = World()
    w.control.add(_new("a"))
    w.control.run_desired = "held"
    w.tick()
    w.control.run_desired = "paused"
    w.tick(3)
    assert len(w.control.samples) == 2


# --- one tick, admission and steps ----------------------------------------------------


def test_a_ready_task_is_admitted_and_runs_its_steps_to_success():
    w = World()
    tid = w.control.add(_new("a"))
    w.tick()
    assert w.control.task(tid).state == "running"
    w.tick(3)
    assert w.executor.calls == [("a", "check"), ("a", "work")]
    assert w.control.task(tid).state == "succeeded"
    assert w.control.kinds(tid) == ["admitted", "step", "step", "succeeded"]
    assert w.control.run_state == "finished"
    assert w.tick() == "finished"


def test_the_health_line_is_logged_again_when_the_hold_reason_changes():
    w = World()
    w.control.add(_new("a"))
    w.health.set("hold", "P99 unknown on node 1 (+1 more)", metric="p99")
    w.tick()
    w.health.set("hold", "P99 unknown on node 1 (+1 more)", metric="p99")
    w.tick()
    w.health.set(
        "hold",
        "Collecting 10 minutes of metrics for a baseline (about 9 min left)",
        metric="baseline",
    )
    w.tick()
    w.health.set(
        "hold",
        "Collecting 10 minutes of metrics for a baseline (about 8 min left)",
        metric="baseline",
    )
    w.tick()
    w.health.set("hold", "CPU 85% on node 1 over the 80% hold limit", metric="cpu")
    w.tick()
    w.health.set("hold", "CPU 86% on node 1 over the 80% hold limit", metric="cpu")
    w.tick()
    reasons = [e.detail["reason"] for e in w.control.events if e.kind == "health"]
    assert reasons == [
        "P99 unknown on node 1 (+1 more)",
        "Collecting 10 minutes of metrics for a baseline (about 9 min left)",
        "Collecting 10 minutes of metrics for a baseline (about 8 min left)",
        "CPU 85% on node 1 over the 80% hold limit",
    ]
    assert w.control.health == ["hold"]  # the level itself is written once


def test_each_step_is_recorded_before_it_runs():
    w = World(submit=HeldRunner())
    tid = w.control.add(_new("a"))
    w.tick()
    assert w.control.task(tid).current_step == "check"


def test_nothing_is_admitted_unless_health_is_green():
    w = World()
    tid = w.control.add(_new("a"))
    w.health.set("hold", "CPU 85% on node 1 over the 80% hold limit")
    w.tick(3)
    assert w.control.task(tid).state == "pending"
    assert w.control.health == ["hold"]  # written once, when the level changes
    health = [e for e in w.control.events if e.kind == "health"]
    assert health[0].detail == {
        "level": "hold",
        "reason": "CPU 85% on node 1 over the 80% hold limit",
    }
    w.health.set("green", "Healthy")
    w.tick()
    assert w.control.task(tid).state == "running"


def test_running_steps_continue_at_hold():
    w = World()
    tid = w.control.add(_new("a"))
    w.tick()
    w.health.set("hold")
    w.tick(3)
    assert w.control.task(tid).state == "succeeded"


def test_a_lane_admits_only_its_current_concurrency():
    w = World(submit=HeldRunner())
    ids = [w.control.add(_new(f"m{i}", size_class="medium")) for i in range(3)]
    w.tick()
    assert [w.control.task(t).state for t in ids] == ["running", "running", "pending"]


def test_two_ready_tasks_sharing_a_key_never_start_together():
    w = World(submit=HeldRunner())
    a = w.control.add(_new("a", keys=("table:1",)))
    b = w.control.add(_new("b", keys=("table:1",)))
    w.tick()
    assert w.control.task(a).state == "running"
    assert w.control.task(b).state == "pending"


def test_a_dependency_waits_for_the_task_it_depends_on():
    w = World(submit=HeldRunner())
    a = w.control.add(_new("a"))
    b = w.control.add(_new("b"), depends_on=[a])
    w.tick(3)
    assert w.control.task(a).state == "running"
    assert w.control.task(b).state == "pending"
    w.control.set_task_state(a, "succeeded")
    w.tick()
    assert w.control.task(b).state == "running"


def test_a_refused_task_logs_why_once_until_the_reason_changes():
    w = World()
    w.target.snap = Snapshot(status="ok", nodes=(_node(rss=0.0, total=0.0),), stores=(_store(),))
    tid = w.control.add(_new("a", backfill=True))
    w.tick(3)
    waiting = [e for e in w.control.events if e.kind == "waiting"]
    assert len(waiting) == 1
    assert waiting[0].task_id == tid
    assert waiting[0].detail == {"reasons": ["Memory: no node has reported its memory yet"]}


def test_a_refused_task_logs_again_only_when_the_kind_of_reason_changes():
    # Memory moves every tick, and so do the numbers in its reason: one event, not one
    # per tick. A refusal of another kind (disk) is news and is logged.
    w = World()
    tid = w.control.add(_new("a", backfill=True, disk=5 * GB))
    for gb in (60, 61, 62):
        w.target.snap = Snapshot(status="ok", nodes=(_node(rss=gb * GB),), stores=(_store(),))
        w.tick()
    w.target.snap = Snapshot(status="ok", nodes=(_node(),), stores=(_store(available=30 * GB),))
    w.tick()
    waiting = [e for e in w.control.events if e.kind == "waiting" and e.task_id == tid]
    assert [e.detail["reasons"][0].split(":")[0] for e in waiting] == ["Memory", "Disk"]
    assert "would reach" in waiting[0].detail["reasons"][0]


def test_builds_admitted_within_the_ramp_window_count_against_memory():
    # 8 GB node using 4 GB: room under 80% (6.4 GB) for two 1 GiB builds, not three.
    w = World(submit=HeldRunner())
    w.target.snap = Snapshot(
        status="ok", nodes=(_node(rss=4 * GB, total=8 * GB),), stores=(_store(),)
    )
    ids = [w.control.add(_new(f"s{i}", backfill=True)) for i in range(4)]
    w.tick()
    assert [w.control.task(t).state for t in ids] == ["running", "running", "pending", "pending"]
    # RSS has not moved yet: the two builds still count as ramping and nothing more fits.
    w.tick(3)
    assert w.control.task(ids[2]).state == "pending"
    # Past the ramp window the live RSS speaks for them; it stayed at 4 GB, so two more fit.
    w.tick(6)
    assert w.control.task(ids[2]).state == "running"


def test_a_schema_change_the_console_did_not_start_holds_its_table():
    w = World()
    tid = w.control.add(_new("a", keys=("table:110",)))
    w.target.changes = [(110, "orders", "INDEX", "orders_total_idx", "BACKFILLING")]
    w.tick()
    assert w.control.task(tid).state == "pending"
    assert "did not start" in w.control.events[-1].detail["reasons"][0]
    w.target.changes = []
    w.tick()
    assert w.control.task(tid).state == "running"


def test_disk_counts_what_running_tasks_will_still_add():
    # 80 GB free of 100 GB, floor 20%: 60 GB of replicated room. Each task adds
    # 15 GB x RF 3 = 45 GB, so the first fits and the second does not.
    w = World(submit=HeldRunner())
    a = w.control.add(_new("a", size_class="medium", disk=15 * GB))
    b = w.control.add(_new("b", size_class="medium", disk=15 * GB))
    w.tick()
    assert w.control.task(a).state == "running"
    assert w.control.task(b).state == "pending"


def test_a_blackout_keeps_a_task_from_starting():
    w = World()
    w.controller.blackouts = [Blackout(w.clock() + 30, w.clock() + 3600, "full backup")]
    tid = w.control.add(_new("a", est=60))
    w.tick()
    assert w.control.task(tid).state == "pending"
    assert w.health.calls[-1]["in_blackout"] is False
    w.clock.advance(60)
    w.tick()
    assert w.health.calls[-1]["in_blackout"] is True


def test_health_is_told_whether_the_console_has_work_running():
    w = World(submit=HeldRunner())
    w.control.add(_new("a"))
    w.tick(2)
    assert [c["console_active"] for c in w.health.calls] == [False, True]


def test_a_restarted_controller_with_running_tasks_can_still_find_a_quiet_window():
    # A controller that restarts mid-run finds tasks marked running with nothing in
    # flight. Counting them as console work kept the baseline from ever forming, so
    # health held, the held tasks never moved, and the run stalled for hours.
    w = World(submit=HeldRunner())
    tid = w.control.add(_new("a"))
    w.control.tasks_by_id[tid] = dataclasses.replace(w.control.task(tid), state="running")
    w.tick()
    assert w.health.calls[0]["console_active"] is False


def test_lanes_grow_after_ten_green_minutes():
    w = World(submit=HeldRunner())
    for i in range(4):
        w.control.add(_new(f"l{i}", size_class="large"))
    w.tick()
    assert w.controller.lanes.current["large"] == 1
    w.tick(61)
    assert w.controller.lanes.current["large"] == 2
    assert "lane_grown" in w.control.kinds()


# --- what a step can report -----------------------------------------------------------


def test_a_blocking_step_has_its_job_recorded_from_running_jobs():
    runner = HeldRunner()
    w = World(submit=runner)
    tid = w.control.add(_new("a", steps=("create_copy",)))
    w.executor.jobs["a"] = (77,)
    w.tick(2)
    assert w.control.task(tid).crdb_job_ids == (77,)
    w.executor.script[("a", "create_copy")] = [StepResult(done=True, job_ids=(77,))]
    runner.release_all()
    w.tick()
    assert w.control.task(tid).state == "succeeded"
    assert w.control.task(tid).crdb_job_ids == (77,)


def test_each_blocking_step_of_a_task_has_its_own_job_recorded():
    runner = HeldRunner()
    w = World(submit=runner)
    tid = w.control.add(_new("a", steps=("1:create_copy", "2:create_copy")))
    w.executor.jobs["a"] = (77,)
    w.tick(2)
    assert w.control.task(tid).crdb_job_ids == (77,)
    runner.release_all()  # the first build ends; the second starts and blocks
    w.executor.jobs["a"] = (78,)
    w.tick(2)
    assert w.control.task(tid).current_step == "2:create_copy"
    assert w.control.task(tid).crdb_job_ids == (77, 78)


def test_a_step_that_is_not_done_yet_runs_again():
    w = World()
    tid = w.control.add(_new("a", steps=("check",)))
    w.executor.script[("a", "check")] = [StepResult(done=False, note="waiting")]
    w.tick(4)
    assert w.executor.calls == [("a", "check"), ("a", "check")]
    assert w.control.task(tid).state == "succeeded"


def test_hold_for_health_window_keeps_the_next_step_back_for_one_green_window():
    w = World(policy=lp.LoopPolicy(health_window_seconds=300))
    tid = w.control.add(_new("a", steps=("hide_old", "swap")))
    w.executor.script[("a", "hide_old")] = [StepResult(done=True, hold_for_health_window=True)]
    w.tick(2)  # admit + run hide_old, then collect it
    assert w.control.task(tid).current_step == "swap"
    w.tick(20)  # 200 s of green
    w.health.set("hold")
    w.tick()  # a reading that is not green restarts the window
    w.health.set("green")
    w.tick(25)  # 250 s
    assert ("a", "swap") not in w.executor.calls
    w.tick(10)
    assert ("a", "swap") in w.executor.calls
    assert "held_for_health_window" in w.control.kinds(tid)


def _windowed(w, name, keys=None, size_class="small", release=True):
    tid = w.control.add(_new(name, size_class=size_class, keys=keys, steps=("hide_old", "swap")))
    w.executor.script[(name, "hide_old")] = [
        StepResult(done=True, hold_for_health_window=True, release_slot=release)
    ]
    return tid


def test_a_window_between_two_builds_of_one_table_keeps_the_lane_slot():
    one_slot = Lanes({"huge": 1, "large": 2, "medium": 4, "small": 2})  # small starts at 1
    w = World(lanes=one_slot, policy=lp.LoopPolicy(health_window_seconds=300))
    a = _windowed(w, "a", release=False)
    b = w.control.add(_new("b", steps=("check",)))
    w.tick(2)
    assert w.control.task(a).current_step == "swap"
    assert "held_for_health_window" in w.control.kinds(a)
    assert w.control.task(b).state == "pending"  # a keeps its slot through the window
    w.tick(32)
    assert w.control.task(a).state == "succeeded"
    w.tick(2)
    assert w.control.task(b).state == "succeeded"


def test_a_window_between_indexes_is_short_and_the_one_after_a_tables_last_is_long():
    # The short one holds the table's lane slot, so it is what slows the run; the long
    # one gives the slot back and covers the table's statistics refresh.
    hybrid = lp.LoopPolicy(health_window_seconds=60, final_health_window_seconds=300)
    w = World(policy=hybrid)
    between = _windowed(w, "between", release=False)
    last = _windowed(w, "last", release=True)
    w.tick(2)
    held = {
        e.task_id: e.detail["seconds"]
        for e in w.control.events
        if e.kind == "held_for_health_window"
    }
    assert held == {between: 60, last: 300}
    w.tick(8)  # 80 s of green
    assert ("between", "swap") in w.executor.calls
    assert ("last", "swap") not in w.executor.calls
    w.tick(24)
    assert ("last", "swap") in w.executor.calls


def test_a_restarted_controller_waits_out_the_window_length_the_task_was_held_for():
    hybrid = lp.LoopPolicy(health_window_seconds=60, final_health_window_seconds=300)
    w = World(policy=hybrid)
    a = _windowed(w, "a", release=True)
    w.tick(2)
    w.controller = w.make()
    w.tick(10)  # 100 s: past the short window, not the long one
    assert ("a", "swap") not in w.executor.calls
    w.tick(24)
    assert ("a", "swap") in w.executor.calls
    assert w.control.task(a).state == "succeeded"


def test_the_baseline_is_logged_once_and_a_restarted_controller_starts_from_it():
    # Without it, a restart judges resumed and running builds by no baseline at all
    # until ten quiet minutes come, which builds in flight never allow.
    w = _waiting_world()
    w.tick()
    assert "baseline" not in w.control.kinds()
    w.health.baseline = Baseline(p99_seconds=0.017, qps=1800.0, contended_per_s=2.0)
    w.tick(3)
    logged = [e for e in w.control.events if e.kind == "baseline"]
    assert [e.detail for e in logged] == [
        {"p99_seconds": 0.017, "qps": 1800.0, "contended_per_s": 2.0}
    ]
    w.health = FakeHealth()
    w.health.set("hold")
    w.controller = w.make()
    w.tick()
    assert w.health.baseline == Baseline(0.017, 1800.0, 2.0)
    assert len([e for e in w.control.events if e.kind == "baseline"]) == 1


def test_a_restarted_controller_keeps_a_slot_that_was_not_given_back():
    one_slot = Lanes({"huge": 1, "large": 2, "medium": 4, "small": 2})
    w = World(lanes=one_slot, policy=lp.LoopPolicy(health_window_seconds=300))
    a = _windowed(w, "a", release=False)
    w.tick(2)
    w.controller = w.make(lanes=Lanes({"huge": 1, "large": 2, "medium": 4, "small": 2}))
    b = w.control.add(_new("b", steps=("check",)))
    w.tick(3)
    assert w.control.task(a).state == "running"
    assert w.control.task(b).state == "pending"


def test_a_task_waiting_its_health_window_gives_back_its_lane_slot_but_keeps_its_table():
    one_slot = Lanes({"huge": 1, "large": 2, "medium": 4, "small": 2})  # small starts at 1
    w = World(lanes=one_slot, policy=lp.LoopPolicy(health_window_seconds=300))
    a = _windowed(w, "a", keys=("table:1",))
    same_table = w.control.add(_new("a2", keys=("table:1",)))
    b = w.control.add(_new("b", keys=("table:2",), steps=("check",)))
    w.tick()
    assert w.control.task(b).state == "pending"  # the only slot is a's
    w.tick()  # a's hide_old asks for a window: its slot goes to b
    assert w.control.task(a).current_step == "swap"
    assert w.control.task(b).state in ("running", "succeeded")
    assert w.control.task(same_table).state == "pending"  # a still holds table:1


def test_after_its_window_a_task_finishes_without_taking_a_slot_back():
    one_slot = Lanes({"huge": 1, "large": 2, "medium": 4, "small": 2})
    w = World(lanes=one_slot, policy=lp.LoopPolicy(health_window_seconds=300))
    a = _windowed(w, "a")
    b = w.control.add(_new("b", steps=("check",)))
    w.executor.script[("b", "check")] = [StepResult(done=False)] * 100  # b keeps its slot
    w.tick(3)
    assert w.control.task(b).state == "running"
    w.tick(32)
    assert w.control.task(a).state == "succeeded"
    assert ("a", "swap") in w.executor.calls


def test_a_task_in_its_window_is_not_paused_by_shedding():
    w = World(submit=inline, policy=lp.LoopPolicy(health_window_seconds=300))
    a = _windowed(w, "a", size_class="large")
    w.tick(2)  # a admitted, then waiting in its window
    runner = HeldRunner()
    w.controller._submit = runner
    b = w.control.add(_new("b", size_class="large"))
    w.tick()
    assert w.control.task(b).state == "running"
    w.health.set("pause")
    w.tick()
    # Large halves from 1 to 0: b has a build to pause; a has nothing running.
    assert w.control.task(b).state == "paused"
    assert w.control.task(a).state == "running"


def test_a_restarted_controller_keeps_a_task_waiting_out_its_window_without_a_slot():
    one_slot = Lanes({"huge": 1, "large": 2, "medium": 4, "small": 2})
    w = World(lanes=one_slot, policy=lp.LoopPolicy(health_window_seconds=300))
    a = _windowed(w, "a")
    w.tick(2)
    assert w.control.task(a).current_step == "swap"
    w.controller = w.make(lanes=Lanes({"huge": 1, "large": 2, "medium": 4, "small": 2}))
    b = w.control.add(_new("b", steps=("check",)))
    w.executor.script[("b", "check")] = [StepResult(done=False)] * 100
    w.tick(5)
    assert ("a", "swap") not in w.executor.calls  # the window starts again, never skipped
    assert w.control.task(b).state == "running"  # and a still has no slot
    w.tick(30)
    assert ("a", "swap") in w.executor.calls


def test_a_manual_action_is_recorded_and_alerted_and_the_task_still_succeeds():
    w = World()
    tid = w.control.add(_new("a", steps=("drop_old",)))
    w.executor.script[("a", "drop_old")] = [
        StepResult(done=True, manual_action="x__rb_old is still in use; drop it by hand")
    ]
    w.tick(3)
    assert w.control.task(tid).state == "succeeded"
    manual = [e for e in w.control.events if e.kind == "manual_action"]
    assert manual[0].detail == {"action": "x__rb_old is still in use; drop it by hand"}
    assert any("drop it by hand" in a for a in w.alerts)


def test_a_step_error_fails_the_task_with_its_reason():
    w = World()
    tid = w.control.add(_new("a"))
    w.executor.script[("a", "check")] = [StepError("check: the definition changed")]
    w.tick(3)
    assert w.control.task(tid).state == "failed"
    assert w.control.errors[tid] == "check: the definition changed"
    assert any("the definition changed" in a for a in w.alerts)


def test_a_failed_task_puts_back_what_it_changed_at_once():
    w = World()
    tid = w.control.add(_new("a", steps=("stats_off", "1:check", "stats_restore")))
    w.executor.script[("a", "1:check")] = [StepError("1:check: the definition changed")]
    w.tick(4)
    assert w.control.task(tid).state == "failed"
    assert w.executor.restored == ["a"]
    restored = [e for e in w.control.events if e.kind == "restored"]
    assert restored[0].task_id == tid
    assert restored[0].detail == {"notes": ["restored a"]}
    assert ("a", "stats_restore") not in w.executor.calls


def test_a_task_that_fails_before_it_starts_restores_nothing():
    w = World()
    bad = _new("a")
    bad.spec.pop("sizing")
    w.control.add(bad)
    w.tick()
    assert w.executor.restored == []


def test_a_restore_that_leaves_something_changed_names_it_in_the_event_and_alert():
    w = World()
    tid = w.control.add(_new("a"))
    w.executor.script[("a", "check")] = [StepError("check: renamed outside the console")]
    w.executor.restore_left["a"] = ("auto stats",)
    w.tick(3)
    failed = [e for e in w.control.events if e.kind == "restore_failed"]
    assert failed[0].task_id == tid
    assert failed[0].detail == {"error": "RestoreIncomplete", "left": ["auto stats"]}
    assert any("auto stats" in a and "a" in a for a in w.alerts)


def test_an_unexpected_error_is_retried_then_fails_without_its_text():
    w = World(policy=lp.LoopPolicy(max_step_errors=3))
    tid = w.control.add(_new("a", steps=("check",)))
    w.executor.script[("a", "check")] = [RuntimeError(f"lost {PLANTED}")] * 3
    w.tick(7)
    assert w.control.task(tid).state == "failed"
    assert w.control.errors[tid] == "check: RuntimeError (3 times)"
    everything = repr(w.control.events) + repr(w.control.errors) + repr(w.alerts)
    assert "example-password" not in everything
    assert "db.invalid" not in everything


def test_a_transient_error_then_success_finishes_the_task():
    w = World()
    tid = w.control.add(_new("a", steps=("check",)))
    w.executor.script[("a", "check")] = [RuntimeError("blip")]
    w.tick(4)
    assert w.control.task(tid).state == "succeeded"


# --- pause loop -----------------------------------------------------------------------


def _running_pair(w):
    h = w.control.add(_new("h", size_class="huge"))
    s = w.control.add(_new("s", size_class="small"))
    w.executor.jobs = {"h": (11,), "s": (22,)}
    w.tick()
    return h, s


def test_a_pause_halves_lanes_and_pauses_huge_work_first_while_small_work_finishes():
    w = World(submit=HeldRunner())
    h, s = _running_pair(w)
    w.health.set("pause", "P99 92 ms on node 1 over the 80 ms limit", metric="p99")
    w.tick()
    assert w.control.task(h).state == "paused"
    assert w.control.task(s).state == "running"
    assert w.target.paused == [11]
    assert w.control.task(h).crdb_job_ids == (11,)  # recorded before it was paused
    assert w.controller.lanes.current == {"huge": 0, "large": 0, "medium": 1, "small": 2}
    paused = [e for e in w.control.events if e.kind == "task_paused"]
    assert paused[0].detail["by"] == "health"
    assert "P99 92 ms" in paused[0].detail["reason"]


def test_a_healthy_recheck_after_two_minutes_resumes_what_the_pause_stopped():
    w = World(submit=HeldRunner())
    h, _ = _running_pair(w)
    w.health.set("pause")
    w.tick()
    w.health.set("green")
    w.tick(11)  # 110 s after the pause: not yet
    assert w.control.task(h).state == "paused"
    w.tick()
    assert w.control.task(h).state == "running"
    assert w.target.resumed == [11]
    assert w.controller.lanes.current["huge"] == 1
    assert "resumed" in w.control.kinds()


def test_disk_io_pauses_recheck_every_five_minutes():
    w = World(submit=HeldRunner())
    h, _ = _running_pair(w)
    w.health.set("pause", metric="io")
    w.tick()
    w.health.set("green")
    w.tick(29)
    assert w.control.task(h).state == "paused"
    w.tick()
    assert w.control.task(h).state == "running"


def test_three_bad_rechecks_stop_the_run():
    w = World(submit=HeldRunner())
    h, s = _running_pair(w)
    w.health.set("pause")
    w.tick()
    w.tick(12)  # first re-check, still bad
    w.tick(12)  # second
    assert w.control.run_state == "running"
    w.tick(12)  # third
    assert w.control.run_state == "stopped"
    assert w.control.task(s).state == "paused"
    assert sorted(w.target.paused) == [11, 22]
    assert sorted(w.executor.restored) == ["h", "s"]
    assert any("3 re-checks" in a for a in w.alerts)


def test_the_same_build_paused_three_times_stops_the_run():
    w = World(submit=HeldRunner())
    h, _ = _running_pair(w)
    for _ in range(2):
        w.health.set("pause")
        w.tick()
        w.health.set("green")
        w.tick(12)
        assert w.control.task(h).state == "running"
    w.health.set("pause")
    w.tick()
    assert w.control.run_state == "stopped"
    assert any("paused 3 times" in a for a in w.alerts)


def test_pause_counts_survive_a_restart():
    w = World(submit=HeldRunner())
    h, _ = _running_pair(w)
    for _ in range(2):
        w.health.set("pause")
        w.tick()
        w.health.set("green")
        w.tick(12)
    w.controller = w.make(submit=HeldRunner())
    w.health.set("pause")
    w.tick()
    assert w.control.run_state == "stopped"


def _stopped_by_three_pauses(w):
    h, s = _running_pair(w)
    for _ in range(2):
        w.health.set("pause")
        w.tick()
        w.health.set("green")
        w.tick(12)
    w.health.set("pause")
    w.tick()
    assert w.control.run_state == "stopped"
    return h, s


def _person_resumes(w):
    """What the service does when a person resumes a stopped run."""
    w.control.run_state = "running"
    w.control.append_event(None, "run_resumed", {"reason": "looked at it"})


def test_a_resumed_stopped_run_goes_on_and_holds_tasks_a_person_paused():
    w = World(submit=HeldRunner())
    h, s = _stopped_by_three_pauses(w)
    w.control.tasks_by_id[h] = dataclasses.replace(w.control.task(h), desired_state="paused")
    w.health.set("green")
    assert w.tick() == "stopped"  # still stopped until a person resumes it
    _person_resumes(w)
    w.tick()
    assert w.control.task(s).state == "running"
    assert w.control.task(h).state == "paused"


@pytest.mark.parametrize("restart", [False, True])
def test_a_person_resuming_a_stopped_run_starts_the_pause_counts_over(restart):
    w = World(submit=HeldRunner())
    h, _ = _stopped_by_three_pauses(w)
    if restart:
        w.controller = w.make(submit=HeldRunner())
    _person_resumes(w)
    w.health.set("green")
    w.tick()
    assert w.control.task(h).state == "running"
    w.health.set("pause")
    w.tick()  # the build's first pause since the resume, not its fourth
    assert w.control.run_state == "running"
    assert w.control.task(h).state == "paused"


def test_nothing_new_is_admitted_during_a_pause_episode():
    w = World(submit=HeldRunner())
    _running_pair(w)
    w.health.set("pause")
    w.tick()
    late = w.control.add(_new("late"))
    w.health.set("green")
    w.tick(5)
    assert w.control.task(late).state == "pending"


# --- backups the console did not start ----------------------------------------------


def _backup(job_id, *, full=True, status="running", created=1_000_000.0, seconds=None):
    return bk.Job(
        job_id=job_id,
        status=status,
        created=created,
        finished=created + seconds if seconds is not None else None,
        schedule_id=None if full else "incr",
    )


def _incremental_running(job_id):
    incr = bk.Schedule(id="incr", label="hourly", active=True, next_run=None, full=False)
    return bk.Reading(schedules=(incr,), jobs=(_backup(job_id, full=False),))


def test_nothing_starts_while_a_backup_runs_and_one_event_says_so_each_way():
    w = World()
    w.target.backup_reading = _incremental_running(7)
    a = w.control.add(_new("a"))
    w.control.add(_new("b"))
    w.tick(3)
    assert w.control.task(a).state == "pending"
    assert w.control.kinds().count("backup_running") == 1
    assert "waiting" not in w.control.kinds()  # one run-level event, not one per task
    [e] = [e for e in w.control.events if e.kind == "backup_running"]
    assert e.detail == {"job_ids": [7], "full": False}
    w.target.backup_reading = bk.Reading()
    w.tick()
    assert w.control.task(a).state != "pending"
    assert w.control.kinds().count("backup_ended") == 1


def test_health_is_told_a_backup_is_running_so_it_learns_no_baseline_from_it():
    w = _waiting_world()
    w.target.backup_reading = _incremental_running(7)
    w.tick()
    assert w.health.calls[-1]["in_blackout"] is True
    w.target.backup_reading = bk.Reading()
    w.tick()
    assert w.health.calls[-1]["in_blackout"] is False


def test_a_full_backup_pauses_huge_and_large_builds_until_it_ends():
    w = World(submit=HeldRunner())
    h = w.control.add(_new("h", size_class="huge"))
    lg = w.control.add(_new("l", size_class="large"))
    s = w.control.add(_new("s", size_class="small"))
    w.executor.jobs = {"h": (11,), "l": (12,), "s": (22,)}
    w.tick()
    w.target.backup_reading = bk.Reading(jobs=(_backup(7),))
    w.tick()
    assert (w.control.task(h).state, w.control.task(lg).state) == ("paused", "paused")
    assert w.control.task(s).state == "running"
    assert sorted(w.target.paused) == [11, 12]
    paused = [e for e in w.control.events if e.kind == "task_paused"]
    assert {e.detail["by"] for e in paused} == {"backup"}
    w.tick(30)  # green all along: still paused while the backup runs
    assert w.control.task(h).state == "paused"
    w.target.backup_reading = bk.Reading()
    w.tick()
    assert (w.control.task(h).state, w.control.task(lg).state) == ("running", "running")
    assert sorted(w.target.resumed) == [11, 12]


def test_an_incremental_backup_pauses_nothing():
    w = World(submit=HeldRunner())
    h = w.control.add(_new("h", size_class="huge"))
    w.executor.jobs = {"h": (11,)}
    w.tick()
    w.target.backup_reading = _incremental_running(7)
    w.tick()
    assert w.control.task(h).state == "running"


def test_backup_pauses_never_count_towards_the_three_pause_stop():
    w = World(submit=HeldRunner())
    h = w.control.add(_new("h", size_class="huge"))
    w.executor.jobs = {"h": (11,)}
    w.tick()
    for n in range(4):
        w.target.backup_reading = bk.Reading(jobs=(_backup(n),))
        w.tick()
        w.target.backup_reading = bk.Reading()
        w.tick()
    assert w.control.run_state == "running"
    assert w.control.task(h).state == "running"


def test_a_health_episode_ending_during_a_full_backup_leaves_big_builds_paused():
    w = World(submit=HeldRunner())
    h = w.control.add(_new("h", size_class="huge"))
    w.executor.jobs = {"h": (11,)}
    w.tick()
    w.health.set("pause")
    w.tick()
    assert w.control.task(h).state == "paused"
    w.target.backup_reading = bk.Reading(jobs=(_backup(7),))
    w.health.set("green")
    w.tick(13)  # the recheck finds health green
    assert "resumed" in w.control.kinds()
    assert w.control.task(h).state == "paused"
    w.target.backup_reading = bk.Reading()
    w.tick()
    assert w.control.task(h).state == "running"


def test_an_upcoming_full_backup_keeps_out_a_build_that_would_run_into_it():
    w = World()
    now = w.clock()
    schedule = bk.Schedule(id="1", label="nightly", active=True, next_run=now + 1800, full=True)
    last = bk.Job(
        job_id=1,
        status="succeeded",
        created=now - 86400,
        finished=now - 86400 + 600,
        schedule_id="1",
    )
    w.target.backup_reading = bk.Reading(schedules=(schedule,), jobs=(last,))
    long = w.control.add(_new("long", est=3600))
    short = w.control.add(_new("short", est=600))
    w.tick()
    assert w.control.task(long).state == "pending"
    assert w.control.task(short).state != "pending"
    [waiting] = [e for e in w.control.events if e.kind == "waiting"]
    assert "full backup nightly" in waiting.detail["reasons"][0]


def test_a_backup_reading_that_fails_is_reported_once_and_work_goes_on():
    w = World()
    w.target.backup_error = RuntimeError(f"cannot reach {PLANTED}")
    a = w.control.add(_new("a"))
    w.tick(3)
    assert w.control.task(a).state != "pending"
    [e] = [e for e in w.control.events if e.kind == "backups_unknown"]
    assert e.detail == {"error": "RuntimeError"}


def test_a_restarted_controller_keeps_big_builds_paused_while_a_full_backup_runs():
    w = World(submit=HeldRunner())
    h = w.control.add(_new("h", size_class="huge"))
    w.executor.jobs = {"h": (11,)}
    w.tick()
    w.target.backup_reading = bk.Reading(jobs=(_backup(7),))
    w.tick()
    w.controller = w.make(submit=HeldRunner())
    w.tick(3)
    assert w.control.task(h).state == "paused"
    assert w.target.resumed == []


# --- thresholds changed while the run goes on ---------------------------------------


def test_thresholds_set_on_the_run_apply_at_the_next_tick_without_a_restart():
    w = _waiting_world()
    w.tick()
    assert w.health.set_calls == []  # nothing to change yet
    w.control.run_policy = {"thresholds": {"p99_limit_seconds": 0.075, "memory_hold": 0.85}}
    w.tick()
    t = w.health.thresholds
    assert (t.p99_limit_seconds, t.memory_hold) == (0.075, 0.85)
    assert w.controller.admission_policy.memory_hold == 0.85  # admission's hold line too
    [e] = [e for e in w.control.events if e.kind == "thresholds_applied"]
    assert e.detail["overrides"] == {"p99_limit_seconds": 0.075, "memory_hold": 0.85}
    w.tick(3)
    assert len(w.health.set_calls) == 1  # applied once, not every tick


def test_removing_an_override_goes_back_to_what_the_controller_started_with():
    w = _waiting_world()
    w.control.run_policy = {"thresholds": {"p99_limit_seconds": 0.075}}
    w.tick()
    w.control.run_policy = {"thresholds": {}}
    w.tick()
    assert w.health.thresholds.p99_limit_seconds == 0.037


def test_overrides_the_controller_cannot_apply_are_reported_once_and_the_old_ones_kept():
    w = _waiting_world()
    w.control.run_policy = {"thresholds": {"p99_limit_seconds": 0.075}}
    w.tick()
    w.control.run_policy = {"thresholds": {"p99_limit_seconds": 9.0}}
    w.tick(3)
    assert w.health.thresholds.p99_limit_seconds == 0.075
    [e] = [e for e in w.control.events if e.kind == "thresholds_refused"]
    assert "p99_limit_seconds must be between" in e.detail["error"]


# --- stop -----------------------------------------------------------------------------


def test_the_stop_level_stops_at_once_and_the_controller_then_waits():
    w = World(submit=HeldRunner())
    h, s = _running_pair(w)
    w.health.set("stop", "Live nodes 2 of 3 expected", metric="live_nodes")
    assert w.tick() == "stopped"
    assert w.control.run_state == "stopped"
    assert sorted(w.target.paused) == [11, 22]
    assert w.alerts[-1].startswith("Run stopped: Live nodes 2 of 3 expected")
    stopped = [e for e in w.control.events if e.kind == "stopped"]
    assert stopped[0].detail["restored"] == ["restored h", "restored s"]
    w.health.set("green")
    late = w.control.add(_new("late"))
    assert w.tick(3) == "stopped"
    assert w.control.task(late).state == "pending"


def test_stop_restores_only_tasks_in_flight_or_failed():
    w = World(submit=HeldRunner())
    done = w.control.add(_new("done", keys=("table:1",)))
    broken = w.control.add(_new("broken", keys=("table:2",)))
    rebuild = w.control.add(_new("rebuild", keys=("table:3",)))
    w.control.set_task_state(done, "succeeded")
    w.control.set_task_state(broken, "failed")
    w.tick()  # rebuild starts
    assert w.control.task(rebuild).state == "running"
    w.controller.stop("operator asked")
    # A finished table task put its own setting back; a failed one is tried again.
    assert sorted(w.executor.restored) == ["broken", "rebuild"]


def test_a_job_that_cannot_be_paused_is_reported_without_server_text():
    w = World(submit=HeldRunner())
    _running_pair(w)
    w.target.fail_pause = True
    w.health.set("stop")
    w.tick()
    failures = [e for e in w.control.events if e.kind == "job_pause_failed"]
    assert failures and failures[0].detail == {"job_id": 11, "error": "RuntimeError"}
    assert "example-password" not in repr(w.control.events) + repr(w.alerts)


# --- losing the control database ------------------------------------------------------


def test_one_missed_write_is_tolerated_and_two_pause_own_jobs_and_exit():
    w = World(submit=HeldRunner())
    _running_pair(w)
    w.control.down = True
    assert w.tick() == "control_unavailable"
    assert w.target.paused == []
    assert w.tick() == "exit"
    assert sorted(w.target.paused) == [11, 22]
    assert any("control database" in a for a in w.alerts)


def test_a_recovered_control_database_resets_the_count():
    w = World(submit=HeldRunner())
    _running_pair(w)
    w.control.down = True
    w.tick()
    w.control.down = False
    w.tick()
    w.control.down = True
    assert w.tick() == "control_unavailable"
    assert w.target.paused == []


def test_run_loops_until_exit_sleeping_one_interval_per_tick():
    w = World(submit=HeldRunner(), policy=lp.LoopPolicy(interval_seconds=10))
    _running_pair(w)
    w.control.down = True
    assert w.controller.run() == "exit"
    assert w.clock.slept == [10]


def test_run_ends_when_the_run_finishes():
    w = World()
    w.control.add(_new("a"))
    assert w.controller.run() == "finished"
    assert w.control.task(next(iter(w.control.tasks_by_id))).state == "succeeded"


def test_run_stops_after_max_ticks():
    w = World(submit=HeldRunner())
    w.control.add(_new("a"))
    assert w.controller.run(max_ticks=3) == "running"
    assert len(w.clock.slept) == 2


# --- lease and run state --------------------------------------------------------------


def test_without_the_lease_the_controller_does_nothing():
    w = World()
    tid = w.control.add(_new("a"))
    w.control.lease = False
    assert w.tick() == "no_lease"
    assert w.control.task(tid).state == "pending"


def test_a_planned_run_waits_for_its_plan_to_be_approved():
    w = World(run_state="planned")
    tid = w.control.add(_new("a"))
    assert w.tick() == "waiting_for_approval"
    assert w.control.task(tid).state == "pending"


def test_a_restarted_controller_carries_on_from_the_recorded_step():
    w = World(submit=HeldRunner())
    tid = w.control.add(_new("a", steps=("check", "create_copy", "verify")))
    w.control.set_task_state(tid, "running")
    w.control.set_task_step(tid, "create_copy", ())
    w.controller = w.make(submit=inline)
    w.tick(3)
    assert w.executor.calls == [("a", "create_copy"), ("a", "verify")]


# --- operator requests ----------------------------------------------------------------


def test_an_operator_pause_and_resume_of_a_task():
    w = World(submit=HeldRunner())
    h, _ = _running_pair(w)
    w.control.tasks_by_id[h] = dataclasses.replace(w.control.task(h), desired_state="paused")
    w.tick()
    assert w.control.task(h).state == "paused"
    assert w.target.paused == [11]
    w.tick(20)  # an operator pause is not a health pause: no re-check resumes it
    assert w.control.task(h).state == "paused"
    w.control.tasks_by_id[h] = dataclasses.replace(w.control.task(h), desired_state="running")
    w.tick()
    assert w.control.task(h).state == "running"
    assert w.target.resumed == [11]


def test_a_job_that_cannot_be_resumed_yet_keeps_its_task_paused_and_is_retried():
    # A job still in pause-requested refuses RESUME JOB. Calling the task running then
    # would leave its job paused for good, with the step waiting on it forever.
    w = World(submit=HeldRunner())
    h, _ = _running_pair(w)
    w.control.tasks_by_id[h] = dataclasses.replace(w.control.task(h), desired_state="paused")
    w.tick()
    w.target.fail_resume = 2
    w.control.tasks_by_id[h] = dataclasses.replace(w.control.task(h), desired_state="running")
    w.tick(2)
    assert w.control.task(h).state == "paused"
    failures = [e for e in w.control.events if e.kind == "job_resume_failed"]
    assert len(failures) == 1  # reported once, not every tick
    w.tick()
    assert w.control.task(h).state == "running"
    assert w.target.resumed == [11]


def test_an_operator_pause_does_not_count_towards_the_three_pause_stop():
    w = World(submit=HeldRunner())
    h, _ = _running_pair(w)
    for _ in range(3):
        w.control.tasks_by_id[h] = dataclasses.replace(w.control.task(h), desired_state="paused")
        w.tick()
        w.control.tasks_by_id[h] = dataclasses.replace(w.control.task(h), desired_state="running")
        w.tick()
    assert w.control.run_state == "running"


def test_an_operator_cancel_of_a_task_cancels_its_job_and_restores():
    w = World(submit=HeldRunner())
    h, s = _running_pair(w)
    w.control.tasks_by_id[h] = dataclasses.replace(w.control.task(h), desired_state="cancelled")
    w.tick()
    assert w.control.task(h).state == "cancelled"
    assert w.target.cancelled == [11]
    assert w.executor.restored == ["h"]
    assert w.control.task(s).state == "running"


def test_a_held_run_admits_nothing_and_running_work_continues():
    w = World()
    a = w.control.add(_new("a"))
    w.tick()
    b = w.control.add(_new("b"))
    w.control.run_desired = "held"
    w.tick(4)
    assert w.control.task(a).state == "succeeded"
    assert w.control.task(b).state == "pending"


def test_a_paused_run_pauses_its_tasks_and_resumes_them():
    w = World(submit=HeldRunner())
    h, s = _running_pair(w)
    w.control.run_desired = "paused"
    w.tick()
    assert {w.control.task(h).state, w.control.task(s).state} == {"paused"}
    w.control.run_desired = "running"
    w.tick()
    assert {w.control.task(h).state, w.control.task(s).state} == {"running"}
    assert sorted(w.target.resumed) == [11, 22]


def test_a_cancelled_run_cancels_jobs_restores_and_ends():
    w = World(submit=HeldRunner())
    h, s = _running_pair(w)
    waiting = w.control.add(_new("w"))
    w.control.run_desired = "cancelled"
    assert w.tick() == "cancelled"
    assert w.control.run_state == "cancelled"
    assert sorted(w.target.cancelled) == [11, 22]
    assert sorted(w.executor.restored) == ["h", "s"]
    states = {w.control.task(t).state for t in (h, s, waiting)}
    assert states == {"cancelled"}


def test_a_task_of_a_kind_with_no_executor_fails_instead_of_running():
    w = World(lanes=Lanes({"huge": 0, "large": 0, "medium": 0, "small": 1}))
    tid = w.control.add(dataclasses.replace(_new("x"), kind="unknown"))
    w.tick()
    assert w.control.task(tid).state == "failed"
    assert w.control.errors[tid] == "no executor for task kind 'unknown'"


def test_an_operator_sets_a_full_backups_length_in_the_runs_policy():
    w = World()
    w.control.add(_new("a"))
    w.health.set("hold", "waiting")
    full = bk.Schedule(id="f", label="nightly", active=True, next_run=w.clock() + 7200, full=True)
    w.target.backup_reading = bk.Reading(schedules=(full,))
    w.control.run_policy = {"backup_seconds": {"nightly": 5400, "bad": "x", "zero": 0}}
    w.tick()
    assert dict(w.controller.backup_policy.overrides) == {"nightly": 5400.0}
    [b] = w.controller._backup_blackouts
    assert b.end - full.next_run == 5400


def test_the_controller_says_what_it_runs_with_and_when_blackouts_change():
    w = World()
    w.control.add(_new("a"))
    w.health.set("hold", "waiting")  # keep the run going without admitting anything
    w.tick()
    [started] = [e for e in w.control.events if e.kind == "controller_started"]
    assert started.detail["health_window_seconds"] == w.controller.policy.health_window_seconds
    assert (
        started.detail["final_health_window_seconds"]
        == w.controller.policy.final_health_window_seconds
    )
    assert set(started.detail["lanes"]) == {"caps", "current"}
    full = bk.Schedule(id="f", label="nightly", active=True, next_run=w.clock() + 7200, full=True)
    w.target.backup_reading = bk.Reading(schedules=(full,))
    w.tick()
    w.tick()
    logged = [e for e in w.control.events if e.kind == "blackouts"]
    assert [len(e.detail["windows"]) for e in logged] == [0, 1]
    assert logged[-1].detail["windows"][0]["label"] == "full backup nightly"
