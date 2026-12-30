"""The HTTP API: sign-in, roles, every route, and the planted credential that must
never come back in a response or a log line."""

from __future__ import annotations

import logging
import uuid

import pytest
from fakes import FakeTarget, good_report
from fastapi.testclient import TestClient

from jobconsole import model, other_jobs, service
from jobconsole.api.app import create_app
from jobconsole.model import NewTask
from jobconsole.processors.index_rebuild.planner import Plan

SECRETS = ("example-password", "example-user", "db.invalid", "JOBCONSOLE_TARGET_EXAMPLE")


def _plan(conn):
    sizing = {
        "size_class": "small",
        "work_bytes": 1,
        "est_seconds": 1,
        "reason": "r",
        "disk_bytes": 1,
        "backfill": True,
    }
    return Plan(
        database="app",
        tasks=[
            NewTask(
                kind="index_rebuild",
                name="rebuild a on app.t",
                size_class="small",
                resource_keys=("table:1",),
                spec={"action": "rebuild_index", "sizing": sizing},
            )
        ],
    )


class Recorder:
    """A TestClient that keeps every response body, to search for leaks at the end."""

    def __init__(self, client):
        self.client = client
        self.bodies = []

    def __call__(self, method, path, token=None, **kw):
        headers = {"Authorization": f"Bearer {token}"} if token else {}
        r = self.client.request(method, path, headers=headers, **kw)
        self.bodies.append(r.text)
        return r


@pytest.fixture
def setup(repo, planted_secret):
    target = FakeTarget()
    console = service.Console(
        repo,
        target_connect=target,
        plan_fn=_plan,
        preflight_fn=lambda conn, scope=None: good_report(),
        render_fn=lambda p: "PLAN\n",
        other_jobs_fn=lambda conn: other_jobs.Reading(
            [other_jobs.Job(1, "BACKUP", "running", None)], []
        ),
    )
    root = service.User("cli:test", "admin")
    for name, role in (("ada", "admin"), ("otto", "operator"), ("vera", "viewer")):
        console.create_user(root, name, "example-password", role)
    call = Recorder(TestClient(create_app(console)))
    tokens = {
        name: call(
            "POST", "/api/session", json={"name": name, "password": "example-password"}
        ).json()["token"]
        for name in ("ada", "otto", "vera")
    }
    return call, tokens, repo, target, planted_secret


def test_health_check_needs_no_sign_in(setup):
    call, *_ = setup
    assert call("GET", "/api/healthz").json() == {"ok": True}


def test_every_other_route_needs_a_valid_token(setup):
    call, *_ = setup
    assert call("GET", "/api/clusters").status_code == 401
    assert call("GET", "/api/clusters", token="not-a-token").status_code == 401


def test_a_wrong_password_is_refused_without_saying_which_part_was_wrong(setup):
    call, *_ = setup
    a = call("POST", "/api/session", json={"name": "ada", "password": "example-password-wrong"})
    b = call("POST", "/api/session", json={"name": "nobody", "password": "example-password-wrong"})
    assert a.status_code == b.status_code == 401
    assert a.json() == b.json()


def test_me_and_sign_out(setup):
    call, tokens, *_ = setup
    assert call("GET", "/api/me", token=tokens["otto"]).json() == {
        "name": "otto",
        "role": "operator",
    }
    assert call("DELETE", "/api/session", token=tokens["otto"]).status_code == 204
    assert call("GET", "/api/me", token=tokens["otto"]).status_code == 401


def test_users_are_managed_by_admins(setup):
    call, tokens, *_ = setup
    body = {"name": "nia", "password": "example-password", "role": "viewer"}
    assert call("POST", "/api/users", token=tokens["otto"], json=body).status_code == 403
    assert call("POST", "/api/users", token=tokens["ada"], json=body).status_code == 201
    names = [u["name"] for u in call("GET", "/api/users", token=tokens["ada"]).json()]
    assert "nia" in names
    assert call("GET", "/api/users", token=tokens["vera"]).status_code == 403


def test_the_whole_flow_as_admin_operator_and_viewer(setup):
    call, tokens, repo, target, secret_ref = setup
    ada, otto, vera = tokens["ada"], tokens["otto"], tokens["vera"]

    r = call("POST", "/api/clusters", token=ada, json={"name": "prod", "secret_ref": secret_ref})
    assert r.status_code == 201
    cluster = r.json()["id"]
    assert (
        call(
            "POST", "/api/clusters", token=otto, json={"name": "x", "secret_ref": secret_ref}
        ).status_code
        == 403
    )
    assert [c["name"] for c in call("GET", "/api/clusters", token=vera).json()] == ["prod"]

    r = call("POST", f"/api/clusters/{cluster}/preflight", token=ada, json={"database": "app"})
    assert r.status_code == 200
    assert r.json()["ok"] is True
    assert r.json()["fixes"] == []
    assert "Preflight" in r.json()["text"]

    r = call(
        "POST",
        "/api/runs",
        token=ada,
        json={"cluster_id": cluster, "name": "r1", "database": "app"},
    )
    assert r.status_code == 201
    run = r.json()["id"]
    assert r.json()["plan"] == "PLAN\n"
    assert call("GET", f"/api/runs/{run}/plan", token=vera).json()["text"] == "PLAN\n"
    assert call("GET", f"/api/runs?cluster_id={cluster}", token=vera).json()[0]["id"] == run

    assert call("POST", f"/api/runs/{run}/approve", token=otto).status_code == 403
    assert call("POST", f"/api/runs/{run}/approve", token=ada).status_code == 200
    assert call("POST", f"/api/runs/{run}/approve", token=ada).status_code == 409
    assert call("GET", f"/api/runs/{run}", token=vera).json()["state"] == "running"

    r = call(
        "POST",
        f"/api/runs/{run}/desired-state",
        token=otto,
        json={"state": "paused", "reason": "batch"},
    )
    assert r.status_code == 200
    assert (
        call(
            "POST", f"/api/runs/{run}/desired-state", token=vera, json={"state": "running"}
        ).status_code
        == 403
    )
    assert (
        call(
            "POST", f"/api/runs/{run}/desired-state", token=otto, json={"state": "cancelled"}
        ).status_code
        == 403
    )
    assert (
        call(
            "POST", f"/api/runs/{run}/desired-state", token=otto, json={"state": "nope"}
        ).status_code
        == 422
    )

    body = {"changes": {"p99_limit_seconds": 0.075}, "reason": "backup peak"}
    assert call("POST", f"/api/runs/{run}/thresholds", token=otto, json=body).status_code == 403
    r = call("POST", f"/api/runs/{run}/thresholds", token=ada, json=body)
    assert r.status_code == 200
    assert r.json()["threshold_overrides"] == {"p99_limit_seconds": 0.075}
    bad = {"changes": {"p99_limit_seconds": 9}}
    assert call("POST", f"/api/runs/{run}/thresholds", token=ada, json=bad).status_code == 400

    [task] = call("GET", f"/api/runs/{run}/tasks", token=vera).json()
    assert task["state"] == "pending" and task["size_class"] == "small"
    r = call("POST", f"/api/tasks/{task['id']}/desired-state", token=otto, json={"state": "paused"})
    assert r.status_code == 200

    events = call("GET", f"/api/runs/{run}/events", token=vera).json()
    assert [(e["actor"], e["kind"]) for e in events] == [
        ("ada", "plan_created"),
        ("ada", "plan_approved"),
        ("otto", "desired_state"),
        ("ada", "thresholds"),
        ("otto", "desired_state"),
    ]

    gid = uuid.uuid4()
    repo.gates[gid] = model.Gate(gid, uuid.UUID(run), "pilot", "manual", None, "closed", None, None)
    assert call("GET", f"/api/runs/{run}/gates", token=vera).json()[0]["name"] == "pilot"
    assert call("POST", f"/api/gates/{gid}/approve", token=vera).status_code == 403
    assert call("POST", f"/api/gates/{gid}/approve", token=otto).status_code == 200
    assert call("POST", f"/api/gates/{gid}/approve", token=otto).status_code == 409

    assert call("GET", f"/api/clusters/{cluster}/health", token=vera).json() == []
    assert call("GET", f"/api/runs/{run}/edges", token=vera).json() == []
    r = call("GET", f"/api/runs/{run}/other-jobs", token=vera)
    # The run is running here, so the controller is waiting out the backup.
    assert r.json()["line"] == "Other jobs: backup running (new builds wait until it ends)"
    run_body = call("GET", f"/api/runs/{run}", token=vera).json()
    assert run_body["lanes"]["current"]["small"] == 4
    assert run_body["thresholds"]["cpu"] == {"hold": 0.8, "pause": 0.9}
    assert {"started_at", "finished_at"} <= set(task)


def test_unknown_ids_are_404_and_malformed_ids_422(setup):
    call, tokens, *_ = setup
    assert call("GET", f"/api/runs/{uuid.uuid4()}", token=tokens["vera"]).status_code == 404
    assert call("GET", "/api/runs/not-a-uuid", token=tokens["vera"]).status_code == 422


def test_a_planted_credential_never_appears_in_a_response_or_a_log(setup, caplog):
    call, tokens, repo, target, secret_ref = setup
    caplog.set_level(logging.DEBUG)
    ada = tokens["ada"]
    cluster = call(
        "POST", "/api/clusters", token=ada, json={"name": "prod", "secret_ref": secret_ref}
    ).json()["id"]
    call("POST", f"/api/clusters/{cluster}/preflight", token=ada, json={})
    run = call(
        "POST", "/api/runs", token=ada, json={"cluster_id": cluster, "name": "r", "database": "app"}
    ).json()["id"]
    call("GET", f"/api/runs/{run}", token=ada)
    call("GET", "/api/clusters", token=ada)
    # The target refuses the connection with the URL in its message, as libpq does.
    target.fail = True
    r = call("POST", f"/api/clusters/{cluster}/preflight", token=ada, json={})
    assert r.status_code == 502
    assert "OperationalError" in r.text
    r = call(
        "POST",
        "/api/runs",
        token=ada,
        json={"cluster_id": cluster, "name": "r2", "database": "app"},
    )
    assert r.status_code == 502
    # The other-jobs line answers a failed read with what went wrong, not an error.
    r = call("GET", f"/api/runs/{run}/other-jobs", token=ada)
    assert r.status_code == 200
    assert r.json()["problem"] == "unreachable"
    from fakes import PLANTED as planted

    assert "OperationalError" not in r.text and planted not in r.text
    # Registering the connection string itself as the ref is refused without echoing it.
    from fakes import PLANTED

    r = call("POST", "/api/clusters", token=ada, json={"name": "oops", "secret_ref": PLANTED})
    assert r.status_code == 400

    everything = "\n".join(call.bodies) + caplog.text + repr(repo.audit) + repr(repo.events)
    assert target.opened  # the secret was really used
    for secret in SECRETS:
        assert secret not in everything, secret


# --- the UI ---------------------------------------------------------------------------


def _ui(tmp_path):
    (tmp_path / "assets").mkdir(parents=True)
    (tmp_path / "index.html").write_text("<!doctype html><div id=root>JOBCONSOLE-UI</div>")
    (tmp_path / "assets" / "app.js").write_text("console.log('ui')")
    return tmp_path


def test_the_built_ui_is_served_beside_the_api(repo, tmp_path):
    client = TestClient(create_app(service.Console(repo), ui_dir=_ui(tmp_path)))
    r = client.get("/")
    assert r.status_code == 200 and "JOBCONSOLE-UI" in r.text
    assert client.get("/assets/app.js").text == "console.log('ui')"
    assert client.get("/api/healthz").json() == {"ok": True}
    r = client.get("/api/no-such-route")
    assert r.status_code == 404 and r.json() == {"detail": "Not Found"}


def test_the_ui_never_serves_files_outside_its_directory(repo, tmp_path):
    ui = _ui(tmp_path / "ui")
    (tmp_path / "secret.txt").write_text("example-password")
    client = TestClient(create_app(service.Console(repo), ui_dir=ui))
    for path in ("/../secret.txt", "/%2e%2e/secret.txt", "/assets/..%2f..%2fsecret.txt"):
        assert "example-password" not in client.get(path).text


def test_without_a_ui_directory_only_the_api_is_served(repo):
    client = TestClient(create_app(service.Console(repo)))
    assert client.get("/").status_code == 404
    assert client.get("/api/healthz").status_code == 200
