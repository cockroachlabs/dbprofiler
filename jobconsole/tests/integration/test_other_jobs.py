"""The other-jobs reading against a real CockroachDB."""

import uuid

from jobconsole import other_jobs, sql


def test_the_reading_runs_and_reads_descriptions_of_statistics_jobs_only(conn):
    reading = other_jobs.read(conn)
    assert all(isinstance(j, other_jobs.Job) for j in reading.jobs)
    assert all(j.status == "running" for j in reading.jobs)
    assert all(
        j.stats_description is None for j in reading.jobs if not j.job_type.endswith("STATS")
    )
    summary = other_jobs.summarize(
        reading.jobs, reading.schema_changes, own_job_ids=set(), own_table_ids=set()
    )
    assert summary["line"].startswith("Other jobs: ")


def test_a_dropped_table_is_not_reported_as_a_schema_change(connect):
    c = connect()
    name = f"dropped_{uuid.uuid4().hex[:8]}"
    c.execute(f"CREATE TABLE {name} (id INT PRIMARY KEY, v INT, INDEX (v))")
    table_id = c.execute("SELECT %s::REGCLASS::INT", (name,)).fetchone()[0]
    c.execute(f"DROP TABLE {name}")
    # The failure this guards against: the raw view still lists the dropped table.
    raw = {r[0] for r in c.execute(sql.SQL_TARGET_SCHEMA_CHANGES)}
    assert table_id in raw
    assert table_id not in {s.table_id for s in other_jobs.read(c).schema_changes}
