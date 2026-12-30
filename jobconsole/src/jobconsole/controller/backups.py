"""Backups the console did not start: which run now, and when the next full one will.

The controller never touches a backup. It works around them:

- Each active full backup schedule is a blackout from a lead time before its next run
  for as long as a full backup takes, padded, so admission starts nothing that would
  still be building when it begins. How long a full backup takes comes from the
  slowest recent full run of any schedule (fulls of the same data take about the same
  time), never less than a floor: the first runs on a new or just-restored cluster back
  up almost nothing and take seconds. An operator can set a schedule's length by label.
- A full run whose time has come but whose job has not appeared yet keeps its blackout
  until the job appears or a start limit passes: the scheduler starts jobs a little
  after their time, and work admitted in that gap would build through the backup.
- While any backup runs, nothing new is admitted. While a full one runs, huge and large
  builds are paused, and they resume when it ends, not when an estimate says so: once
  a schedule starts its job, its next run moves on, so the running job is what counts.

A scheduled backup is full or incremental by its schedule. One started by hand counts
as full: its job reads the same either way (CockroachDB records an incremental as
BACKUP INTO '<folder>' IN '<location>', like a full one), and its description is never
read anyway, since it carries the storage location, which can hold a credential.
"""

from __future__ import annotations

from collections.abc import Mapping, Sequence
from dataclasses import dataclass, field
from typing import Any

from jobconsole.controller.admission import Blackout


@dataclass(frozen=True)
class Schedule:
    id: str
    label: str
    active: bool
    next_run: float | None  # epoch seconds; None while paused
    full: bool


@dataclass(frozen=True)
class Job:
    job_id: int
    status: str
    created: float
    finished: float | None
    schedule_id: str | None


@dataclass(frozen=True)
class BackupPolicy:
    # Length of a full backup when no full backup has finished on the cluster, and the
    # least any full backup is taken to last.
    default_seconds: float = 1800.0
    pad: float = 1.5
    # Recent finished full runs (of any schedule) that the length is taken from.
    history: int = 5
    # The blackout starts this long before a full run's scheduled time.
    lead_seconds: float = 900.0
    # How long past its scheduled time a full run's job may take to appear before its
    # blackout is let go (a schedule whose scheduler is stuck must not hold work forever).
    start_limit_seconds: float = 3600.0
    # Operator-set lengths, by schedule label: these replace the history.
    overrides: Mapping[str, float] = field(default_factory=dict)


@dataclass(frozen=True)
class Reading:
    schedules: tuple[Schedule, ...] = ()
    jobs: tuple[Job, ...] = ()

    def running(self) -> list[Job]:
        return [j for j in self.jobs if j.status == "running"]

    def is_full(self, job: Job) -> bool:
        by_id = {s.id: s for s in self.schedules}
        if job.schedule_id is not None and job.schedule_id in by_id:
            return by_id[job.schedule_id].full
        return True

    def full_running(self) -> list[Job]:
        return [j for j in self.running() if self.is_full(j)]


def full_length(reading: Reading, policy: BackupPolicy, label: str | None = None) -> float:
    """How long a full backup is taken to last: an operator's length for the label, or
    the slowest of the cluster's last few finished full runs padded, never under the
    default."""
    if label is not None and label in policy.overrides:
        return float(policy.overrides[label])
    done = sorted(
        (
            j
            for j in reading.jobs
            if j.status == "succeeded" and j.finished is not None and reading.is_full(j)
        ),
        key=lambda j: j.created,
    )[-policy.history :]
    longest = max((j.finished - j.created for j in done if j.finished is not None), default=0.0)
    return max(longest * policy.pad, policy.default_seconds)


def _started(reading: Reading, schedule: Schedule, since: float) -> bool:
    return any(j.schedule_id == schedule.id and j.created >= since for j in reading.jobs)


def blackouts(reading: Reading, policy: BackupPolicy, now: float | None = None) -> list[Blackout]:
    """A blackout per active full schedule. With now, a run whose time has passed but
    whose job has not appeared stays blacked out until now plus a minute, re-read every
    tick, up to the start limit."""
    found = []
    for s in reading.schedules:
        if not (s.active and s.full and s.next_run is not None):
            continue
        length = max(full_length(reading, policy, s.label), 1.0)
        start, end = s.next_run - policy.lead_seconds, s.next_run + length
        label = f"full backup {s.label}"
        if (
            now is not None
            and s.next_run <= now < s.next_run + policy.start_limit_seconds
            and not _started(reading, s, s.next_run)
        ):
            end = max(end, now + 60.0)
            label = f"full backup {s.label} (due, waiting for it to start)"
        found.append(Blackout(start, end, label))
    return found


def from_rows(schedule_rows: Sequence[Sequence[Any]], job_rows: Sequence[Sequence[Any]]) -> Reading:
    schedules = tuple(
        Schedule(
            id=str(r[0]),
            label=str(r[1]),
            active=bool(r[2]),
            next_run=float(r[3]) if r[3] is not None else None,
            full=bool(r[4]),
        )
        for r in schedule_rows
    )
    jobs = tuple(
        Job(
            job_id=int(r[0]),
            status=str(r[1]),
            created=float(r[2]),
            finished=float(r[3]) if r[3] is not None else None,
            schedule_id=str(r[4]) if r[4] is not None else None,
        )
        for r in job_rows
    )
    return Reading(schedules=schedules, jobs=jobs)
