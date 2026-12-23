"""Seed a disposable control database and serve the API with the built UI, for the
Playwright smoke test (see playwright.config.ts).

Needs JOBCONSOLE_TEST_URL (a local, disposable CockroachDB; never commit one) and a
built UI in ../dist. Creates a uniquely named database, seeds two runs (one running
with tasks, edges, events, a gate and health samples; one waiting for its dry-run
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


def _task(name, size, action, est, disk=0, table=1):
    return model.NewTask(
        kind="index_rebuild",
        name=name,
        size_class=size,
        resource_keys=(f"table:{table}",),
        spec={"action": action, "sizing": _sizing(size, est, disk)},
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
    specs = [
        # name, size, action, est seconds, disk bytes, table, state, start min ago, end min ago
        (
            "statistics off on app.public.orders",
            "small",
            "stats_off",
            1,
            0,
            1,
            "succeeded",
            50,
            49.9,
        ),
        (
            "rebuild orders_created_idx on app.public.orders",
            "huge",
            "rebuild_index",
            1500,
            9e10,
            1,
            "succeeded",
            45,
            20,
        ),
        (
            "rebuild orders_status_idx on app.public.orders",
            "large",
            "rebuild_index",
            1800,
            3e10,
            1,
            "running",
            15,
            None,
        ),
        (
            "rebuild items_sku_idx on app.public.items",
            "large",
            "rebuild_index",
            1200,
            2e10,
            2,
            "paused",
            10,
            None,
        ),
        (
            "rebuild items_name_idx on app.public.items",
            "medium",
            "rebuild_index",
            400,
            4e9,
            3,
            "succeeded",
            40,
            33,
        ),
        (
            "rebuild carts_user_idx on app.public.carts",
            "medium",
            "rebuild_index",
            400,
            4e9,
            4,
            "succeeded",
            30,
            24,
        ),
        (
            "rebuild users_email_idx on app.public.users",
            "medium",
            "rebuild_index",
            500,
            5e9,
            5,
            "failed",
            22,
            18,
        ),
        (
            "rebuild carts_created_idx on app.public.carts",
            "medium",
            "rebuild_index",
            600,
            6e9,
            4,
            "running",
            6,
            None,
        ),
        (
            "rebuild orders_total_idx on app.public.orders",
            "large",
            "rebuild_index",
            900,
            1e10,
            1,
            "ready",
            None,
            None,
        ),
        (
            "rebuild items_price_idx on app.public.items",
            "medium",
            "rebuild_index",
            300,
            3e9,
            2,
            "pending",
            None,
            None,
        ),
        (
            "restore statistics on app.public.orders",
            "small",
            "stats_restore",
            1,
            0,
            1,
            "pending",
            None,
            None,
        ),
    ]
    for i in range(10):
        start = 48 - i * 4
        state = "succeeded" if i < 8 else "running"
        end = start - 2 if state == "succeeded" else None
        specs.append(
            (
                f"rebuild small_{i}_idx on app.public.t{i}",
                "small",
                "rebuild_index",
                120,
                1e8,
                10 + i,
                state,
                start,
                end,
            )
        )
    specs.append(
        (
            "rebuild small_9b_idx on app.public.t9",
            "small",
            "rebuild_index",
            120,
            1e8,
            30,
            "pending",
            None,
            None,
        )
    )
    # Every task on a table shares the lane of the table's biggest index: one table's
    # tasks run one at a time anyway (they share its lock), so they read as one row.
    rank = {"small": 0, "medium": 1, "large": 2, "huge": 3}
    lane: dict[int, str] = {}
    for spec in specs:
        size, table = spec[1], spec[5]
        if rank[size] > rank[lane.get(table, "small")]:
            lane[table] = size
    specs = [(sp[0], lane.get(sp[5], sp[1]), *sp[2:]) for sp in specs]
    ids = store.add_tasks(
        conn, run, [_task(n, s, a, e, int(d), tb) for n, s, a, e, d, tb, *_ in specs]
    )
    by_name = dict(zip([s[0] for s in specs], ids, strict=True))
    for (_name, *_rest, state, start, end), tid in zip(specs, ids, strict=True):
        conn.execute(
            "UPDATE tasks SET state = %s, started_at = %s, finished_at = %s, "
            "current_step = %s, last_error = %s WHERE id = %s",
            (
                state,
                ago(start) if start is not None else None,
                ago(end) if end is not None else None,
                "create_copy" if state in ("running", "paused") else None,
                "StepError" if state == "failed" else None,
                tid,
            ),
        )
    stats_off = by_name["statistics off on app.public.orders"]
    restore = by_name["restore statistics on app.public.orders"]
    orders = [n for n in by_name if n.endswith("on app.public.orders") and n.startswith("rebuild")]
    store.add_edges(
        conn,
        run,
        [(by_name[n], stats_off) for n in orders] + [(restore, by_name[n]) for n in orders],
    )
    store.add_gate(
        conn,
        run,
        "after the orders table",
        [by_name["rebuild items_price_idx on app.public.items"]],
    )

    def event(minutes, actor, kind, detail, task=None):
        conn.execute(
            "INSERT INTO events (run_id, task_id, ts, actor, kind, detail) "
            "VALUES (%s, %s, %s, %s, %s, %s)",
            (run, by_name.get(task) if task else None, ago(minutes), actor, kind, Jsonb(detail)),
        )

    event(
        55,
        "ada",
        "plan_created",
        {"text": "PLAN", "tasks": len(specs), "warnings": [], "notes": []},
    )
    event(51, "ada", "plan_approved", {})
    event(51, "controller", "health", {"level": "green", "reason": "Healthy"})
    event(
        45,
        "controller",
        "admitted",
        {"size_class": "huge", "first_step": "create_copy"},
        "rebuild orders_created_idx on app.public.orders",
    )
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
        "rebuild items_sku_idx on app.public.items",
    )
    event(
        5,
        "controller",
        "task_paused",
        {"by": "operator", "reason": "hot table during the sale", "job_ids": [1]},
        "rebuild items_sku_idx on app.public.items",
    )
    event(
        18,
        "controller",
        "failed",
        {"step": "create_copy", "error": "StepError"},
        "rebuild users_email_idx on app.public.users",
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
        [
            _task(
                "rebuild reviews_item_idx on app.public.reviews",
                "medium",
                "rebuild_index",
                300,
                int(3e9),
                40,
            )
        ],
    )
    conn.execute(
        "INSERT INTO events (run_id, task_id, actor, kind, detail) "
        "VALUES (%s, NULL, 'ada', 'plan_created', %s)",
        (
            planned,
            Jsonb(
                {
                    "text": (
                        "Dry-run plan for app: 1 index to rebuild\n"
                        "  medium  rebuild reviews_item_idx"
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
