"""Backups the console did not start: which run now, and when the next full one will.

The controller never touches a backup. It works around them:

- Each active full backup schedule is a blackout from its next run for as long as its
  slowest recent run took, padded, so admission starts nothing that would still be
  building when it begins. A schedule never run gets a default length.
- While any backup runs, nothing new is admitted. While a full one runs, huge and large
  builds are paused, and they resume when it ends, not when an estimate says so: once
  a schedule starts its job, its next run moves on, so the running job is what counts.

A scheduled backup is full or incremental by its schedule. One started by hand counts
as full: its job reads the same either way (CockroachDB records an incremental as
BACKUP INTO '<folder>' IN '<location>', like a full one), and its description is never
read anyway, since it carries the storage location, which can hold a credential.
"""

from __future__ import annotations

from collections.abc import Sequence
from dataclasses import dataclass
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
    # Length of a full backup whose schedule has never finished one.
    default_seconds: float = 1800.0
    pad: float = 1.5
    # Recent finished runs of a schedule that its length is taken from.
    history: int = 5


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


def _length(reading: Reading, schedule_id: str, policy: BackupPolicy) -> float:
    done = sorted(
        (
            j
            for j in reading.jobs
            if j.schedule_id == schedule_id and j.status == "succeeded" and j.finished is not None
        ),
        key=lambda j: j.created,
    )[-policy.history :]
    if not done:
        return policy.default_seconds
    return max(j.finished - j.created for j in done if j.finished is not None) * policy.pad


def blackouts(reading: Reading, policy: BackupPolicy) -> list[Blackout]:
    found = []
    for s in reading.schedules:
        if not (s.active and s.full and s.next_run is not None):
            continue
        length = max(_length(reading, s.id, policy), 1.0)
        found.append(Blackout(s.next_run, s.next_run + length, f"full backup {s.label}"))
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
