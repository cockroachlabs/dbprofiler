"""The other-jobs summary line: jobs the console did not start, in one line for the UI."""

from __future__ import annotations

import pytest
from fakes import PLANTED

from jobconsole import other_jobs, sql
from jobconsole.other_jobs import Job, SchemaChange

REFRESH = "Table statistics refresh for"


def _summary(jobs=(), changes=(), own_jobs=(), own_tables=()):
    return other_jobs.summarize(
        list(jobs), list(changes), own_job_ids=set(own_jobs), own_table_ids=set(own_tables)
    )


def test_nothing_running_says_none():
    assert _summary()["line"] == "Other jobs: none"


def test_the_spec_example():
    s = _summary(
        jobs=[
            Job(1, "BACKUP", "running", None),
            Job(
                2, "AUTO CREATE STATS", "running", "Table statistics refresh for app.public.orders"
            ),
            Job(3, "CREATE STATS", "running", "CREATE STATISTICS s FROM app.public.items"),
        ],
        changes=[SchemaChange(table_id=57, table_name="users")],
    )
    assert s["line"] == (
        "Other jobs: backup running · stats on orders, items · schema change on users"
    )
    assert [g["kind"] for g in s["groups"]] == ["backup", "stats", "schema change"]


def test_the_console_own_jobs_and_tables_are_left_out():
    s = _summary(
        jobs=[Job(9, "CREATE STATS", "running", "CREATE STATISTICS s FROM app.public.mine")],
        changes=[SchemaChange(110, "mine"), SchemaChange(111, "theirs")],
        own_jobs={9},
        own_tables={110},
    )
    assert s["line"] == "Other jobs: schema change on theirs"


def test_statistics_on_system_tables_are_housekeeping_and_left_out():
    s = _summary(
        jobs=[
            Job(
                1, "AUTO CREATE STATS", "running", "Table statistics refresh for system.public.jobs"
            )
        ]
    )
    assert s["line"] == "Other jobs: none"


def test_long_table_lists_are_cut_with_a_count():
    jobs = [
        Job(i, "AUTO CREATE STATS", "running", f"Table statistics refresh for app.public.t{i}")
        for i in range(6)
    ]
    assert _summary(jobs=jobs)["line"] == "Other jobs: stats on t0, t1, t2 and 3 more"


def test_one_table_with_several_changes_is_named_once():
    s = _summary(changes=[SchemaChange(5, "users"), SchemaChange(5, "users")])
    assert s["line"] == "Other jobs: schema change on users"


def test_counts_jobs_of_kinds_without_tables():
    s = _summary(
        jobs=[
            Job(1, "BACKUP", "running", None),
            Job(2, "BACKUP", "running", None),
            Job(3, "CHANGEFEED", "running", None),
            Job(4, "IMPORT", "running", None),
        ]
    )
    assert s["line"] == "Other jobs: 2 backups running · import running · changefeed running"


def test_stats_with_an_unreadable_description_still_count():
    s = _summary(jobs=[Job(1, "AUTO CREATE STATS", "running", "something else")])
    assert s["line"] == "Other jobs: stats running"


@pytest.mark.parametrize(
    ("description", "table"),
    [
        ("Table statistics refresh for app.public.orders", "orders"),
        ('Table statistics refresh for app.public."Odd Name"', '"Odd Name"'),
        (
            "CREATE STATISTICS s FROM app.public.items WITH OPTIONS AS OF SYSTEM TIME '-1us'",
            "items",
        ),
        ("CREATE STATISTICS s FROM [123]", None),
        ("", None),
        (None, None),
    ],
)
def test_stats_table(description, table):
    assert other_jobs.stats_table(description) == table


def test_a_backup_description_is_never_read():
    # A backup job's description carries its storage URI, which can hold credentials.
    # The query reads descriptions only for statistics jobs.
    text = sql.SQL_TARGET_OTHER_JOBS
    assert "description" in text
    assert "CASE WHEN job_type IN" in text
    s = _summary(jobs=[Job(1, "BACKUP", "running", f"BACKUP INTO '{PLANTED}'")])
    assert PLANTED not in repr(s)
    assert "example-password" not in repr(s)
