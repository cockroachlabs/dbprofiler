"""The command line: thin wrappers over jobconsole.service, the same actions the API
offers.

    jobconsole init                                 create or upgrade the control tables
    jobconsole user add NAME --role ROLE            asks for the password twice
    jobconsole cluster add NAME --secret REF        REF is env:JOBCONSOLE_<NAME> or file:/path
    jobconsole cluster list
    jobconsole preflight CLUSTER [--database DB]    exit code 1 when a check fails
    jobconsole plan CLUSTER --database DB --name N  the dry run: stores a planned run
    jobconsole approve RUN                          approve the dry-run plan
    jobconsole run RUN                              run the controller for RUN until it ends
    jobconsole pause RUN [--hold] [--reason TEXT]
    jobconsole resume RUN
    jobconsole cancel RUN
    jobconsole status [RUN]
    jobconsole serve [--host H] [--port P]          the API (and later the UI)

The control database's connection string comes only from the JOBCONSOLE_CONTROL_URL
environment variable, never from the command line, where other users of the host can
read it. Whoever can reach the control database acts as an admin, recorded in the audit
log as cli:<operating-system user>.
"""

from __future__ import annotations

import argparse
import getpass
import os
import sys
from collections.abc import Callable, Sequence
from pathlib import Path
from typing import TextIO
from uuid import UUID

import psycopg

from jobconsole import preflight
from jobconsole.control import store
from jobconsole.service import (
    Conflict,
    Console,
    Denied,
    NotFound,
    StoreRepo,
    TargetUnavailable,
    User,
    build_controller,
)

CONTROL_URL_ENV = "JOBCONSOLE_CONTROL_URL"


def _connector(url: str) -> Callable[[], psycopg.Connection]:
    return lambda: psycopg.connect(url, autocommit=True)


def _default_console(url: str) -> Console:
    return Console(StoreRepo(_connector(url)))


def _default_apply_schema(url: str) -> None:
    with psycopg.connect(url, autocommit=True) as conn:
        store.apply_schema(conn)


def _parser() -> argparse.ArgumentParser:
    p = argparse.ArgumentParser(
        prog="jobconsole",
        description="Load-aware index rebuilds on CockroachDB. "
        f"Reads the control database URL from {CONTROL_URL_ENV}.",
    )
    sub = p.add_subparsers(dest="command", required=True)
    sub.add_parser("init", help="make the control tables ready (new or upgraded)")

    user = sub.add_parser("user").add_subparsers(dest="user_command", required=True)
    add = user.add_parser("add", help="add a local user; asks for the password")
    add.add_argument("name")
    add.add_argument("--role", required=True, choices=("viewer", "operator", "admin"))

    cluster = sub.add_parser("cluster").add_subparsers(dest="cluster_command", required=True)
    cadd = cluster.add_parser("add", help="register a cluster by its secret reference")
    cadd.add_argument("name")
    cadd.add_argument("--secret", required=True, help="env:JOBCONSOLE_<NAME> or file:/path")
    cluster.add_parser("list")

    pf = sub.add_parser("preflight", help="check a cluster and record its profile")
    pf.add_argument("cluster")
    pf.add_argument("--database")

    plan = sub.add_parser("plan", help="plan a rebuild of one database (the dry run)")
    plan.add_argument("cluster")
    plan.add_argument("--database", required=True)
    plan.add_argument("--name", required=True)

    for name, text in (
        ("approve", "approve a run's dry-run plan"),
        ("run", "run the controller for a run until it ends"),
        ("resume", "let a held, paused or stopped run go on"),
        ("cancel", "end a run for good"),
    ):
        cmd = sub.add_parser(name, help=text)
        cmd.add_argument("run", type=UUID)
        if name in ("resume", "cancel"):
            cmd.add_argument("--reason", default="")
    pause = sub.add_parser("pause", help="ask a run to pause; with --hold, to start nothing new")
    pause.add_argument("run", type=UUID)
    pause.add_argument("--hold", action="store_true")
    pause.add_argument("--reason", default="")

    th = sub.add_parser(
        "thresholds", help="list a run's threshold overrides, or change them while it runs"
    )
    th.add_argument("run", type=UUID)
    th.add_argument(
        "--set",
        nargs="+",
        default=[],
        metavar="NAME=VALUE",
        help="e.g. p99_limit_ms=75 cpu_pause=0.95 (p99_limit_ms is p99_limit_seconds in ms)",
    )
    th.add_argument("--reset", nargs="+", default=[], metavar="NAME")
    th.add_argument("--reason", default="")

    status = sub.add_parser("status", help="list runs, or show one")
    status.add_argument("run", type=UUID, nargs="?")

    serve = sub.add_parser("serve", help="serve the API, and the UI with --ui-dir")
    serve.add_argument("--host", default="127.0.0.1")
    serve.add_argument("--port", type=int, default=8080)
    serve.add_argument("--ui-dir", type=Path, help="the built UI (jobconsole/ui/dist)")
    return p


def _print_status(console: Console, actor: User, run_id: UUID | None, out: TextIO) -> None:
    if run_id is None:
        runs = console.runs(actor)
        if not runs:
            print("No runs.", file=out)
        for r in runs:
            print(
                f"{r['id']}  {r['state']:<9}  {r['desired_state'] or '-':<9}  {r['name']}", file=out
            )
        return
    r = console.run(actor, run_id)
    print(f"Run {r['name']} ({r['id']}) on {r['cluster_name']}", file=out)
    desired, health = r["desired_state"] or "-", r["health_level"] or "-"
    print(f"  state {r['state']}, desired {desired}, health {health}", file=out)
    counts = ", ".join(f"{state} {n}" for state, n in sorted(r["task_counts"].items()))
    print(f"  tasks: {counts or 'none'}", file=out)
    for e in console.events(actor, run_id)[-10:]:
        detail = e["detail"].get("reason") or e["detail"].get("state") or ""
        print(f"  {e['ts']}  {e['actor']:<12}  {e['kind']}  {detail}", file=out)


def _threshold_changes(sets: list[str], resets: list[str]) -> dict[str, float | None]:
    """NAME=VALUE pairs and names to reset, as the console's changes. p99_limit_ms is
    the one name given in milliseconds, for people; the console keeps seconds."""
    changes: dict[str, float | None] = {}
    for item in sets:
        name, sep, value = item.partition("=")
        if not sep:
            raise ValueError(f"expected NAME=VALUE, got {item!r}")
        try:
            number = float(value)
        except ValueError:
            raise ValueError(f"{name} must be a number") from None
        if name == "p99_limit_ms":
            name, number = "p99_limit_seconds", number / 1000
        changes[name] = number
    for name in resets:
        changes["p99_limit_seconds" if name == "p99_limit_ms" else name] = None
    return changes


def main(
    argv: Sequence[str] | None = None,
    *,
    console_factory: Callable[[str], Console] = _default_console,
    apply_schema: Callable[[str], None] = _default_apply_schema,
    ask_password: Callable[[str], str] = getpass.getpass,
    out: TextIO = sys.stdout,
    err: TextIO = sys.stderr,
) -> int:
    args = _parser().parse_args(argv)
    url = os.environ.get(CONTROL_URL_ENV, "")
    if not url:
        print(f"error: set {CONTROL_URL_ENV} to the control database's connection string", file=err)
        return 2
    actor = User(f"cli:{getpass.getuser()}", "admin")
    try:
        return _dispatch(args, url, actor, console_factory, apply_schema, ask_password, out, err)
    except (Denied, NotFound, Conflict, TargetUnavailable, ValueError) as e:
        print(f"error: {e}", file=err)
        return 1
    except psycopg.Error as e:
        # The control database's own message can name its host; the class is enough.
        print(f"error: control database: {type(e).__name__}", file=err)
        return 1


def _dispatch(
    args: argparse.Namespace,
    url: str,
    actor: User,
    console_factory: Callable[[str], Console],
    apply_schema: Callable[[str], None],
    ask_password: Callable[[str], str],
    out: TextIO,
    err: TextIO,
) -> int:
    if args.command == "init":
        apply_schema(url)
        print("Control tables are up to date.", file=out)
        return 0
    if args.command == "serve":
        import uvicorn

        from jobconsole.api.app import create_app

        app = create_app(console_factory(url), ui_dir=args.ui_dir)
        uvicorn.run(app, host=args.host, port=args.port)
        return 0
    if args.command == "run":
        controller = build_controller(_connector(url), args.run)
        status = controller.run()
        print(f"Run {args.run} ended: {status}", file=out)
        return 0 if status in ("finished", "cancelled") else 1

    console = console_factory(url)
    match args.command:
        case "user":
            password = ask_password(f"Password for {args.name}: ")
            if ask_password("Again: ") != password:
                print("error: the passwords do not match", file=err)
                return 1
            console.create_user(actor, args.name, password, args.role)
            print(f"Added {args.name} ({args.role}).", file=out)
        case "cluster" if args.cluster_command == "add":
            cluster_id = console.add_cluster(actor, name=args.name, secret_ref=args.secret)
            print(f"Added cluster {args.name} ({cluster_id}). Run preflight next.", file=out)
        case "cluster":
            for c in console.list_clusters(actor):
                ok = c["profile"].get("ok")
                checked = "not checked" if ok is None else ("ready" if ok else "problems")
                print(f"{c['id']}  {c['name']}  preflight: {checked}", file=out)
        case "preflight":
            cluster_id = console.cluster_id(actor, args.cluster)
            report = console.preflight(actor, cluster_id, args.database)
            out.write(preflight.render(report))
            return 0 if report.ok else 1
        case "plan":
            cluster_id = console.cluster_id(actor, args.cluster)
            run_id, text = console.create_run(
                actor, cluster_id, name=args.name, database=args.database
            )
            out.write(text)
            print(f"\nPlanned run {run_id}. Approve it with: jobconsole approve {run_id}", file=out)
        case "approve":
            console.approve_run(actor, args.run)
            print(f"Approved {args.run}. Start it with: jobconsole run {args.run}", file=out)
        case "pause":
            state = "held" if args.hold else "paused"
            console.set_run_desired(actor, args.run, state, args.reason)
            print(f"Asked run {args.run} to be {state}.", file=out)
        case "resume":
            console.set_run_desired(actor, args.run, "running", args.reason)
            print(f"Asked run {args.run} to resume.", file=out)
        case "cancel":
            console.set_run_desired(actor, args.run, "cancelled", args.reason)
            print(f"Asked run {args.run} to cancel.", file=out)
        case "thresholds":
            changes = _threshold_changes(args.set, args.reset)
            if changes:
                console.set_run_thresholds(actor, args.run, changes, args.reason)
            overrides = console.run(actor, args.run)["threshold_overrides"]
            print(
                f"Threshold overrides on run {args.run} (its controller applies them live):",
                file=out,
            )
            for name, value in sorted(overrides.items()):
                print(f"  {name} = {value:g}", file=out)
            if not overrides:
                print("  none: the defaults apply", file=out)
        case "status":
            _print_status(console, actor, args.run, out)
    return 0


if __name__ == "__main__":  # pragma: no cover
    sys.exit(main())
