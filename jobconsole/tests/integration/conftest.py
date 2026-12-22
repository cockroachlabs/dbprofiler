"""Integration tests run against a real CockroachDB and skip unless JOBCONSOLE_TEST_URL
is set. Each test session gets its own uniquely named database and drops it at the end.

The URL is local test configuration. Never commit one; CI sets it for a disposable,
insecure single-node cluster that lives only for the length of the job.
"""

import os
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
        with psycopg.connect(URL, autocommit=True) as admin:
            admin.execute(f'DROP DATABASE IF EXISTS "{name}" CASCADE')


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
