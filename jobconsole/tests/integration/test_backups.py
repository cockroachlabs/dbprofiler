"""Reading backup schedules and jobs from a real CockroachDB."""

import time
import uuid

from jobconsole.controller import loop as lp


def test_schedules_and_jobs_are_read_with_their_kind_and_times_in_utc(connect):
    c = connect()
    where = f"nodelocal://1/jc-test-{uuid.uuid4().hex[:8]}"
    table = f"bk_{uuid.uuid4().hex[:8]}"
    c.execute(f"CREATE TABLE {table} (id INT PRIMARY KEY)")
    rows = c.execute(
        f"CREATE SCHEDULE jc_test FOR BACKUP TABLE {table} INTO '{where}' "
        "RECURRING '@hourly' FULL BACKUP '@daily' "
        "WITH SCHEDULE OPTIONS first_run = '2099-01-01 00:00:00+00'"
    ).fetchall()
    ids = [str(r[0]) for r in rows]
    try:
        full_job = c.execute(f"BACKUP TABLE {table} INTO '{where}'").fetchone()[0]
        incr_job = c.execute(f"BACKUP TABLE {table} INTO LATEST IN '{where}'").fetchone()[0]
        reading = lp.SqlTarget(connect).backups()
    finally:
        for schedule_id in ids:
            c.execute("DROP SCHEDULE %s", (int(schedule_id),))

    mine = {s.id: s for s in reading.schedules if s.id in ids}
    full = [s for s in mine.values() if s.full]
    assert len(full) == 1
    assert full[0].active
    assert full[0].next_run == 4070908800.0  # 2099-01-01 UTC
    jobs = {j.job_id: j for j in reading.jobs}
    assert jobs[full_job].status == "succeeded"
    assert jobs[full_job].schedule_id is None  # started by hand
    # Its job reads like a full one, so a backup started by hand counts as full.
    assert reading.is_full(jobs[incr_job])
    # system.jobs keeps `created` without a time zone: read as UTC, not local time.
    assert abs(jobs[full_job].created - time.time()) < 120
    assert jobs[full_job].finished >= jobs[full_job].created
