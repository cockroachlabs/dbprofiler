"""The HTTP API: the same operator actions as the CLI (jobconsole.service), for the UI.

Sign in with POST /api/session to get a bearer token; send it as
"Authorization: Bearer <token>" on every other route except /api/healthz. Roles are
checked in the service, so a route here never decides who may do what.

Error statuses: 400 a bad value, 401 not signed in, 403 the role does not allow it,
404 no such thing, 409 it does not fit the current state, 422 a malformed request,
502 the target cluster could not be reached (named by the driver's class only).

Given ui_dir, the built UI (jobconsole/ui, `npm run build`) is served from / beside the
API. Routes under /api always win over a file of the same name.
"""

# No "from __future__ import annotations" here: FastAPI reads route annotations at run
# time, and the Actor alias is local to create_app().
from datetime import datetime
from pathlib import Path
from typing import Annotated, Any, Literal
from uuid import UUID

from fastapi import Depends, FastAPI, HTTPException, Request, Response
from fastapi.responses import JSONResponse
from fastapi.security import HTTPAuthorizationCredentials, HTTPBearer
from fastapi.staticfiles import StaticFiles
from pydantic import BaseModel, Field

from jobconsole import VERSION, model
from jobconsole.service import Conflict, Console, Denied, NotFound, TargetUnavailable, User

RunDesired = Literal["running", "held", "paused", "cancelled"]
TaskDesired = Literal["running", "paused", "cancelled"]
Role = Literal["viewer", "operator", "admin"]

assert set(RunDesired.__args__) == set(model.RUN_DESIRED_STATES)  # type: ignore[attr-defined]  # noqa: S101
assert set(TaskDesired.__args__) == set(model.DESIRED_STATES)  # type: ignore[attr-defined]  # noqa: S101


class SignIn(BaseModel):
    name: str
    password: str


class NewUser(BaseModel):
    name: str = Field(min_length=1, max_length=63)
    password: str
    role: Role


class NewCluster(BaseModel):
    name: str = Field(min_length=1, max_length=63)
    secret_ref: str


class PreflightRequest(BaseModel):
    database: str | None = None


class NewRun(BaseModel):
    cluster_id: UUID
    name: str = Field(min_length=1, max_length=200)
    database: str = Field(min_length=1)


class RunDesiredState(BaseModel):
    state: RunDesired
    reason: str = Field(default="", max_length=500)


class RunThresholds(BaseModel):
    # Threshold name -> new value; null takes an override away. Bounds are checked by
    # the console (health.rules.TUNABLE), which answers 400 naming what it refused.
    changes: dict[str, float | None]
    reason: str = Field(default="", max_length=500)


class TaskDesiredState(BaseModel):
    state: TaskDesired
    reason: str = Field(default="", max_length=500)


def create_app(console: Console, ui_dir: Path | None = None) -> FastAPI:
    app = FastAPI(title="Job Console", version=VERSION)
    bearer = HTTPBearer(auto_error=False)

    def token_of(
        creds: Annotated[HTTPAuthorizationCredentials | None, Depends(bearer)],
    ) -> str:
        if creds is None:
            raise HTTPException(401, "sign in first", headers={"WWW-Authenticate": "Bearer"})
        return creds.credentials

    def current_user(token: Annotated[str, Depends(token_of)]) -> User:
        user = console.user_for_token(token)
        if user is None:
            raise HTTPException(401, "sign in first", headers={"WWW-Authenticate": "Bearer"})
        return user

    Actor = Annotated[User, Depends(current_user)]

    def _error(status: int) -> Any:
        def handle(request: Request, exc: Exception) -> JSONResponse:
            return JSONResponse({"detail": str(exc)}, status_code=status)

        return handle

    app.add_exception_handler(Denied, _error(403))
    app.add_exception_handler(NotFound, _error(404))
    app.add_exception_handler(Conflict, _error(409))
    app.add_exception_handler(TargetUnavailable, _error(502))
    app.add_exception_handler(ValueError, _error(400))

    # --- sign-in -----------------------------------------------------------------------

    @app.get("/api/healthz")
    def healthz() -> dict[str, bool]:
        return {"ok": True}

    @app.post("/api/session")
    def sign_in(body: SignIn) -> dict[str, Any]:
        token = console.login(body.name, body.password)
        if token is None:
            raise HTTPException(401, "wrong name or password")
        user = console.user_for_token(token)
        return {"token": token, "user": {"name": user.name, "role": user.role} if user else None}

    @app.delete("/api/session", status_code=204)
    def sign_out(token: Annotated[str, Depends(token_of)]) -> Response:
        console.logout(token)
        return Response(status_code=204)

    @app.get("/api/me")
    def me(actor: Actor) -> dict[str, str]:
        return {"name": actor.name, "role": actor.role}

    # --- users -------------------------------------------------------------------------

    @app.get("/api/users")
    def users(actor: Actor) -> list[dict[str, str]]:
        return console.list_users(actor)

    @app.post("/api/users", status_code=201)
    def add_user(actor: Actor, body: NewUser) -> dict[str, str]:
        console.create_user(actor, body.name, body.password, body.role)
        return {"name": body.name, "role": body.role}

    # --- clusters ----------------------------------------------------------------------

    @app.get("/api/clusters")
    def clusters(actor: Actor) -> list[dict[str, Any]]:
        return console.list_clusters(actor)

    @app.post("/api/clusters", status_code=201)
    def add_cluster(actor: Actor, body: NewCluster) -> dict[str, Any]:
        cluster_id = console.add_cluster(actor, name=body.name, secret_ref=body.secret_ref)
        return console.cluster(actor, cluster_id)

    @app.get("/api/clusters/{cluster_id}")
    def cluster(actor: Actor, cluster_id: UUID) -> dict[str, Any]:
        return console.cluster(actor, cluster_id)

    @app.post("/api/clusters/{cluster_id}/preflight")
    def run_preflight(actor: Actor, cluster_id: UUID, body: PreflightRequest) -> dict[str, Any]:
        from jobconsole import preflight

        report = console.preflight(actor, cluster_id, body.database)
        return {
            "ok": report.ok,
            "checks": [
                {"name": c.name, "status": c.status, "detail": c.detail, "fixes": list(c.fixes)}
                for c in report.checks
            ],
            "fixes": report.fixes,
            "profile": report.profile,
            "text": preflight.render(report),
        }

    @app.get("/api/clusters/{cluster_id}/health")
    def health(
        actor: Actor, cluster_id: UUID, since: datetime | None = None
    ) -> list[dict[str, Any]]:
        return console.health(actor, cluster_id, since)

    # --- runs and tasks ----------------------------------------------------------------

    @app.get("/api/runs")
    def runs(actor: Actor, cluster_id: UUID | None = None) -> list[dict[str, Any]]:
        return console.runs(actor, cluster_id)

    @app.post("/api/runs", status_code=201)
    def create_run(actor: Actor, body: NewRun) -> dict[str, Any]:
        run_id, text = console.create_run(
            actor, body.cluster_id, name=body.name, database=body.database
        )
        return console.run(actor, run_id) | {"plan": text}

    @app.get("/api/runs/{run_id}")
    def run(actor: Actor, run_id: UUID) -> dict[str, Any]:
        return console.run(actor, run_id)

    @app.get("/api/runs/{run_id}/plan")
    def plan(actor: Actor, run_id: UUID) -> dict[str, Any]:
        return console.plan(actor, run_id)

    @app.post("/api/runs/{run_id}/approve")
    def approve(actor: Actor, run_id: UUID) -> dict[str, Any]:
        console.approve_run(actor, run_id)
        return console.run(actor, run_id)

    @app.post("/api/runs/{run_id}/desired-state")
    def run_desired(actor: Actor, run_id: UUID, body: RunDesiredState) -> dict[str, Any]:
        console.set_run_desired(actor, run_id, body.state, body.reason)
        return console.run(actor, run_id)

    @app.post("/api/runs/{run_id}/thresholds")
    def run_thresholds(actor: Actor, run_id: UUID, body: RunThresholds) -> dict[str, Any]:
        console.set_run_thresholds(actor, run_id, body.changes, body.reason)
        return console.run(actor, run_id)

    @app.get("/api/runs/{run_id}/tasks")
    def tasks(actor: Actor, run_id: UUID) -> list[dict[str, Any]]:
        return console.tasks(actor, run_id)

    @app.post("/api/tasks/{task_id}/desired-state")
    def task_desired(actor: Actor, task_id: UUID, body: TaskDesiredState) -> dict[str, str]:
        console.set_task_desired(actor, task_id, body.state, body.reason)
        return {"id": str(task_id), "desired_state": body.state}

    @app.get("/api/runs/{run_id}/edges")
    def edges(actor: Actor, run_id: UUID) -> list[dict[str, str]]:
        return console.edges(actor, run_id)

    @app.get("/api/runs/{run_id}/other-jobs")
    def other_jobs(actor: Actor, run_id: UUID) -> dict[str, Any]:
        return console.other_jobs(actor, run_id)

    @app.get("/api/runs/{run_id}/events")
    def events(actor: Actor, run_id: UUID) -> list[dict[str, Any]]:
        return console.events(actor, run_id)

    # --- gates -------------------------------------------------------------------------

    @app.get("/api/runs/{run_id}/gates")
    def gates(actor: Actor, run_id: UUID) -> list[dict[str, Any]]:
        return console.gates(actor, run_id)

    @app.post("/api/gates/{gate_id}/approve")
    def approve_gate(actor: Actor, gate_id: UUID) -> dict[str, str]:
        console.approve_gate(actor, gate_id)
        return {"id": str(gate_id), "state": "open"}

    # --- the UI ------------------------------------------------------------------------

    @app.api_route("/api/{rest:path}", methods=["GET", "POST", "PUT", "PATCH", "DELETE"])
    def no_such_route(rest: str) -> JSONResponse:
        # Keeps a mistyped API path a JSON 404 rather than a UI file lookup.
        return JSONResponse({"detail": "Not Found"}, status_code=404)

    if ui_dir is not None:
        app.mount("/", StaticFiles(directory=ui_dir, html=True), name="ui")

    return app
