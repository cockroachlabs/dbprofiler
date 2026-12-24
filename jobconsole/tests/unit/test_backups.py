"""Backups the console did not start: which run now, and when the next full one will."""

from __future__ import annotations

from jobconsole.controller import backups as bk
from jobconsole.controller.admission import Blackout

HOUR = 3600.0
NOW = 1_000_000.0
FULL = bk.Schedule(id="1", label="nightly", active=True, next_run=NOW + HOUR, full=True)
INCR = bk.Schedule(id="2", label="nightly", active=True, next_run=NOW + 600, full=False)


def _job(job_id, schedule_id=None, *, created, seconds=None, status="succeeded"):
    return bk.Job(
        job_id=job_id,
        status=status,
        created=created,
        finished=created + seconds if seconds is not None else None,
        schedule_id=schedule_id,
    )


def test_a_full_schedule_becomes_a_blackout_as_long_as_its_slowest_recent_run_padded():
    reading = bk.Reading(
        schedules=(FULL, INCR),
        jobs=(
            _job(1, "1", created=NOW - 3 * 86400, seconds=200),
            _job(2, "1", created=NOW - 2 * 86400, seconds=300),
            _job(3, "1", created=NOW - 86400, seconds=100),
            _job(4, "2", created=NOW - 600, seconds=900),  # an incremental: not counted
        ),
    )
    [b] = bk.blackouts(reading, bk.BackupPolicy(pad=1.5))
    assert b == Blackout(NOW + HOUR, NOW + HOUR + 450, "full backup nightly")


def test_only_the_last_few_runs_count_and_failed_ones_never():
    old_slow = _job(1, "1", created=NOW - 9 * 86400, seconds=5000)
    recent = [_job(i, "1", created=NOW - i * 86400, seconds=100) for i in range(2, 7)]
    failed = _job(9, "1", created=NOW - 3600, seconds=4000, status="failed")
    reading = bk.Reading(schedules=(FULL,), jobs=(old_slow, *recent, failed))
    [b] = bk.blackouts(reading, bk.BackupPolicy(pad=1.0, history=5))
    assert b.end - b.start == 100


def test_a_full_schedule_never_run_gets_the_default_length():
    [b] = bk.blackouts(bk.Reading(schedules=(FULL,)), bk.BackupPolicy(default_seconds=1800))
    assert b.end - b.start == 1800


def test_paused_schedules_and_incrementals_are_no_blackout():
    paused = bk.Schedule(id="3", label="weekly", active=False, next_run=None, full=True)
    assert bk.blackouts(bk.Reading(schedules=(paused, INCR)), bk.BackupPolicy()) == []


def test_running_backups_and_which_of_them_are_full():
    reading = bk.Reading(
        schedules=(FULL, INCR),
        jobs=(
            _job(1, "1", created=NOW - 86400, seconds=100),  # finished
            _job(2, "2", created=NOW - 30, status="running"),  # scheduled incremental
            _job(3, "1", created=NOW - 20, status="running"),  # scheduled full
            _job(4, None, created=NOW - 10, status="running"),  # by hand: counted as full
        ),
    )
    assert [j.job_id for j in reading.running()] == [2, 3, 4]
    assert [j.job_id for j in reading.full_running()] == [3, 4]
