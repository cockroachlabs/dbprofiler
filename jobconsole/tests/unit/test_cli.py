"""The command line: thin wrappers over the same service the API uses."""

from __future__ import annotations

import io

import pytest
from fakes import PLANTED, FakeTarget, bad_report, good_report

from jobconsole import cli, service
from jobconsole.model import NewTask
from jobconsole.processors.index_rebuild.planner import Plan

SECRETS = ("example-password", "example-user", "db.invalid")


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


class Rig:
    def __init__(self, repo, monkeypatch, report=None, target=None):
        monkeypatch.setenv(cli.CONTROL_URL_ENV, "postgresql://example-user@db.invalid/example-db")
        monkeypatch.setattr(cli.getpass, "getuser", lambda: "dba")
        self.repo = repo
        self.target = target or FakeTarget()
        self.report = report or good_report()
        self.passwords: list[str] = []
        self.schema_applied = 0

    def console(self, url):
        return service.Console(
            self.repo,
            target_connect=self.target,
            plan_fn=_plan,
            preflight_fn=lambda conn, scope=None: self.report,
            render_fn=lambda p: "PLAN TEXT\n",
        )

    def apply_schema(self, url):
        self.schema_applied += 1

    def __call__(self, *argv):
        out, err = io.StringIO(), io.StringIO()
        code = cli.main(
            list(argv),
            console_factory=self.console,
            apply_schema=self.apply_schema,
            ask_password=lambda prompt: self.passwords.pop(0),
            out=out,
            err=err,
        )
        return code, out.getvalue(), err.getvalue()


@pytest.fixture
def rig(repo, monkeypatch, planted_secret):
    return Rig(repo, monkeypatch)


def test_the_control_url_comes_only_from_the_environment(repo, monkeypatch):
    rig = Rig(repo, monkeypatch)
    monkeypatch.delenv(cli.CONTROL_URL_ENV)
    code, out, err = rig("status")
    assert code == 2
    assert cli.CONTROL_URL_ENV in err
    with pytest.raises(SystemExit):
        rig("--control-url", PLANTED, "status")


def test_init_applies_the_schema(rig):
    assert rig("init")[0] == 0
    assert rig.schema_applied == 1


def test_user_add_asks_for_the_password_twice(rig):
    rig.passwords = ["example-password", "example-password"]
    code, out, _ = rig("user", "add", "ada", "--role", "admin")
    assert code == 0
    assert rig.repo.users["ada"][1] == "admin"
    assert rig.repo.audit[-1]["actor"] == "cli:dba"
    rig.passwords = ["example-password", "example-password-other"]
    code, _, err = rig("user", "add", "bob", "--role", "viewer")
    assert code == 1 and "match" in err
    assert "bob" not in rig.repo.users


def test_cluster_add_and_list_never_print_the_ref(rig, planted_secret):
    code, out, _ = rig("cluster", "add", "prod", "--secret", planted_secret)
    assert code == 0
    code, out, _ = rig("cluster", "list")
    assert "prod" in out and "JOBCONSOLE_TARGET" not in out


def test_preflight_prints_the_report_and_its_exit_code_says_whether_it_passed(
    repo, monkeypatch, planted_secret
):
    good = Rig(repo, monkeypatch)
    good("cluster", "add", "prod", "--secret", planted_secret)
    code, out, _ = good("preflight", "prod", "--database", "app")
    assert code == 0 and "ready" in out
    bad = Rig(repo, monkeypatch, report=bad_report())
    code, out, _ = bad("preflight", "prod")
    assert code == 1
    assert "GRANT SYSTEM VIEWJOB TO jobconsole_ctl;" in out


def test_plan_approve_pause_resume_cancel_and_status(rig, planted_secret):
    rig("cluster", "add", "prod", "--secret", planted_secret)
    rig("preflight", "prod")
    code, out, _ = rig("plan", "prod", "--database", "app", "--name", "nightly")
    assert code == 0 and "PLAN TEXT" in out
    [run_id] = rig.repo.runs
    assert str(run_id) in out

    assert rig("approve", str(run_id))[0] == 0
    assert rig.repo.runs[run_id].state == "running"
    assert rig("pause", str(run_id), "--hold", "--reason", "batch")[0] == 0
    assert rig.repo.runs[run_id].desired_state == "held"
    assert rig("pause", str(run_id))[0] == 0
    assert rig.repo.runs[run_id].desired_state == "paused"
    assert rig("resume", str(run_id))[0] == 0
    assert rig.repo.runs[run_id].desired_state == "running"

    code, out, _ = rig("status", str(run_id))
    assert code == 0
    assert "running" in out and "pending 1" in out
    code, out, _ = rig("status")
    assert "nightly" in out

    assert rig("cancel", str(run_id))[0] == 0
    assert rig.repo.runs[run_id].desired_state == "cancelled"
    assert {e.actor for e in rig.repo.events} == {"cli:dba"}


def test_thresholds_are_changed_and_shown_from_the_command_line(rig, planted_secret):
    rig("cluster", "add", "prod", "--secret", planted_secret)
    rig("preflight", "prod")
    rig("plan", "prod", "--database", "app", "--name", "nightly")
    [run_id] = rig.repo.runs
    code, out, _ = rig(
        "thresholds",
        str(run_id),
        "--set",
        "p99_limit_ms=75",
        "cpu_pause=0.95",
        "--reason",
        "no worse than the full backup",
    )
    assert code == 0
    assert rig.repo.runs[run_id].policy["thresholds"] == {
        "p99_limit_seconds": 0.075,
        "cpu_pause": 0.95,
    }
    assert "p99_limit_seconds = 0.075" in out
    assert rig("thresholds", str(run_id), "--reset", "cpu_pause")[0] == 0
    assert rig.repo.runs[run_id].policy["thresholds"] == {"p99_limit_seconds": 0.075}
    code, out, _ = rig("thresholds", str(run_id))
    assert code == 0 and "p99_limit_seconds = 0.075" in out
    code, _, err = rig("thresholds", str(run_id), "--set", "p99_limit_ms=900")
    assert code == 1 and "must be between" in err


def test_errors_are_one_line_without_a_traceback(rig):
    code, out, err = rig("approve", "00000000-0000-0000-0000-000000000000")
    assert code == 1
    assert "not found" in err.lower()
    assert "Traceback" not in err


def test_an_unreachable_target_prints_no_credential(repo, monkeypatch, planted_secret):
    rig = Rig(repo, monkeypatch, target=FakeTarget(fail=True))
    rig("cluster", "add", "prod", "--secret", planted_secret)
    code, out, err = rig("preflight", "prod")
    assert code == 1
    assert "OperationalError" in err
    for secret in SECRETS:
        assert secret not in out + err


def test_serve_hands_the_ui_directory_to_the_app(rig, monkeypatch, tmp_path):
    import uvicorn
    from fastapi.testclient import TestClient

    (tmp_path / "index.html").write_text("JOBCONSOLE-UI")
    served = {}
    monkeypatch.setattr(uvicorn, "run", lambda app, **kw: served.update(app=app, **kw))
    code, _, _ = rig("serve", "--ui-dir", str(tmp_path), "--port", "9000")
    assert code == 0
    assert served["port"] == 9000
    assert "JOBCONSOLE-UI" in TestClient(served["app"]).get("/").text
