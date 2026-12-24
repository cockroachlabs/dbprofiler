"""Preflight: what it reads, how it judges it, and the exact GRANT it prints for every
missing item. Nothing here needs a database: read_facts() runs against a fake
connection that answers each statement from a table."""

from __future__ import annotations

import dataclasses

import psycopg
import pytest

from jobconsole import preflight as pf
from jobconsole import sql
from jobconsole.health.metrics import NodeSample, Snapshot, StoreSample
from jobconsole.sizing import GB

MiB = 1024 * 1024
PLANTED = "postgresql://example-user:example-password@db.invalid:26257/example-db"
VERSION = "CockroachDB CCL v25.4.0 (x86_64-pc-linux-gnu, built 2025/10/28 18:45:28, go1.23.12)"


def _node(node_id, mem=16 * GB, age=2.0):
    return NodeSample(
        node_id=node_id,
        updated_epoch=1000.0,
        age_seconds=age,
        cpu_fraction=0.1,
        rss_bytes=2 * GB if mem else 0.0,
        total_mem_bytes=mem,
        query_count=10.0,
        contended_count=0.0,
        p99_seconds=0.01,
        rtt_seconds=0.001,
        live_nodes=3.0,
    )


def _store(store_id, capacity=100 * GB, available=60 * GB):
    return StoreSample(
        node_id=store_id,
        store_id=store_id,
        age_seconds=2.0,
        io_overload=0.0,
        l0_sublevels=0.0,
        capacity_bytes=capacity,
        available_bytes=available,
    )


SNAP = Snapshot.from_samples(
    [_node(1, 16 * GB), _node(2, 8 * GB), _node(3, 16 * GB)], [_store(1), _store(2), _store(3)]
)
TABLES = (
    pf.TablePrivileges(110, "public", "orders", can_create=True, can_select=True),
    pf.TablePrivileges(111, "public", "items", can_create=True, can_select=True),
    pf.TablePrivileges(112, "audit", "log", can_create=True, can_select=True),
)
BACKUPS = (
    pf.BackupSchedule(
        "1238", "nightly", "ACTIVE", "2027-01-01T02:00:00+00:00", "0 2 * * *", "FULL"
    ),
)
FACTS = pf.Facts(
    user="jobconsole_ctl",
    database="app",
    version=VERSION,
    is_admin=False,
    session={
        "autocommit_before_ddl": "on",
        "default_transaction_read_only": "off",
        "statement_timeout": "0",
    },
    system_privileges=dict.fromkeys(pf.SYSTEM_PRIVILEGES, True),
    tables=TABLES,
    snapshot=SNAP,
    settings={"backfill_buffer": "512 MiB", "cluster_auto_stats": True},
    backups=BACKUPS,
)


def _facts(**changes):
    return dataclasses.replace(FACTS, **changes)


def _check(report, name):
    [found] = [c for c in report.checks if c.name == name]
    return found


# --- the happy path -------------------------------------------------------------------


def test_a_cluster_with_everything_in_place_passes():
    report = pf.evaluate(FACTS)
    assert report.ok
    assert [c.status for c in report.checks] == ["pass"] * len(report.checks)
    assert report.fixes == []
    names = {c.name for c in report.checks}
    for privilege in [*pf.SYSTEM_PRIVILEGES, *pf.TABLE_PRIVILEGES]:
        assert f"privilege {privilege}" in names
    assert {"version", "session", "user", "metrics", "disk", "settings", "backups"} <= names


def test_every_privilege_in_the_spec_is_checked():
    assert set(pf.SYSTEM_PRIVILEGES) == {
        "VIEWACTIVITY",
        "VIEWCLUSTERMETADATA",
        "VIEWCLUSTERSETTING",
        "VIEWJOB",
        "VIEWSYSTEMTABLE",
    }
    assert set(pf.TABLE_PRIVILEGES) == {"CREATE", "SELECT"}


# --- version --------------------------------------------------------------------------


def test_the_version_must_be_in_the_support_matrix():
    check = _check(pf.evaluate(_facts(version=VERSION.replace("v25.4.0", "v25.2.7"))), "version")
    assert check.status == "fail"
    assert "v25.2.7" in check.detail and "25.4" in check.detail


def test_any_patch_of_a_supported_release_passes():
    check = _check(pf.evaluate(_facts(version=VERSION.replace("v25.4.0", "v25.4.23"))), "version")
    assert check.status == "pass"
    assert "v25.4.23" in check.detail


def test_an_unreadable_version_fails():
    report = pf.evaluate(_facts(version="PostgreSQL 16.1"))
    assert _check(report, "version").status == "fail"
    assert not report.ok


# --- system privileges ----------------------------------------------------------------


@pytest.mark.parametrize("privilege", sorted(pf.SYSTEM_PRIVILEGES))
def test_a_missing_system_privilege_is_named_with_its_grant(privilege):
    granted = dict.fromkeys(pf.SYSTEM_PRIVILEGES, True) | {privilege: False}
    report = pf.evaluate(_facts(system_privileges=granted))
    check = _check(report, f"privilege {privilege}")
    assert check.status == ("warn" if privilege in pf.OPTIONAL_PRIVILEGES else "fail")
    assert check.fixes == (f"GRANT SYSTEM {privilege} TO jobconsole_ctl;",)
    assert report.fixes == [f"GRANT SYSTEM {privilege} TO jobconsole_ctl;"]
    others = [c for c in report.checks if c.name.startswith("privilege") and c is not check]
    assert all(c.status == "pass" for c in others)


def test_only_viewsystemtable_is_optional_because_backups_can_be_entered_by_hand():
    assert pf.OPTIONAL_PRIVILEGES == ("VIEWSYSTEMTABLE",)
    granted = dict.fromkeys(pf.SYSTEM_PRIVILEGES, True) | {"VIEWSYSTEMTABLE": False}
    report = pf.evaluate(_facts(system_privileges=granted, backups=None))
    assert report.ok
    assert "by hand" in _check(report, "privilege VIEWSYSTEMTABLE").detail


def test_a_user_name_that_needs_quotes_is_quoted_in_the_grant():
    granted = dict.fromkeys(pf.SYSTEM_PRIVILEGES, True) | {"VIEWJOB": False}
    report = pf.evaluate(_facts(user="Job-Console", system_privileges=granted))
    assert report.fixes == ['GRANT SYSTEM VIEWJOB TO "Job-Console";']


def test_a_reserved_word_is_quoted_in_a_grant_so_the_statement_parses():
    tables = (
        pf.TablePrivileges(110, "public", "order", can_create=False, can_select=True),
        pf.TablePrivileges(111, "public", "items", can_create=True, can_select=True),
    )
    report = pf.evaluate(_facts(user="user", tables=tables))
    assert report.fixes == ['GRANT CREATE ON TABLE app.public."order" TO "user";']


def test_unreadable_system_privileges_fail_every_one():
    report = pf.evaluate(_facts(system_privileges=None))
    for privilege in pf.SYSTEM_PRIVILEGES:
        assert _check(report, f"privilege {privilege}").status in ("fail", "warn")
    assert not report.ok


# --- table privileges -----------------------------------------------------------------


def test_missing_table_privileges_name_each_table_and_the_grant_that_fixes_it():
    tables = (
        pf.TablePrivileges(110, "public", "orders", can_create=False, can_select=True),
        pf.TablePrivileges(111, "public", "items", can_create=True, can_select=True),
        pf.TablePrivileges(112, "audit", "log", can_create=False, can_select=False),
    )
    report = pf.evaluate(_facts(tables=tables))
    create = _check(report, "privilege CREATE")
    select = _check(report, "privilege SELECT")
    assert create.status == select.status == "fail"
    assert "2 of 3 tables" in create.detail
    assert "app.public.orders" in create.detail and "app.audit.log" in create.detail
    # One GRANT per table naming every privilege it lacks, so a table is never listed twice.
    assert report.fixes == [
        "GRANT CREATE ON TABLE app.public.orders TO jobconsole_ctl;",
        "GRANT CREATE, SELECT ON TABLE app.audit.log TO jobconsole_ctl;",
    ]


def test_a_schema_where_every_table_lacks_the_same_privileges_gets_one_grant():
    tables = (
        pf.TablePrivileges(110, "public", "orders", can_create=False, can_select=False),
        pf.TablePrivileges(111, "public", "items", can_create=False, can_select=False),
        pf.TablePrivileges(112, "audit", "log", can_create=True, can_select=True),
    )
    report = pf.evaluate(_facts(tables=tables))
    assert report.fixes == [
        "GRANT CREATE, SELECT ON ALL TABLES IN SCHEMA app.public TO jobconsole_ctl;"
    ]


def test_names_that_need_quotes_are_quoted_in_table_grants():
    tables = (pf.TablePrivileges(110, "Sales", "Order Lines", can_create=False, can_select=True),)
    report = pf.evaluate(_facts(database="app-db", tables=tables))
    assert report.fixes == [
        'GRANT CREATE ON TABLE "app-db"."Sales"."Order Lines" TO jobconsole_ctl;'
    ]


def test_scope_limits_the_tables_checked():
    tables = TABLES + (pf.TablePrivileges(200, "public", "other", False, False),)
    assert not pf.evaluate(_facts(tables=tables)).ok
    report = pf.evaluate(_facts(tables=tables), scope={110, 111})
    assert report.ok
    assert "2 tables" in _check(report, "privilege CREATE").detail


def test_unreadable_table_privileges_fail():
    report = pf.evaluate(_facts(tables=None))
    assert _check(report, "privilege CREATE").status == "fail"
    assert _check(report, "privilege SELECT").status == "fail"
    assert _check(report, "privilege USAGE").status == "fail"


def test_usage_on_every_schema_in_scope_passes():
    check = _check(pf.evaluate(_facts()), "privilege USAGE")
    assert check.status == "pass"
    assert "2 schemas" in check.detail


def test_a_schema_without_usage_fails_with_its_grant():
    # Every role has USAGE on public, but not on other schemas. CREATE on each table is
    # not enough there: CREATE INDEX fails with InsufficientPrivilege, as a rebuild on a
    # cluster with non-public schemas found after preflight had passed.
    tables = (
        pf.TablePrivileges(110, "public", "orders", True, True),
        pf.TablePrivileges(112, "audit", "log", True, True, can_use_schema=False),
        pf.TablePrivileges(113, "audit", "seen", True, True, can_use_schema=False),
    )
    report = pf.evaluate(_facts(tables=tables))
    check = _check(report, "privilege USAGE")
    assert check.status == "fail"
    assert "1 of 2 schemas" in check.detail and "app.audit" in check.detail
    assert report.fixes == ["GRANT USAGE ON SCHEMA app.audit TO jobconsole_ctl;"]
    assert not report.ok


def test_schema_usage_grants_quote_names_that_need_it():
    tables = (pf.TablePrivileges(110, "Sales Data", "orders", True, True, can_use_schema=False),)
    report = pf.evaluate(_facts(database="app-db", tables=tables))
    assert report.fixes == ['GRANT USAGE ON SCHEMA "app-db"."Sales Data" TO jobconsole_ctl;']


def test_a_database_with_no_tables_in_scope_warns():
    check = _check(pf.evaluate(_facts(tables=())), "privilege CREATE")
    assert check.status == "warn"
    assert "no tables" in check.detail


# --- session defaults and the user ----------------------------------------------------


def test_a_read_only_default_fails_with_the_statement_that_fixes_it():
    session = FACTS.session | {"default_transaction_read_only": "on"}
    check = _check(pf.evaluate(_facts(session=session)), "session")
    assert check.status == "fail"
    assert check.fixes == ("ALTER ROLE jobconsole_ctl SET default_transaction_read_only = false;",)


def test_autocommit_before_ddl_on_is_fine_because_the_swap_turns_it_off():
    check = _check(pf.evaluate(FACTS), "session")
    assert check.status == "pass"
    assert "autocommit_before_ddl" in check.detail


def test_a_default_statement_timeout_warns():
    session = FACTS.session | {"statement_timeout": "30000"}
    check = _check(pf.evaluate(_facts(session=session)), "session")
    assert check.status == "warn"
    assert "statement_timeout" in check.detail


def test_an_admin_user_warns_that_a_least_privilege_user_is_expected():
    report = pf.evaluate(_facts(is_admin=True))
    check = _check(report, "user")
    assert check.status == "warn"
    assert "admin" in check.detail
    assert report.ok


# --- metrics, disk, settings, backups -------------------------------------------------


def test_unreadable_metrics_fail_metrics_and_disk():
    report = pf.evaluate(_facts(snapshot=Snapshot.unavailable("InsufficientPrivilege")))
    assert _check(report, "metrics").status == "fail"
    assert _check(report, "disk").status == "fail"
    assert report.profile["nodes"] == []
    assert report.profile["node_memory_min_bytes"] is None


def test_a_node_that_has_not_reported_yet_warns_and_is_left_out_of_the_memory_minimum():
    snap = Snapshot.from_samples([_node(1, 16 * GB), _node(2, 0.0)], [_store(1), _store(2)])
    report = pf.evaluate(_facts(snapshot=snap))
    check = _check(report, "metrics")
    assert check.status == "warn"
    assert "n2" in check.detail
    assert report.profile["node_memory_min_bytes"] == 16 * GB


def test_free_disk_under_the_floor_fails_and_names_the_store():
    snap = Snapshot.from_samples(
        [_node(1), _node(2)], [_store(1), _store(2, capacity=100 * GB, available=15 * GB)]
    )
    check = _check(pf.evaluate(_facts(snapshot=snap), disk_free_floor=0.20), "disk")
    assert check.status == "fail"
    assert "s2" in check.detail and "15%" in check.detail and "20%" in check.detail


def test_free_disk_passes_with_the_fullest_store_named():
    check = _check(pf.evaluate(FACTS), "disk")
    assert check.status == "pass"
    assert "60%" in check.detail


def test_unreadable_settings_fail():
    check = _check(pf.evaluate(_facts(settings=None)), "settings")
    assert check.status == "fail"


def test_backups_found_are_listed_in_the_profile_with_no_storage_location():
    report = pf.evaluate(FACTS)
    assert "1 backup schedule" in _check(report, "backups").detail
    assert report.profile["backups"] == [
        {
            "id": "1238",
            "label": "nightly",
            "status": "ACTIVE",
            "next_run": "2027-01-01T02:00:00+00:00",
            "recurrence": "0 2 * * *",
            "backup_type": "FULL",
        }
    ]


def test_unreadable_backups_warn():
    check = _check(pf.evaluate(_facts(backups=None)), "backups")
    assert check.status == "warn"


# --- the profile ----------------------------------------------------------------------


def test_the_profile_records_nodes_memory_disk_buffer_and_backups():
    report = pf.evaluate(FACTS, checked_at="2026-12-22T12:00:00+00:00")
    p = report.profile
    assert p["checked_at"] == "2026-12-22T12:00:00+00:00"
    assert p["ok"] is True
    assert p["version"] == "v25.4.0"
    assert p["user"] == "jobconsole_ctl"
    assert p["database"] == "app"
    assert p["node_count"] == 3
    assert p["node_memory_min_bytes"] == 8 * GB
    assert p["nodes"][1] == {"node_id": 2, "total_mem_bytes": 8 * GB}
    assert p["stores"][0] == {
        "node_id": 1,
        "store_id": 1,
        "capacity_bytes": 100 * GB,
        "available_bytes": 60 * GB,
    }
    assert p["backfill_buffer_bytes"] == 512 * MiB
    assert p["cluster_auto_stats"] is True
    assert p["problems"] == []


def test_the_profile_lists_the_checks_that_did_not_pass():
    granted = dict.fromkeys(pf.SYSTEM_PRIVILEGES, True) | {"VIEWJOB": False}
    report = pf.evaluate(_facts(system_privileges=granted, is_admin=True))
    assert report.profile["ok"] is False
    assert report.profile["problems"] == ["user", "privilege VIEWJOB"]


@pytest.mark.parametrize(
    ("text", "expected"),
    [
        ("512 MiB", 512 * MiB),
        ("1.0 GiB", 1024 * MiB),
        ("64 KiB", 64 * 1024),
        ("100 MB", 100_000_000),
        ("2048", 2048),
        ("2048 B", 2048),
    ],
)
def test_byte_sizes_as_cockroachdb_prints_them(text, expected):
    assert pf.parse_byte_size(text) == expected


def test_a_byte_size_that_cannot_be_read_is_none():
    assert pf.parse_byte_size("lots") is None


# --- the report a person reads --------------------------------------------------------


def test_the_rendered_report_lists_every_problem_and_every_grant():
    granted = dict.fromkeys(pf.SYSTEM_PRIVILEGES, True) | {"VIEWJOB": False}
    tables = (pf.TablePrivileges(110, "public", "orders", can_create=False, can_select=True),)
    text = pf.render(pf.evaluate(_facts(system_privileges=granted, tables=tables)))
    assert "2 problems" in text
    assert "privilege VIEWJOB" in text
    assert "GRANT SYSTEM VIEWJOB TO jobconsole_ctl;" in text
    assert "GRANT CREATE ON TABLE app.public.orders TO jobconsole_ctl;" in text


def test_a_clean_report_says_so():
    text = pf.render(pf.evaluate(FACTS))
    assert "ready" in text.lower()
    assert "GRANT" not in text


# --- reading facts --------------------------------------------------------------------


class FakeConn:
    """Answers each statement from a table; a value that is an exception is raised."""

    def __init__(self, answers):
        self.answers = answers
        self.seen = []

    def execute(self, statement, params=None):
        self.seen.append(statement)
        answer = self.answers.get(statement, [])
        if isinstance(answer, Exception):
            raise answer
        return FakeCursor(answer)

    def cursor(self, row_factory=None):
        return FakeDictCursor(self)


class FakeCursor:
    def __init__(self, rows):
        self.rows = rows

    def fetchone(self):
        return self.rows[0] if self.rows else None

    def fetchall(self):
        return list(self.rows)


class FakeDictCursor:
    def __init__(self, conn):
        self.conn = conn

    def __enter__(self):
        return self

    def __exit__(self, *exc):
        return False

    def execute(self, statement, params=None):
        return self.conn.execute(statement, params)


def _denied():
    e = psycopg.errors.InsufficientPrivilege(f"user denied; connecting with {PLANTED}")
    return e


def _answers(**overrides):
    answers = {
        sql.SQL_PREFLIGHT_IDENTITY: [("jobconsole_ctl", "app", VERSION, False)],
        sql.SQL_PREFLIGHT_SESSION: [("on", "off", "0")],
        sql.SQL_PREFLIGHT_SYSTEM_PRIVILEGES: [(p, True) for p in pf.SYSTEM_PRIVILEGES],
        sql.SQL_PREFLIGHT_TABLE_PRIVILEGES: [(110, "audit", "orders", True, False, False)],
        sql.SQL_PREFLIGHT_BACKFILL_BUFFER: [("512 MiB",)],
        sql.SQL_PLANNER_CLUSTER_AUTO_STATS: [(True,)],
        sql.SQL_PREFLIGHT_BACKUP_SCHEDULES: [
            ("1238", "nightly", "ACTIVE", None, "0 2 * * *", "FULL")
        ],
        sql.SQL_READ_NODE_METRICS: _denied(),
    }
    answers.update(overrides)
    return answers


def test_read_facts_gathers_each_fact():
    conn = FakeConn(_answers())
    facts = pf.read_facts(conn)
    assert facts.user == "jobconsole_ctl"
    assert facts.database == "app"
    assert facts.version == VERSION
    assert facts.is_admin is False
    assert facts.session == FACTS.session
    assert facts.system_privileges == dict.fromkeys(pf.SYSTEM_PRIVILEGES, True)
    assert facts.tables == (pf.TablePrivileges(110, "audit", "orders", True, False, False),)
    assert facts.settings == {"backfill_buffer": "512 MiB", "cluster_auto_stats": True}
    assert facts.backups == (
        pf.BackupSchedule("1238", "nightly", "ACTIVE", None, "0 2 * * *", "FULL"),
    )
    assert facts.snapshot.status == "unavailable"


def test_session_defaults_are_read_before_the_metrics_query_sets_a_timeout():
    conn = FakeConn(_answers())
    pf.read_facts(conn)
    assert conn.seen.index(sql.SQL_PREFLIGHT_SESSION) < conn.seen.index(
        sql.SQL_SET_STATEMENT_TIMEOUT
    )


def test_a_fact_that_cannot_be_read_is_none_and_its_error_is_only_a_class_and_code():
    conn = FakeConn(
        _answers(
            **{
                sql.SQL_PREFLIGHT_BACKUP_SCHEDULES: _denied(),
                sql.SQL_PREFLIGHT_BACKFILL_BUFFER: _denied(),
            }
        )
    )
    facts = pf.read_facts(conn)
    assert facts.backups is None
    assert facts.settings is None
    assert facts.errors["backups"] == "InsufficientPrivilege (42501)"
    report = pf.evaluate(facts)
    text = pf.render(report) + repr(report) + repr(facts)
    assert "example-password" not in text
    assert "db.invalid" not in text
    assert "example-user" not in text


def test_the_grants_preflight_prints_are_never_issued():
    """GRANT text lives in sql.py so a reviewer can see it, but read_facts runs only
    the read-only preflight statements."""
    conn = FakeConn(_answers())
    pf.read_facts(conn)
    assert not [s for s in conn.seen if s.lstrip().upper().startswith(("GRANT", "ALTER"))]
