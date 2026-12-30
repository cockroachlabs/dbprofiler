"""The operator actions behind the API and the CLI: who may do what, what gets logged
with whose name, and what never leaves the service."""

from __future__ import annotations

import dataclasses
import logging
import uuid
from datetime import UTC, datetime, timedelta

import pytest
from fakes import PLANTED, FakeTarget, bad_report, good_report

from jobconsole import model, other_jobs, service
from jobconsole.model import NewTask
from jobconsole.processors.index_rebuild.planner import Plan
from jobconsole.service import Conflict, Denied, User

ADMIN = User("ada", "admin")
OPERATOR = User("otto", "operator")
VIEWER = User("vera", "viewer")


def _sizing():
    return {
        "size_class": "large",
        "work_bytes": 10,
        "est_seconds": 5,
        "reason": "r",
        "disk_bytes": 1,
        "backfill": True,
    }


def _plan(conn):
    return Plan(
        database="app",
        tasks=[
            NewTask(
                kind="index_rebuild",
                name="rebuild a on app.t",
                size_class="large",
                resource_keys=("table:1",),
                spec={"action": "rebuild_index", "sizing": _sizing()},
            ),
            NewTask(
                kind="index_rebuild",
                name="rebuild b on app.t",
                size_class="small",
                resource_keys=("table:1",),
                spec={"action": "rebuild_index", "sizing": _sizing()},
            ),
        ],
        warnings=["w1"],
        notes=["n1"],
    )


def _console(repo, target=None, report=None, plan=_plan):
    return service.Console(
        repo,
        target_connect=target or FakeTarget(),
        plan_fn=plan,
        preflight_fn=lambda conn, scope=None: report or good_report(),
        render_fn=lambda p: f"PLAN {len(p.tasks)} tasks\n",
    )


@pytest.fixture
def console(repo):
    return _console(repo)


@pytest.fixture
def cluster(console, planted_secret):
    return console.add_cluster(ADMIN, name="prod", secret_ref=planted_secret)


@pytest.fixture
def run_id(console, cluster):
    console.preflight(ADMIN, cluster)
    rid, _ = console.create_run(ADMIN, cluster, name="r1", database="app")
    return rid


# --- users and sessions ---------------------------------------------------------------


def test_a_user_logs_in_with_a_token_and_out_again(console):
    console.create_user(ADMIN, "otto", "example-password", "operator")
    token = console.login("otto", "example-password")
    assert token
    assert console.user_for_token(token) == User("otto", "operator")
    console.logout(token)
    assert console.user_for_token(token) is None


def test_a_wrong_password_or_unknown_user_gets_no_token(console):
    console.create_user(ADMIN, "otto", "example-password", "operator")
    assert console.login("otto", "example-password-wrong") is None
    assert console.login("nobody", "example-password") is None


def test_an_expired_session_is_refused(console, repo):
    console.create_user(ADMIN, "otto", "example-password", "operator")
    token = console.login("otto", "example-password")
    repo.clock += service.SESSION_SECONDS + 1
    assert console.user_for_token(token) is None


def test_only_an_admin_creates_users_and_the_password_is_never_logged(console, repo):
    with pytest.raises(Denied):
        console.create_user(OPERATOR, "x", "example-password", "viewer")
    console.create_user(ADMIN, "vera", "example-password", "viewer")
    assert repo.audit[-1] == {
        "actor": "ada",
        "action": "create_user",
        "target": "user:vera",
        "detail": {"role": "viewer"},
    }
    assert "example-password" not in repr(repo.audit) + repr(repo.users)


def test_an_unknown_role_is_refused(console):
    with pytest.raises(ValueError):
        console.create_user(ADMIN, "x", "example-password", "root")


# --- clusters and preflight -----------------------------------------------------------


def test_cluster_listings_never_carry_the_secret_ref(console, cluster):
    [c] = console.list_clusters(VIEWER)
    assert c["id"] == str(cluster)
    assert c["name"] == "prod"
    assert "conn_secret_ref" not in c and "JOBCONSOLE_TARGET" not in repr(c)


def test_registering_a_connection_string_as_the_ref_is_refused(console):
    with pytest.raises(ValueError) as e:
        console.add_cluster(ADMIN, name="oops", secret_ref=PLANTED)
    assert "example-password" not in str(e.value)


def test_preflight_connects_with_the_resolved_secret_and_stores_the_profile(repo, cluster):
    target = FakeTarget()
    console = _console(repo, target=target)
    report = console.preflight(ADMIN, cluster, database="app")
    assert report.ok
    assert target.opened == [(PLANTED, "app")]
    assert repo.clusters[cluster].profile["ok"] is True
    assert repo.audit[-1]["action"] == "preflight"
    assert repo.audit[-1]["detail"] == {"ok": True, "problems": [], "database": "app"}


def test_preflight_is_an_admins(console, cluster):
    with pytest.raises(Denied):
        console.preflight(OPERATOR, cluster)


def test_a_target_that_cannot_be_reached_says_so_without_the_driver_text(repo, cluster, caplog):
    console = _console(repo, target=FakeTarget(fail=True))
    caplog.set_level(logging.DEBUG)
    with pytest.raises(service.TargetUnavailable) as e:
        console.preflight(ADMIN, cluster)
    seen = str(e.value) + caplog.text + repr(repo.audit) + repr(repo.events)
    assert "OperationalError" in str(e.value)
    for secret in ("example-password", "example-user", "db.invalid"):
        assert secret not in seen


# --- runs -----------------------------------------------------------------------------


def test_creating_a_run_plans_it_and_leaves_it_waiting_for_approval(console, repo, cluster):
    rid, text = console.create_run(ADMIN, cluster, name="r1", database="app")
    assert text == "PLAN 2 tasks\n"
    run = repo.runs[rid]
    assert (run.state, run.policy) == ("planned", {"database": "app"})
    assert len(repo.list_run_tasks(rid)) == 2
    [event] = repo.list_events(rid)
    assert (event.actor, event.kind) == ("ada", "plan_created")
    assert event.detail["text"] == text
    assert event.detail["warnings"] == ["w1"] and event.detail["notes"] == ["n1"]
    assert console.plan(VIEWER, rid)["text"] == text


def test_only_an_admin_creates_a_run(console, cluster):
    with pytest.raises(Denied):
        console.create_run(OPERATOR, cluster, name="r", database="app")


def test_approval_needs_a_passing_preflight(repo, cluster):
    console = _console(repo, report=bad_report())
    console.preflight(ADMIN, cluster)
    rid, _ = console.create_run(ADMIN, cluster, name="r", database="app")
    with pytest.raises(Conflict) as e:
        console.approve_run(ADMIN, rid)
    assert "preflight" in str(e.value)
    assert repo.runs[rid].state == "planned"


def test_approval_needs_a_preflight_at_all(console, repo, cluster):
    rid, _ = console.create_run(ADMIN, cluster, name="r", database="app")
    with pytest.raises(Conflict):
        console.approve_run(ADMIN, rid)


def test_an_admin_approves_the_plan_once(console, repo, run_id):
    with pytest.raises(Denied):
        console.approve_run(OPERATOR, run_id)
    console.approve_run(ADMIN, run_id)
    assert repo.runs[run_id].state == "running"
    assert [e.kind for e in repo.list_events(run_id)][-1] == "plan_approved"
    with pytest.raises(Conflict):
        console.approve_run(ADMIN, run_id)


@pytest.mark.parametrize("state", ["held", "paused", "running"])
def test_an_operator_holds_pauses_and_resumes_a_run_and_says_why(console, repo, run_id, state):
    console.approve_run(ADMIN, run_id)
    console.set_run_desired(OPERATOR, run_id, state, reason="nightly batch")
    assert repo.runs[run_id].desired_state == state
    last = repo.list_events(run_id)[-1]
    assert (last.actor, last.kind) == ("otto", "desired_state")
    assert last.detail == {"state": state, "reason": "nightly batch"}
    assert repo.audit[-1]["actor"] == "otto"


def test_a_viewer_changes_nothing(console, repo, run_id):
    with pytest.raises(Denied):
        console.set_run_desired(VIEWER, run_id, "paused")
    task = repo.list_run_tasks(run_id)[0]
    with pytest.raises(Denied):
        console.set_task_desired(VIEWER, task.id, "paused")
    assert repo.runs[run_id].desired_state is None


def test_cancelling_a_run_or_task_is_an_admins(console, repo, run_id):
    task = repo.list_run_tasks(run_id)[0]
    with pytest.raises(Denied):
        console.set_run_desired(OPERATOR, run_id, "cancelled")
    with pytest.raises(Denied):
        console.set_task_desired(OPERATOR, task.id, "cancelled")
    console.set_task_desired(ADMIN, task.id, "cancelled")
    console.set_run_desired(ADMIN, run_id, "cancelled")
    assert repo.runs[run_id].desired_state == "cancelled"


def test_resuming_a_stopped_run_sets_it_running_and_logs_who_looked(console, repo, run_id):
    console.approve_run(ADMIN, run_id)
    repo.runs[run_id] = model.RunInfo(**{**repo.runs[run_id].__dict__, "state": "stopped"})
    console.set_run_desired(OPERATOR, run_id, "running", reason="held the hot table back")
    assert (repo.runs[run_id].state, repo.runs[run_id].desired_state) == ("running", "running")
    last = repo.list_events(run_id)[-1]
    assert (last.task_id, last.actor, last.kind) == (None, "otto", "run_resumed")
    assert last.detail == {"reason": "held the hot table back"}
    assert repo.audit[-1]["action"] == "resume_stopped_run"


@pytest.mark.parametrize("state", ["held", "paused"])
def test_a_stopped_run_stays_stopped_when_only_held_or_paused(console, repo, run_id, state):
    console.approve_run(ADMIN, run_id)
    repo.runs[run_id] = model.RunInfo(**{**repo.runs[run_id].__dict__, "state": "stopped"})
    console.set_run_desired(OPERATOR, run_id, state)
    assert repo.runs[run_id].state == "stopped"


def test_a_finished_run_takes_no_more_requests(console, repo, run_id):
    repo.runs[run_id] = model.RunInfo(**{**repo.runs[run_id].__dict__, "state": "finished"})
    with pytest.raises(Conflict):
        console.set_run_desired(OPERATOR, run_id, "paused")


def test_an_unknown_desired_state_is_refused(console, run_id):
    with pytest.raises(ValueError):
        console.set_run_desired(ADMIN, run_id, "exploded")


def test_task_desired_state_is_logged_on_the_run_with_the_task(console, repo, run_id):
    task = repo.list_run_tasks(run_id)[0]
    console.set_task_desired(OPERATOR, task.id, "paused", reason="hot table")
    assert repo.tasks[task.id].desired_state == "paused"
    last = repo.list_events(run_id)[-1]
    assert (last.task_id, last.actor, last.detail["state"]) == (task.id, "otto", "paused")


def test_a_run_summary_counts_tasks_by_state(console, run_id):
    summary = console.run(VIEWER, run_id)
    assert summary["state"] == "planned"
    assert summary["task_counts"] == {"pending": 2}
    assert summary["id"] == str(run_id)
    assert len(console.tasks(VIEWER, run_id)) == 2
    assert console.events(VIEWER, run_id)[0]["kind"] == "plan_created"


def test_unknown_ids_are_not_found(console):
    with pytest.raises(service.NotFound):
        console.run(VIEWER, uuid.uuid4())
    with pytest.raises(service.NotFound):
        console.set_task_desired(ADMIN, uuid.uuid4(), "paused")


# --- gates ----------------------------------------------------------------------------


def test_an_operator_opens_a_manual_gate_once(console, repo, run_id):
    gid = uuid.uuid4()
    repo.gates[gid] = model.Gate(gid, run_id, "after pilot", "manual", None, "closed", None, None)
    assert console.gates(VIEWER, run_id)[0]["state"] == "closed"
    with pytest.raises(Denied):
        console.approve_gate(VIEWER, gid)
    console.approve_gate(OPERATOR, gid)
    assert repo.gates[gid].state == "open" and repo.gates[gid].opened_by == "otto"
    assert repo.list_events(run_id)[-1].kind == "gate_opened"
    with pytest.raises(Conflict):
        console.approve_gate(OPERATOR, gid)


# --- what the UI reads ----------------------------------------------------------------


def test_tasks_carry_their_start_and_finish_times(console, repo, run_id):
    task = repo.list_run_tasks(run_id)[0]
    started = datetime(2026, 12, 22, 12, 0, tzinfo=UTC)
    repo.tasks[task.id] = dataclasses.replace(task, state="running", started_at=started)
    by_id = {t["id"]: t for t in console.tasks(VIEWER, run_id)}
    assert by_id[str(task.id)]["started_at"] == started.isoformat()
    assert by_id[str(task.id)]["finished_at"] is None


def test_edges_are_listed_by_task_id(console, repo, run_id):
    a, b = (t.id for t in repo.list_run_tasks(run_id))
    repo.edges.append((b, a))
    assert console.edges(VIEWER, run_id) == [{"task_id": str(b), "depends_on": str(a)}]
    with pytest.raises(service.NotFound):
        console.edges(VIEWER, uuid.uuid4())


def test_a_run_reports_lanes_replayed_from_its_events(console, repo, run_id):
    lanes = console.run(VIEWER, run_id)["lanes"]
    assert lanes["caps"] == {"huge": 1, "large": 2, "medium": 4, "small": 8}
    assert lanes["current"] == {"huge": 1, "large": 1, "medium": 2, "small": 4}
    repo.append_event(
        run_id, None, actor="controller", kind="lane_grown", detail={"lane": "small", "current": 5}
    )
    repo.append_event(
        run_id,
        None,
        actor="controller",
        kind="pause",
        detail={
            "reason": "r",
            "paused": [],
            "lanes": {"huge": 0, "large": 0, "medium": 1, "small": 2},
        },
    )
    repo.append_event(
        run_id, None, actor="controller", kind="lane_grown", detail={"lane": "medium", "current": 2}
    )
    assert console.run(VIEWER, run_id)["lanes"]["current"] == {
        "huge": 0,
        "large": 0,
        "medium": 2,
        "small": 2,
    }


def test_a_run_reports_the_hold_and_pause_lines(console, run_id):
    t = console.run(VIEWER, run_id)["thresholds"]
    assert t["cpu"] == {"hold": 0.80, "pause": 0.90}
    assert t["memory"] == {"hold": 0.80, "pause": 0.90}
    assert t["io"] == {"hold": 0.5, "pause": 1.0}
    assert t["disk_free_floor"] == 0.20
    assert t["p99_limit_seconds"] is None and t["p99_hold_share"] == 0.80


def test_a_run_reports_how_long_its_health_windows_last(console, run_id):
    # The UI's estimates count the windows a task holds; the controller's defaults:
    # short between a table's indexes, long after its last.
    run = console.run(VIEWER, run_id)
    assert run["health_window_seconds"] == 60.0
    assert run["final_health_window_seconds"] == 300.0


def _reading(jobs=(), changes=()):
    return other_jobs.Reading(list(jobs), list(changes))


def test_other_jobs_leave_out_the_runs_own_jobs_and_held_tables(repo, cluster):
    seen = []

    def read(conn):
        seen.append(conn)
        return _reading(
            jobs=[
                other_jobs.Job(1, "BACKUP", "running", None),
                other_jobs.Job(77, "CREATE STATS", "running", "x FROM app.public.t"),
            ],
            changes=[other_jobs.SchemaChange(1, "t"), other_jobs.SchemaChange(2, "users")],
        )

    console = _console(repo)
    console._other_jobs_fn = read
    console.preflight(ADMIN, cluster)
    rid, _ = console.create_run(ADMIN, cluster, name="r1", database="app")
    task = repo.list_run_tasks(rid)[0]
    repo.tasks[task.id] = dataclasses.replace(task, state="running", crdb_job_ids=(77,))
    result = console.other_jobs(VIEWER, rid)
    assert result["line"] == "Other jobs: backup running · schema change on users"
    assert len(seen) == 1


def test_other_jobs_are_read_at_most_every_15_seconds(repo, cluster):
    calls = []
    clock = [datetime(2026, 12, 22, 12, 0, tzinfo=UTC)]
    console = service.Console(
        repo,
        target_connect=FakeTarget(),
        plan_fn=_plan,
        preflight_fn=lambda conn, scope=None: good_report(),
        render_fn=lambda p: "",
        now=lambda: clock[0],
        other_jobs_fn=lambda conn: calls.append(1) or _reading(),
    )
    console.preflight(ADMIN, cluster)
    rid, _ = console.create_run(ADMIN, cluster, name="r1", database="app")
    console.other_jobs(VIEWER, rid)
    console.other_jobs(VIEWER, rid)
    assert len(calls) == 1
    clock[0] += timedelta(seconds=16)
    console.other_jobs(VIEWER, rid)
    assert len(calls) == 2


def test_other_jobs_on_an_unreachable_target_say_so_without_the_drivers_message(
    repo, cluster, caplog
):
    console = _console(repo, target=FakeTarget(fail=True))
    rid = repo.create_run(cluster, name="r1", kind="index_rebuild", policy={"database": "app"})
    with caplog.at_level(logging.DEBUG):
        result = console.other_jobs(VIEWER, rid)
    assert result["problem"] == "unreachable"
    assert result["line"].startswith("Other jobs: can't reach ")
    assert result["line"].endswith("right now; trying again in 15 s")
    assert result["last_seen"] is None
    for text in (str(result), caplog.text):
        assert PLANTED not in text and "example-password" not in text


def test_other_jobs_are_read_without_choosing_a_database(repo, cluster):
    # A run over every database has "*" as its database, which no connection may name.
    target = FakeTarget()
    console = _console(repo, target=target)
    console._other_jobs_fn = lambda conn: _reading()
    rid = repo.create_run(cluster, name="r1", kind="index_rebuild", policy={"database": "*"})
    assert console.other_jobs(VIEWER, rid)["line"] == "Other jobs: none"
    assert target.opened[-1][1] is None


def test_a_failed_read_keeps_the_last_good_line_with_its_time(repo, cluster):
    clock = [datetime(2026, 12, 22, 12, 0, tzinfo=UTC)]
    target = FakeTarget()
    console = service.Console(
        repo,
        target_connect=target,
        plan_fn=_plan,
        preflight_fn=lambda conn, scope=None: good_report(),
        render_fn=lambda p: "",
        now=lambda: clock[0],
        other_jobs_fn=lambda conn: _reading(
            jobs=[other_jobs.Job(5, "ROW LEVEL TTL", "running", None)]
        ),
    )
    rid = repo.create_run(cluster, name="r1", kind="index_rebuild", policy={"database": "app"})
    assert console.other_jobs(VIEWER, rid)["line"] == "Other jobs: row-level TTL running"
    target.fail = True
    clock[0] += timedelta(seconds=16)
    result = console.other_jobs(VIEWER, rid)
    assert result["problem"] == "unreachable"
    assert result["last_seen"] == {
        "line": "Other jobs: row-level TTL running",
        "checked_at": "2026-12-22T12:00:00+00:00",
    }


def test_a_missing_privilege_is_named_with_the_fix(repo, cluster):
    import psycopg

    def read(conn):
        raise psycopg.errors.InsufficientPrivilege("user x does not have VIEWJOB privilege")

    console = _console(repo)
    console._other_jobs_fn = read
    rid = repo.create_run(cluster, name="r1", kind="index_rebuild", policy={"database": "app"})
    result = console.other_jobs(VIEWER, rid)
    assert result["problem"] == "privilege"
    assert "needs the VIEWJOB privilege" in result["line"]
    assert "user x" not in result["line"]


def test_a_backup_says_the_run_waits_for_it_only_while_the_run_runs(repo, cluster):
    console = _console(repo)
    console._other_jobs_fn = lambda conn: _reading(
        jobs=[other_jobs.Job(1, "BACKUP", "running", None)]
    )
    rid = repo.create_run(cluster, name="r1", kind="index_rebuild", policy={"database": "app"})
    assert console.other_jobs(VIEWER, rid)["line"] == "Other jobs: backup running"
    repo.runs[rid] = dataclasses.replace(repo.runs[rid], state="running")
    console._other_jobs_cache.clear()
    assert console.other_jobs(VIEWER, rid)["line"] == (
        "Other jobs: backup running (new builds wait until it ends)"
    )


# --- thresholds changed while a run goes on -------------------------------------------


def test_an_admin_changes_thresholds_on_a_running_run_and_it_is_logged(console, repo, run_id):
    console.approve_run(ADMIN, run_id)
    console.set_run_thresholds(
        ADMIN, run_id, {"p99_limit_seconds": 0.075}, reason="no worse than the full backup"
    )
    console.set_run_thresholds(ADMIN, run_id, {"cpu_pause": 0.95})
    assert repo.runs[run_id].policy["thresholds"] == {"p99_limit_seconds": 0.075, "cpu_pause": 0.95}
    last = repo.list_events(run_id)[-2]
    assert (last.task_id, last.actor, last.kind) == (None, "ada", "thresholds")
    assert last.detail == {
        "changes": {"p99_limit_seconds": 0.075},
        "reason": "no worse than the full backup",
    }
    assert repo.audit[-1]["action"] == "set_run_thresholds"
    shown = console.run(ADMIN, run_id)
    assert shown["thresholds"]["p99_limit_seconds"] == 0.075
    assert shown["thresholds"]["cpu"]["pause"] == 0.95
    assert shown["threshold_overrides"] == {"p99_limit_seconds": 0.075, "cpu_pause": 0.95}


def test_none_takes_an_override_away(console, repo, run_id):
    console.set_run_thresholds(ADMIN, run_id, {"p99_limit_seconds": 0.075, "cpu_pause": 0.95})
    console.set_run_thresholds(ADMIN, run_id, {"p99_limit_seconds": None})
    assert repo.runs[run_id].policy["thresholds"] == {"cpu_pause": 0.95}


def test_other_policy_settings_are_kept(console, repo, run_id):
    before = dict(repo.runs[run_id].policy)
    console.set_run_thresholds(ADMIN, run_id, {"cpu_pause": 0.95})
    assert {k: v for k, v in repo.runs[run_id].policy.items() if k != "thresholds"} == before


def test_only_an_admin_changes_thresholds(console, repo, run_id):
    with pytest.raises(Denied):
        console.set_run_thresholds(OPERATOR, run_id, {"p99_limit_seconds": 0.075})
    assert "thresholds" not in repo.runs[run_id].policy


def test_thresholds_out_of_bounds_are_refused_and_nothing_is_saved(console, repo, run_id):
    with pytest.raises(ValueError, match="p99_limit_seconds must be between"):
        console.set_run_thresholds(ADMIN, run_id, {"p99_limit_seconds": 5})
    assert "thresholds" not in repo.runs[run_id].policy
    assert "thresholds" not in [e.kind for e in repo.list_events(run_id)]


def test_a_finished_run_takes_no_threshold_changes(console, repo, run_id):
    repo.runs[run_id] = model.RunInfo(**{**repo.runs[run_id].__dict__, "state": "finished"})
    with pytest.raises(Conflict):
        console.set_run_thresholds(ADMIN, run_id, {"cpu_pause": 0.95})


def test_a_run_reports_the_window_lanes_and_blackouts_its_controller_runs_with(
    console, repo, run_id
):
    assert console.run(VIEWER, run_id)["health_window_seconds"] == 60.0
    assert console.run(VIEWER, run_id)["blackouts"] == []
    repo.append_event(
        run_id,
        None,
        actor="controller",
        kind="controller_started",
        detail={
            "health_window_seconds": 15.0,
            "lanes": {
                "caps": {"huge": 1, "large": 2, "medium": 4, "small": 16},
                "current": {"huge": 1, "large": 2, "medium": 4, "small": 16},
            },
        },
    )
    now = datetime.now(UTC).timestamp()
    windows = [
        {"start": now - 7200, "end": now - 3600, "label": "full backup old"},
        {"start": now + 600, "end": now + 2400, "label": "full backup nightly"},
    ]
    repo.append_event(
        run_id, None, actor="controller", kind="blackouts", detail={"windows": windows}
    )
    run = console.run(VIEWER, run_id)
    assert run["health_window_seconds"] == 15.0
    # A controller from before the windows were split used one length for both.
    assert run["final_health_window_seconds"] == 15.0
    assert run["lanes"]["caps"]["small"] == 16
    assert run["lanes"]["current"]["small"] == 16
    assert [w["label"] for w in run["blackouts"]] == ["full backup nightly"]
