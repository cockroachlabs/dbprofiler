"""Preflight and the spec's privilege table against a real CockroachDB.

A user holding exactly the documented privileges passes preflight and runs a full
rebuild; taking away any one of them makes preflight name it, and the GRANT it prints,
run as an admin, puts it back. The users and the database here are created for this
module and dropped at the end; the GRANTs and REVOKEs touch nothing else.
"""

import os
import socket
import time
import uuid
from concurrent.futures import ThreadPoolExecutor

import psycopg
import pytest

from jobconsole import preflight as pf
from jobconsole.control import store
from jobconsole.controller import loop as lp
from jobconsole.controller.admission import AdmissionPolicy
from jobconsole.health.rules import Baseline, HealthRules, Thresholds
from jobconsole.processors.index_rebuild import planner
from jobconsole.processors.index_rebuild.executor import IndexRebuildExecutor
from jobconsole.sizing import SizeThresholds

TINY = SizeThresholds(small_below=1, medium_below=2, large_up_to=3)  # every table is huge
LOOSE = Thresholds(
    cpu_hold=2.0,
    cpu_pause=3.0,
    memory_hold=2.0,
    memory_pause=3.0,
    io_hold=50.0,
    io_pause=100.0,
    p99_limit_seconds=60.0,
    disk_free_floor=0.0,
)
QUIET = Baseline(p99_seconds=0.01, qps=0.0, contended_per_s=1e9)
TABLES = ("pv_orders", "pv_items")
URL = os.environ.get("JOBCONSOLE_TEST_URL", "")


def _admin():
    return psycopg.connect(URL, autocommit=True)


@pytest.fixture(scope="module")
def target():
    """A database with two tables, a sequence and a view, and a user holding exactly
    the documented privileges."""
    suffix = uuid.uuid4().hex[:10]
    database, user = f"jobconsole_pv_{suffix}", f"jc_ctl_{suffix}"
    with _admin() as admin:
        admin.execute(f'CREATE DATABASE "{database}"')
        for t in TABLES:
            admin.execute(
                f'CREATE TABLE "{database}".public.{t} '
                f"(id INT PRIMARY KEY, v INT, w INT, INDEX {t}_v_idx (v), INDEX {t}_w_idx (w))"
            )
            admin.execute(
                f'INSERT INTO "{database}".public.{t} '
                "SELECT i, i % 89, i % 97 FROM generate_series(1, 500) AS i"
            )
        # Neither is rebuilt, and CREATE has no meaning on a sequence: preflight must
        # not ask for it on either.
        admin.execute(f'CREATE SEQUENCE "{database}".public.pv_seq')
        admin.execute(f'CREATE VIEW "{database}".public.pv_view AS SELECT 1 AS one')
        admin.execute(f'CREATE USER "{user}"')
        for privilege in pf.SYSTEM_PRIVILEGES:
            admin.execute(f'GRANT SYSTEM {privilege} TO "{user}"')
        for t in TABLES:
            admin.execute(f'GRANT CREATE, SELECT ON TABLE "{database}".public.{t} TO "{user}"')
    try:
        yield database, user
    finally:
        with _admin() as admin:
            admin.execute(f'DROP DATABASE IF EXISTS "{database}" CASCADE')
            for privilege in pf.SYSTEM_PRIVILEGES:
                admin.execute(f'REVOKE SYSTEM {privilege} FROM "{user}"')
            admin.execute(f'DROP USER IF EXISTS "{user}"')


def _as_user(target):
    database, user = target
    return psycopg.connect(URL, user=user, dbname=database, autocommit=True)


def _settled_report(target, wait_seconds=60):
    """A node that just started reports no memory until its first metrics pass, which
    preflight rightly warns about. CI starts the cluster seconds before this runs."""
    deadline = time.monotonic() + wait_seconds
    while True:
        with _as_user(target) as conn:
            report = pf.run(conn)
        metrics = next(c for c in report.checks if c.name == "metrics")
        if metrics.status != "warn" or time.monotonic() > deadline:
            return report
        time.sleep(1)


def _check(report, name):
    return next(c for c in report.checks if c.name == name)


def test_a_user_with_the_documented_privileges_passes(target):
    report = _settled_report(target)
    failing = [(c.name, c.status, c.detail) for c in report.checks if c.status != "pass"]
    # The only allowed non-pass is backups being empty, which still passes.
    assert failing == [], pf.render(report)
    assert report.ok
    assert report.fixes == []
    p = report.profile
    assert p["user"] == target[1]
    assert p["version"].startswith("v25.4.")
    assert p["node_count"] >= 1
    assert p["node_memory_min_bytes"] > 0
    assert p["backfill_buffer_bytes"] == 512 * 1024 * 1024  # the v25.4 default
    assert p["stores"] and all(s["capacity_bytes"] > 0 for s in p["stores"])
    assert isinstance(p["backups"], list)


def test_root_is_reported_as_an_admin(target):
    with psycopg.connect(URL, dbname=target[0], autocommit=True) as conn:
        report = pf.run(conn)
    assert _check(report, "user").status == "warn"


@pytest.mark.parametrize("privilege", sorted(pf.SYSTEM_PRIVILEGES))
def test_removing_a_system_privilege_makes_preflight_name_it(target, privilege):
    database, user = target
    with _admin() as admin:
        admin.execute(f'REVOKE SYSTEM {privilege} FROM "{user}"')
    try:
        report = _settled_report(target)
        check = _check(report, f"privilege {privilege}")
        assert check.status == ("warn" if privilege in pf.OPTIONAL_PRIVILEGES else "fail")
        assert report.fixes == [f"GRANT SYSTEM {privilege} TO {user};"]
        others = [
            c.name
            for c in report.checks
            if c.name.startswith("privilege") and c is not check and c.status != "pass"
        ]
        assert others == []
    finally:
        # Put it back with the exact text preflight printed: it must be valid SQL.
        with _admin() as admin:
            admin.execute(f"GRANT SYSTEM {privilege} TO {user}")
    assert _check(_settled_report(target), f"privilege {privilege}").status == "pass"


@pytest.mark.parametrize("privilege", sorted(pf.TABLE_PRIVILEGES))
def test_removing_a_table_privilege_makes_preflight_name_it(target, privilege):
    database, user = target
    with _admin() as admin:
        admin.execute(f'REVOKE {privilege} ON TABLE "{database}".public.pv_items FROM "{user}"')
    try:
        report = _settled_report(target)
        check = _check(report, f"privilege {privilege}")
        assert check.status == "fail"
        assert "pv_items" in check.detail and "pv_orders" not in check.detail
        fix = f"GRANT {privilege} ON TABLE {database}.public.pv_items TO {user};"
        assert report.fixes == [fix]
        with _admin() as admin:
            admin.execute(fix)
    except BaseException:
        with _admin() as admin:
            admin.execute(f'GRANT {privilege} ON TABLE "{database}".public.pv_items TO "{user}"')
        raise
    assert _check(_settled_report(target), f"privilege {privilege}").status == "pass"


def test_a_schema_without_usage_makes_preflight_name_it(target):
    """CREATE on a table outside public is not enough without USAGE on its schema:
    CREATE INDEX fails. Preflight must say so, and its GRANT must fix it."""
    database, user = target
    with _admin() as admin:
        admin.execute(f'CREATE SCHEMA "{database}".pv_audit')
        admin.execute(f'CREATE TABLE "{database}".pv_audit.log (id INT PRIMARY KEY, v INT)')
        admin.execute(f'GRANT CREATE, SELECT ON TABLE "{database}".pv_audit.log TO "{user}"')
    try:
        # The failure this check guards against.
        with _as_user(target) as conn, pytest.raises(psycopg.errors.InsufficientPrivilege):
            conn.execute("CREATE INDEX pv_audit_log_v ON pv_audit.log (v)")
        report = _settled_report(target)
        check = _check(report, "privilege USAGE")
        assert check.status == "fail"
        assert "1 of 2 schemas" in check.detail and f"{database}.pv_audit" in check.detail
        fix = f"GRANT USAGE ON SCHEMA {database}.pv_audit TO {user};"
        assert report.fixes == [fix]
        with _admin() as admin:
            admin.execute(fix)
        assert _check(_settled_report(target), "privilege USAGE").status == "pass"
        with _as_user(target) as conn:
            conn.execute("CREATE INDEX pv_audit_log_v ON pv_audit.log (v)")
    finally:
        with _admin() as admin:
            admin.execute(f'DROP SCHEMA IF EXISTS "{database}".pv_audit CASCADE')


def test_a_user_with_the_documented_privileges_runs_a_full_rebuild(target, conn):
    """Plan, profile and rebuild entirely as the least-privileged user; only the
    control database (the suite's own) is written as root."""
    database, user = target

    def connect():
        return _as_user(target)

    report = _settled_report(target)
    assert report.ok, pf.render(report)

    with connect() as c:
        plan = planner.plan(planner.read_catalog(c), thresholds=TINY)
        before = _indexes(c)
    # One task per table, each turning auto stats off around its two rebuilds.
    assert len(plan.tasks) == 2
    assert all(len(t.spec["indexes"]) == 2 for t in plan.tasks)
    assert all(t.spec["auto_stats"]["turn_off"] for t in plan.tasks)

    cluster = store.create_cluster(conn, name=f"c-{uuid.uuid4().hex[:8]}", conn_secret_ref="ref")
    store.set_cluster_profile(conn, cluster, report.profile)
    run_id = store.create_run(conn, cluster, name="pv", kind="index_rebuild", policy={})
    store.set_run_state(conn, run_id, "running")
    planner.write_plan(conn, run_id, plan)

    assert store.get_cluster(conn, cluster).profile == report.profile
    pool = ThreadPoolExecutor(max_workers=4)
    controller = lp.Controller(
        control=lp.StoreControl(
            lambda: psycopg.connect(URL, dbname=conn.info.dbname, autocommit=True),
            run_id=run_id,
            cluster_id=cluster,
            holder=f"{socket.gethostname()}-pv",
        ),
        target=lp.SqlTarget(connect),
        executors={"index_rebuild": IndexRebuildExecutor(connect, disk_free_floor=0.0)},
        health=lp.RulesHealth(HealthRules(LOOSE, baseline=QUIET)),
        admission_policy=AdmissionPolicy(disk_free_floor=0.0, replication_factor=1),
        policy=lp.LoopPolicy(
            interval_seconds=0.2, health_window_seconds=0, final_health_window_seconds=0
        ),
        submit=pool.submit,
        alert=lambda message: None,
    )
    deadline = time.monotonic() + 180
    while store.get_run(conn, run_id)[0] != "finished":
        if time.monotonic() > deadline:
            tasks = [(t.name, t.state, t.current_step) for t in store.list_run_tasks(conn, run_id)]
            events = [(e.kind, e.detail) for e in store.list_events(conn, run_id)[-8:]]
            pytest.fail(f"timed out; tasks {tasks}; events {events}")
        controller.tick()
        time.sleep(0.2)
    pool.shutdown(wait=True)

    tasks = store.list_run_tasks(conn, run_id)
    assert {t.state for t in tasks} == {"succeeded"}
    with connect() as c:
        after = _indexes(c)
    assert sorted(after) == sorted(before)
    assert all(after[name] != before[name] for name in before), "an index was not rebuilt"


def _indexes(conn):
    return {
        (table, name): index_id
        for table, name, index_id in conn.execute(
            "SELECT descriptor_name, index_name, index_id FROM crdb_internal.table_indexes "
            "WHERE index_type = 'secondary' AND descriptor_name = ANY(%s)",
            (list(TABLES),),
        )
    }
