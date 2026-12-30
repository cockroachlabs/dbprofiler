"""Integration tests run against a real CockroachDB and skip unless JOBCONSOLE_TEST_URL
is set. Each test session gets its own uniquely named database and drops it at the end.

The URL is local test configuration. Never commit one; CI sets it for a disposable,
insecure single-node cluster that lives only for the length of the job.
"""

import os
import threading
import uuid

import psycopg
import pytest

URL = os.environ.get("JOBCONSOLE_TEST_URL", "")


def pytest_collection_modifyitems(config, items):
    if URL:
        return
    skip = pytest.mark.skip(reason="JOBCONSOLE_TEST_URL is not set")
    for item in items:
        item.add_marker(skip)


@pytest.fixture(scope="session")
def test_db():
    name = f"jobconsole_test_{uuid.uuid4().hex[:12]}"
    with psycopg.connect(URL, autocommit=True) as admin:
        admin.execute(f'CREATE DATABASE "{name}"')
    try:
        yield name
    finally:
        _drop_database(name)


def _drop_database(name):
    """Drop the session's database. A test that fails mid-way can leave a schema change
    paused on it, sometimes created moments later by a thread still finishing, and DROP
    DATABASE waits on such a job forever. So a sweeper cancels them until the drop ends."""
    done = threading.Event()

    def sweep():
        with psycopg.connect(URL, autocommit=True) as admin:
            admin.execute("RESET CLUSTER SETTING jobs.debug.pausepoints")
            while True:
                _cancel_unfinished_jobs(admin, name)
                if done.wait(2):
                    return

    sweeper = threading.Thread(target=sweep, daemon=True)
    sweeper.start()
    try:
        with psycopg.connect(URL, autocommit=True) as admin:
            admin.execute(f'DROP DATABASE IF EXISTS "{name}" CASCADE')
    finally:
        done.set()
        sweeper.join(timeout=10)


def _cancel_unfinished_jobs(admin, database):
    """Cancel the schema changes a failed test left paused on its database. Only paused
    ones: the DROP DATABASE itself is a running schema change on the same database."""
    # crdb_internal.jobs, not SHOW JOBS: SHOW JOBS shortens long descriptions.
    stuck = admin.execute(
        "SELECT job_id FROM crdb_internal.jobs "
        "WHERE job_type IN ('SCHEMA CHANGE', 'NEW SCHEMA CHANGE') "
        "AND status IN ('paused', 'pause-requested') "
        "AND strpos(description, %s) > 0",
        (database,),
    ).fetchall()
    for (job_id,) in stuck:
        try:
            admin.execute("CANCEL JOB %s", (job_id,))
        except psycopg.Error:
            pass  # it finished meanwhile


@pytest.fixture
def connect(test_db):
    """Open autocommit connections to the session's database; all are closed after the test."""
    opened = []

    def _connect():
        conn = psycopg.connect(URL, dbname=test_db, autocommit=True)
        opened.append(conn)
        return conn

    yield _connect
    for conn in opened:
        conn.close()


@pytest.fixture
def conn(connect):
    from jobconsole.control import store

    c = connect()
    store.apply_schema(c)
    return c
