"""The API and the CLI against a real CockroachDB: sign in, register a cluster, run
preflight, plan, approve, steer, and let the controller built for the run finish it.
A cluster registered with an unreachable planted connection string proves the real
driver's message, which names the host and user, never reaches a response."""

import io
import logging
import os
import time
import uuid
from concurrent.futures import ThreadPoolExecutor

import psycopg
import pytest
from fastapi.testclient import TestClient

from jobconsole import cli, service
from jobconsole.api.app import create_app
from jobconsole.control import store
from jobconsole.controller import loop as lp
from jobconsole.controller.admission import AdmissionPolicy
from jobconsole.health.rules import Baseline, HealthRules, Thresholds

URL = os.environ.get("JOBCONSOLE_TEST_URL", "")
PLANTED = "postgresql://example-user:example-password@db.invalid:26257/example-db"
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


@pytest.fixture
def target_db():
    name = f"jobconsole_api_{uuid.uuid4().hex[:10]}"
    with psycopg.connect(URL, autocommit=True) as admin:
        admin.execute(f'CREATE DATABASE "{name}"')
        admin.execute(
            f'CREATE TABLE "{name}".public.items (id INT PRIMARY KEY, v INT, INDEX items_v_idx (v))'
        )
        admin.execute(
            f'INSERT INTO "{name}".public.items SELECT i, i % 7 FROM generate_series(1, 300) AS i'
        )
    try:
        yield name
    finally:
        with psycopg.connect(URL, autocommit=True) as admin:
            admin.execute(f'DROP DATABASE IF EXISTS "{name}" CASCADE')


def _settled_preflight(call, token, cluster, database, wait_seconds=60):
    deadline = time.monotonic() + wait_seconds
    while True:
        r = call("POST", f"/api/clusters/{cluster}/preflight", token, json={"database": database})
        metrics = next(c for c in r.json()["checks"] if c["name"] == "metrics")
        if metrics["status"] != "warn" or time.monotonic() > deadline:
            return r
        time.sleep(1)


def test_the_api_drives_a_rebuild_from_sign_in_to_finished(
    connect, conn, target_db, monkeypatch, caplog
):
    caplog.set_level(logging.DEBUG)
    monkeypatch.setenv("JOBCONSOLE_TARGET_IT", URL)
    monkeypatch.setenv("JOBCONSOLE_TARGET_PLANTED", PLANTED)
    console = service.Console(service.StoreRepo(connect))
    suffix = uuid.uuid4().hex[:6]
    root = service.User("cli:test", "admin")
    console.create_user(root, f"ada-{suffix}", "example-password", "admin")
    console.create_user(root, f"otto-{suffix}", "example-password", "operator")
    client = TestClient(create_app(console))
    bodies = []

    def call(method, path, token=None, **kw):
        headers = {"Authorization": f"Bearer {token}"} if token else {}
        r = client.request(method, path, headers=headers, **kw)
        bodies.append(r.text)
        return r

    def sign_in(name):
        r = call("POST", "/api/session", json={"name": name, "password": "example-password"})
        assert r.status_code == 200, r.text
        return r.json()["token"]

    ada, otto = sign_in(f"ada-{suffix}"), sign_in(f"otto-{suffix}")

    body = {"name": f"it-{suffix}", "secret_ref": "env:JOBCONSOLE_TARGET_IT"}
    cluster = call("POST", "/api/clusters", ada, json=body).json()["id"]
    r = _settled_preflight(call, ada, cluster, target_db)
    assert r.status_code == 200 and r.json()["ok"], r.json()["text"]

    r = call(
        "POST", "/api/runs", ada, json={"cluster_id": cluster, "name": "it", "database": target_db}
    )
    assert r.status_code == 201, r.text
    run = r.json()["id"]
    assert "items_v_idx" in r.json()["plan"]
    assert r.json()["state"] == "planned"
    assert call("POST", f"/api/runs/{run}/approve", otto).status_code == 403
    assert call("POST", f"/api/runs/{run}/approve", ada).status_code == 200
    assert (
        call(
            "POST", f"/api/runs/{run}/desired-state", otto, json={"state": "held", "reason": "wait"}
        ).status_code
        == 200
    )
    assert (
        call("POST", f"/api/runs/{run}/desired-state", otto, json={"state": "running"}).status_code
        == 200
    )

    pool = ThreadPoolExecutor(max_workers=2)
    controller = service.build_controller(
        lambda: psycopg.connect(URL, dbname=conn.info.dbname, autocommit=True),
        uuid.UUID(run),
        health=lp.RulesHealth(HealthRules(LOOSE, baseline=QUIET)),
        admission_base=AdmissionPolicy(disk_free_floor=0.0, replication_factor=1),
        loop_policy=lp.LoopPolicy(
            interval_seconds=0.2, health_window_seconds=0, final_health_window_seconds=0
        ),
        executor_disk_floor=0.0,
        submit=pool.submit,
        alert=lambda message: None,
    )
    deadline = time.monotonic() + 120
    while call("GET", f"/api/runs/{run}", otto).json()["state"] != "finished":
        assert time.monotonic() < deadline, call("GET", f"/api/runs/{run}/events", otto).json()[-5:]
        controller.tick()
        time.sleep(0.2)
    pool.shutdown(wait=True)

    tasks = call("GET", f"/api/runs/{run}/tasks", otto).json()
    assert {t["state"] for t in tasks} == {"succeeded"}
    events = call("GET", f"/api/runs/{run}/events", otto).json()
    by_people = [(e["actor"], e["kind"]) for e in events if e["actor"] != "controller"]
    assert by_people == [
        (f"ada-{suffix}", "plan_created"),
        (f"ada-{suffix}", "plan_approved"),
        (f"otto-{suffix}", "desired_state"),
        (f"otto-{suffix}", "desired_state"),
    ]
    actions = [(a.actor, a.action) for a in store.list_audit(conn, limit=200)]
    for expected in [
        (f"ada-{suffix}", "add_cluster"),
        (f"ada-{suffix}", "preflight"),
        (f"ada-{suffix}", "create_run"),
        (f"ada-{suffix}", "approve_run"),
        (f"otto-{suffix}", "set_run_desired_state"),
    ]:
        assert expected in actions

    # A cluster whose connection string points nowhere: the real libpq message names
    # db.invalid and example-user; neither may come back.
    body = {"name": f"planted-{suffix}", "secret_ref": "env:JOBCONSOLE_TARGET_PLANTED"}
    planted = call("POST", "/api/clusters", ada, json=body).json()["id"]
    r = call("POST", f"/api/clusters/{planted}/preflight", ada, json={})
    assert r.status_code == 502
    assert "OperationalError" in r.text

    everything = "\n".join(bodies) + caplog.text
    everything += repr(store.list_audit(conn, limit=200)) + repr(
        store.list_events(conn, uuid.UUID(run))
    )
    for secret in ("example-password", "example-user", "db.invalid"):
        assert secret not in everything, secret


def test_the_cli_uses_the_real_store(connect, conn, monkeypatch):
    control_url = psycopg.conninfo.make_conninfo(URL, dbname=conn.info.dbname)
    monkeypatch.setenv(cli.CONTROL_URL_ENV, control_url)
    out, err = io.StringIO(), io.StringIO()
    passwords = ["example-password", "example-password"]
    name = f"cli-{uuid.uuid4().hex[:6]}"
    assert cli.main(["init"], out=out, err=err) == 0, err.getvalue()
    code = cli.main(
        ["user", "add", name, "--role", "viewer"],
        ask_password=lambda prompt: passwords.pop(0),
        out=out,
        err=err,
    )
    assert code == 0, err.getvalue()
    assert store.get_user(conn, name)[2] == "viewer"
    assert cli.main(["status"], out=out, err=err) == 0
    code = cli.main(["approve", str(uuid.uuid4())], out=out, err=err)
    assert code == 1 and "not found" in err.getvalue()
