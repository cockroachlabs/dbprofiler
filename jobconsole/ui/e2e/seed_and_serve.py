"""Seed a disposable control database and serve the API with the built UI, for the
Playwright smoke test (see playwright.config.ts).

Needs JOBCONSOLE_TEST_URL (a local, disposable CockroachDB; never commit one) and a
built UI in ../dist. Creates a uniquely named database, seeds two runs (one running
with a task per table, events, a gate and health samples; one waiting for its dry-run
approval), serves on 127.0.0.1:$JOBCONSOLE_E2E_PORT, and drops the database on exit.

The other-jobs line reads the same local cluster as its "target" (the seeded database
stands in for the run's database), through a secret reference to an environment
variable set here, so the URL is never stored.

Test code: the seeding writes rows directly where the control store has no function to
back-date them.
"""

from __future__ import annotations

import math
import os
import signal
import sys
import uuid
from datetime import UTC, datetime, timedelta
from pathlib import Path

import psycopg
import uvicorn
from psycopg.types.json import Jsonb

from jobconsole import auth, model
from jobconsole.api.app import create_app
from jobconsole.control import store
from jobconsole.service import Console, StoreRepo

URL = os.environ["JOBCONSOLE_TEST_URL"]
PORT = int(os.environ.get("JOBCONSOLE_E2E_PORT", "8765"))
UI = Path(__file__).resolve().parent.parent / "dist"
PASSWORD = "example-password"
DB = f"jobconsole_e2e_{uuid.uuid4().hex[:10]}"


def _sizing(size, est, disk=0):
    return {
        "size_class": size,
        "work_bytes": disk,
        "est_seconds": est,
        "reason": "seeded",
        "disk_bytes": disk,
        "backfill": disk > 0,
    }


def _task(table, size, indexes, *, table_id, turn_off=False):
    """A table task: `indexes` is a list of (name, est seconds, disk bytes)."""
    entries = [
        {
            "index": {"name": name, "visibility": 1.0},
            "copy_name": f"{name}__rb",
            "old_name": f"{name}__rb_old",
            "sizing": _sizing(size, est, int(disk)),
        }
        for name, est, disk in indexes
    ]
    count = len(entries)
    return model.NewTask(
        kind="index_rebuild",
        name=f"rebuild {count} {'index' if count == 1 else 'indexes'} on {table}",
        size_class=size,
        resource_keys=(f"table:{table_id}",),
        spec={
            "action": "rebuild_table",
            "table": table,
            "indexes": entries,
            "auto_stats": {"turn_off": turn_off, "restore": "reset" if turn_off else None},
            "sizing": _sizing(
                size, sum(e for _, e, _ in indexes), int(max(d for _, _, d in indexes))
            ),
        },
    )


def seed(conn: psycopg.Connection) -> None:
    store.apply_schema(conn)
    for name, role in (("ada", "admin"), ("otto", "operator"), ("vera", "viewer")):
        store.create_user(conn, name, auth.hash_password(PASSWORD), role)
    os.environ["JOBCONSOLE_TARGET_E2E"] = URL
    cluster = store.create_cluster(conn, name="local", conn_secret_ref="env:JOBCONSOLE_TARGET_E2E")
    store.set_cluster_profile(conn, cluster, {"ok": True, "database": DB, "problems": []})
    store.set_cluster_health(conn, cluster, "hold")
    now = datetime.now(UTC)
    ago = lambda minutes: now - timedelta(minutes=minutes)  # noqa: E731

    run = store.create_run(
        conn, cluster, name="rebuild app", kind="index_rebuild", policy={"database": DB}
    )
    store.approve_run(conn, run)
    # One task per table, in the lane of its largest index. Each row: table, lane,
    # indexes (name, est seconds, disk bytes), turn auto stats off, state, current step,
    # started and finished (minutes ago).
    tables = [
        (
            "app.public.orders",
            "huge",
            [
                ("orders_created_idx", 1500, 9e10),
                ("orders_status_idx", 1800, 3e10),
                ("orders_total_idx", 900, 1e10),
            ],
            True,
            "running",
            "2:create_copy",
            50,
            None,
        ),
        (
            "app.public.items",
            "large",
            [("items_sku_idx", 1200, 2e10), ("items_price_idx", 300, 3e9)],
            False,
            "paused",
            "1:create_copy",
            10,
            None,
        ),
        (
            "app.public.carts",
            "medium",
            [("carts_user_idx", 400, 4e9), ("carts_created_idx", 600, 6e9)],
            False,
            "running",
            "2:create_copy",
            30,
            None,
        ),
        (
            "app.public.users",
            "medium",
            [("users_email_idx", 500, 5e9), ("users_name_idx", 300, 3e9)],
            True,
            "failed",
            "1:create_copy",
            22,
            18,
        ),
        (
            "app.public.sessions",
            "medium",
            [("sessions_user_idx", 400, 4e9)],
            False,
            "succeeded",
            "1:drop_old",
            40,
            33,
        ),
        (
            "app.public.accounts",
            "large",
            [("accounts_owner_idx", 900, 1e10)],
            False,
            "ready",
            None,
            None,
            None,
        ),
    ]
    for i in range(10):
        start = 48 - i * 4
        state = "succeeded" if i < 8 else "running"
        tables.append(
            (
                f"app.public.t{i}",
                "small",
                [(f"small_{i}_idx", 120, 1e8)],
                False,
                state,
                "1:drop_old" if state == "succeeded" else "1:create_copy",
                start,
                start - 2 if state == "succeeded" else None,
            )
        )
    tables.append(
        (
            "app.public.t10",
            "small",
            [("small_10_idx", 120, 1e8)],
            False,
            "pending",
            None,
            None,
            None,
        )
    )
    ids = store.add_tasks(
        conn,
        run,
        [
            _task(table, size, indexes, table_id=n + 1, turn_off=off)
            for n, (table, size, indexes, off, *_rest) in enumerate(tables)
        ],
    )
    by_table = dict(zip([t[0] for t in tables], ids, strict=True))
    for (_t, _s, _i, _o, state, step, start, end), tid in zip(tables, ids, strict=True):
        conn.execute(
            "UPDATE tasks SET state = %s, started_at = %s, finished_at = %s, "
            "current_step = %s, last_error = %s WHERE id = %s",
            (
                state,
                ago(start) if start is not None else None,
                ago(end) if end is not None else None,
                step,
                "StepError" if state == "failed" else None,
                tid,
            ),
        )
    store.add_gate(conn, run, "after the orders table", [by_table["app.public.accounts"]])

    def event(minutes, actor, kind, detail, task=None):
        conn.execute(
            "INSERT INTO events (run_id, task_id, ts, actor, kind, detail) "
            "VALUES (%s, %s, %s, %s, %s, %s)",
            (run, by_table.get(task) if task else None, ago(minutes), actor, kind, Jsonb(detail)),
        )

    event(
        55,
        "ada",
        "plan_created",
        {"text": "PLAN", "tasks": len(tables), "warnings": [], "notes": []},
    )
    event(51, "ada", "plan_approved", {})
    event(51, "controller", "health", {"level": "green", "reason": "Healthy"})
    event(
        50,
        "controller",
        "admitted",
        {"size_class": "huge", "first_step": "stats_off"},
        "app.public.orders",
    )
    # Where each table's finished indexes end inside its bar.
    for minutes, step, table in (
        (49.9, "stats_off", "app.public.orders"),
        (20, "1:drop_old", "app.public.orders"),
        (24, "1:drop_old", "app.public.carts"),
        (21.9, "stats_off", "app.public.users"),
    ):
        event(minutes, "controller", "step", {"step": step, "done": True, "note": ""}, table)
    event(
        13,
        "controller",
        "health",
        {"level": "pause", "reason": "P99 92 ms on node 1 over the 80 ms limit"},
    )
    event(
        13,
        "controller",
        "pause",
        {
            "reason": "P99 92 ms on node 1 over the 80 ms limit",
            "paused": [],
            "lanes": {"huge": 0, "large": 1, "medium": 1, "small": 2},
        },
    )
    event(
        11,
        "controller",
        "recheck",
        {"count": 1, "reason": "P99 85 ms on node 1 over the 80 ms limit"},
    )
    event(9, "controller", "resumed", {"rechecks": 2, "level": "green"})
    event(9, "controller", "health", {"level": "green", "reason": "Healthy"})
    event(8, "controller", "lane_grown", {"lane": "medium", "current": 2})
    event(
        5,
        "otto",
        "desired_state",
        {"state": "paused", "reason": "hot table during the sale"},
        "app.public.items",
    )
    event(
        5,
        "controller",
        "task_paused",
        {"by": "operator", "reason": "hot table during the sale", "job_ids": [1]},
        "app.public.items",
    )
    event(
        18,
        "controller",
        "failed",
        {"step": "1:create_copy", "error": "StepError"},
        "app.public.users",
    )
    # The restore after the failure could not put the table's auto stats back.
    event(
        18,
        "controller",
        "restore_failed",
        {"error": "RestoreIncomplete", "left": ["auto stats"]},
        "app.public.users",
    )
    event(
        1,
        "controller",
        "health",
        {"level": "hold", "reason": "CPU 85% on node 2 over the 80% hold limit"},
    )

    samples = []
    for k in range(0, 60 * 60, 30):
        ts = now - timedelta(seconds=k)
        minutes = k / 60
        spike = 0.25 if 9 < minutes < 14 else 0.0
        for node in (1, 2, 3):
            wobble = 0.05 * math.sin(k / 300 + node)
            samples.append(
                (
                    ts,
                    node,
                    {
                        "qps": 1200 + 150 * node + 200 * math.sin(k / 400),
                        "p50_seconds": 0.004 + 0.001 * node,
                        "p99_seconds": 0.040 + 0.005 * node + (0.045 if spike and node == 1 else 0),
                        "cpu_fraction": 0.45 + 0.08 * node + wobble + spike * (node == 1),
                        "memory_fraction": 0.55 + 0.04 * node,
                        "io_overload": 0.15 + 0.05 * node + spike,
                        "disk_free_fraction": 0.62 - 0.03 * node,
                    },
                    "green",
                )
            )
    store.add_health_samples(conn, cluster, samples)

    planned = store.create_run(
        conn,
        cluster,
        name="rebuild app (next schema)",
        kind="index_rebuild",
        policy={"database": DB},
    )
    store.add_tasks(
        conn,
        planned,
        [_task("app.public.reviews", "medium", [("reviews_item_idx", 300, 3e9)], table_id=40)],
    )
    conn.execute(
        "INSERT INTO events (run_id, task_id, actor, kind, detail) "
        "VALUES (%s, NULL, 'ada', 'plan_created', %s)",
        (
            planned,
            Jsonb(
                {
                    "text": (
                        "Dry-run plan for app: 1 index on 1 table\n"
                        "1. medium  rebuild 1 index on app.public.reviews\n"
                        "   - reviews_item_idx"
                    ),
                    "tasks": 1,
                    "warnings": [
                        "reviews_item_idx is named in a query hint; the rebuild keeps its name"
                    ],
                    "notes": ["Statistics stay on: the table has one index to rebuild"],
                }
            ),
        ),
    )


def main() -> int:
    if not UI.joinpath("index.html").exists():
        print("build the UI first: npm run build", file=sys.stderr)
        return 2
    with psycopg.connect(URL, autocommit=True) as admin:
        admin.execute(f'CREATE DATABASE "{DB}"')

    def drop(*_):
        with psycopg.connect(URL, autocommit=True) as admin:
            admin.execute(f'DROP DATABASE IF EXISTS "{DB}" CASCADE')
        sys.exit(0)

    signal.signal(signal.SIGTERM, drop)
    signal.signal(signal.SIGINT, drop)
    try:
        with psycopg.connect(URL, dbname=DB, autocommit=True) as conn:
            seed(conn)
        console = Console(StoreRepo(lambda: psycopg.connect(URL, dbname=DB, autocommit=True)))
        uvicorn.run(
            create_app(console, ui_dir=UI), host="127.0.0.1", port=PORT, log_level="warning"
        )
    finally:
        drop()
    return 0


if __name__ == "__main__":
    sys.exit(main())
