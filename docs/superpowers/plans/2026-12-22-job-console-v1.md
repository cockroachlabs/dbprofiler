# Job Console v1 Implementation Plan

> **For agentic workers:** Use superpowers:subagent-driven-development (recommended) or
> superpowers:executing-plans to implement this plan task by task. Steps use checkbox
> (`- [ ]`) syntax for tracking.

**Goal:** Ship v1 of the Job Console described in
`docs/superpowers/specs/2026-12-22-job-console-design.md`: a self-serve service that rebuilds
secondary indexes on a CockroachDB Cloud Advanced (v25.4) cluster under health-aware control,
with a web UI to watch and steer it.

**Out of v1:** the migration processor, self-hosted metric adapters, SSO, the LLM advisor
(the `suggestions` table ships; the advisor itself is the last, optional task).

**Tech stack:** Python 3.11+, FastAPI, uvicorn, psycopg 3 (CockroachDB speaks the PostgreSQL
wire protocol), pytest. UI: React + TypeScript built with Vite, served as static files by the
backend. One container image.

**Guidance:** Follow `.claude/rules/jobconsole.md`. `dbprofiler.py`'s rules in
`.claude/rules/development.md` do not apply under `jobconsole/`, and nothing here may change
`dbprofiler.py`, its tests, its safety audit or its release. Test-driven: failing test first.
Do not commit unless the user explicitly authorizes it. The repository is public: no customer
names, internal systems or real connection strings anywhere.

---

## Repository layout

```text
jobconsole/
├── README.md
├── pyproject.toml              # runtime deps + [dev] extras; not used by dbprofiler.py
├── Dockerfile
├── src/jobconsole/
│   ├── __init__.py             # VERSION
│   ├── sql.py                  # every SQL statement, as named constants
│   ├── safety.py               # the review guard that audits sql.py
│   ├── control/store.py        # reads and writes control tables
│   ├── model.py                # Run, Task, Edge, Event, HealthSample dataclasses
│   ├── sizing.py               # size classes and the sizing block
│   ├── health/metrics.py       # SQL metrics adapter (kv_node_status, kv_store_status)
│   ├── health/rules.py         # baselines, P99 limit, levels, two-reading rule
│   ├── controller/lanes.py     # caps, current concurrency, grow/shrink
│   ├── controller/admission.py # disk, memory, blackout, resource-key checks
│   ├── controller/loop.py      # tick, reconcile desired state, lease
│   ├── processors/base.py      # Planner and Executor protocols
│   ├── processors/index_rebuild/planner.py
│   ├── processors/index_rebuild/executor.py
│   ├── preflight.py
│   ├── api/app.py              # FastAPI routes, local-user auth, static UI
│   └── cli.py                  # jobconsole plan | run | pause | resume | status
├── ui/                         # Vite + React + TypeScript
└── tests/                      # no __init__.py, so dbprofiler's root `unittest` skips it
    ├── fixtures/               # recorded, synthetic query results (CSV/JSON)
    ├── unit/
    └── integration/            # needs a local CockroachDB; skipped unless configured
.claude/rules/jobconsole.md
.github/workflows/jobconsole.yaml
```

`python -m unittest` at the repository root must keep discovering only dbprofiler's tests.
`jobconsole/` and `jobconsole/tests/` therefore carry no `__init__.py`.

---

## Task 0: Scaffolding, rules and CI

**Files:** `jobconsole/pyproject.toml`, `jobconsole/src/jobconsole/__init__.py`,
`jobconsole/tests/unit/test_smoke.py`, `.claude/rules/jobconsole.md`,
`.github/workflows/jobconsole.yaml`, `jobconsole/README.md`.

- [x] Write `test_smoke.py`: imports `jobconsole` and asserts `VERSION` is a string.
- [x] Add `pyproject.toml` (src layout; deps: fastapi, uvicorn, psycopg[binary]; dev: pytest,
      ruff, httpx).
- [x] CI workflow, triggered on changes under `jobconsole/**` and its own workflow file:
      ruff, `pytest jobconsole/tests/unit`, and a job proving root `unittest` discovery
      finds no Job Console tests.
- [x] Integration job with a `cockroachdb/cockroach:v25.4.0` single-node insecure container
      that fails if the integration suite would skip (landed with Task 2, the first
      integration test).
- [x] Prove isolation: `python -m unittest -v` at the root runs the same test count as on
      `main`, and `python dbprofiler.py --check-safety` still passes.

## Task 1: SQL constants and a review guard

**Files:** `src/jobconsole/sql.py`, `src/jobconsole/safety.py`, `tests/unit/test_safety.py`.

- [x] Test: every `*.py` under `src/jobconsole/` except `sql.py` contains no string literal
      that starts with a SQL keyword (`SELECT`, `CREATE`, `ALTER`, `DROP`, `SET`, `SHOW`,
      `BEGIN`, `IMPORT`, `PAUSE`, `RESUME`, `CANCEL`), using `ast`.
- [x] Test: no constant in `sql.py` contains `count(` (case-insensitive) or `SET CLUSTER SETTING`.
- [x] Test: no constant issues `PAUSE JOB`, `RESUME JOB` or `CANCEL JOB` except the three
      constants that take a job ID the controller started.
- [x] Add the constants the later tasks need, one at a time, as each task requires them.

## Task 2: Control database

**Files:** `sql.py` (DDL constants), `control/store.py`, `model.py`,
`tests/unit/test_model.py`, `tests/integration/test_store.py`.

- [x] Schema from the design spec (clusters, runs, tasks, task_edges, events, health_samples,
      suggestions) as `SQL_CONTROL_DDL_*` constants in `sql.py`, applied idempotently with a
      schema-version row. Not a `schema.sql` file: the repository ignores `**/schema.sql`.
- [x] Store functions: create run, add tasks and edges, set desired state, claim and renew a
      per-cluster lease (`UPDATE ... WHERE controller_lease_until < now()`), append event,
      list ready tasks (all edges succeeded, no running task shares a resource key).
- [x] Integration tests against local CockroachDB: two controllers race for one lease and
      exactly one wins; a task with an unfinished dependency is never listed as ready.

## Task 3: Metrics over SQL

**Files:** `health/metrics.py`, `tests/unit/test_metrics.py`, `tests/integration/test_metrics.py`,
`tests/fixtures/kv_node_status.json`, `tests/fixtures/kv_store_status.json`.

- [x] Fixture rows with synthetic values for 3 nodes, one row 45 s stale.
- [x] Parse into per-node samples: CPU, rss/totalmem, query count, contended count, P99,
      RTT; per-store: `admission.io.overload`, `storage.l0-sublevels`, `capacity.available`.
- [x] Rates from counter deltas between two samples; counter resets handled.
- [x] A row older than 30 s is reported as stale; a query timeout is reported as unavailable.
- [x] Integration test: real `kv_node_status` returns every key the parser needs.

## Task 4: Health rules

**Files:** `health/rules.py`, `tests/unit/test_rules.py`.

- [x] Baseline from the first quiet window outside any blackout.
- [x] P99 limit: max(1.5 x baseline, baseline + 20 ms) unless set.
- [x] Table-driven tests for each row of the spec's threshold table, at hold and pause.
- [x] Pause needs two consecutive bad readings; stale or unavailable metrics give hold;
      a dead node or disk under the floor gives stop.
- [x] Each result carries a one-line reason naming the metric, value and limit.

## Task 5: Sizing

**Files:** `sizing.py`, `tests/unit/test_sizing.py`.

- [x] Index-rebuild classes at the spec's thresholds, boundaries tested on both sides.
- [x] `sizing` block: class, work bytes, estimated seconds from a per-class bytes/s rate,
      reason string.
- [x] Rates update from finished tasks (simple moving average per class).

## Task 6: Index-rebuild planner

**Files:** `processors/index_rebuild/planner.py`, `tests/unit/test_planner.py`,
`tests/fixtures/table_indexes.csv`, `tests/fixtures/span_stats.csv`.

- [x] From fixtures, produce one task per table covering its secondary indexes, largest
      first, with impact JSON and `resource_keys = ["table:<id>"]`; primary keys are skipped.
      (Reworked from one task per index on 2026-12-23.)
- [x] Table bytes from span stats; row counts from statistics only when present.
- [x] Hinted indexes flagged from a statement-statistics fixture.
- [x] Large or huge tables with two or more indexes turn automatic statistics off first and
      restore them last, as steps of their table task, unless automatic statistics are
      already off for the table or the cluster. The task records the exact original form
      (`RESET` or explicit value).
- [x] Dry-run plan output: every task in order with size, flags and ETA.

## Task 7: Index-rebuild executor

**Files:** `processors/index_rebuild/executor.py`, `tests/unit/test_executor.py`,
`tests/integration/test_rebuild.py`.

- [x] The six steps as separate idempotent functions; each starts by detecting whether it
      already happened (for example `__rb` exists and is public).
- [x] Swap runs in its own session: `SET autocommit_before_ddl = false`,
      `BEGIN TRANSACTION ISOLATION LEVEL SERIALIZABLE`, both renames, `COMMIT`.
- [x] Integration test: pollers run a hinted query in a loop while 20 swaps run; zero
      "index not found" errors. A control run with plain renames under
      `autocommit_before_ddl = true` shows errors, proving the test can fail.
- [x] Integration test: kill the executor after each step in turn; a re-run finishes with no
      leftover `__rb` or `__rb_old` index and the original definition intact.
- [x] Integration test: a table task turns collection off, its rebuilds trigger no refresh,
      and the restore puts back the original form; a table with it already off is never
      turned on.
- [x] Table task steps `stats_off`, `<n>:<step>` per index, `stats_restore`; a re-run after a
      crash skips indexes already rebuilt; restore unhides every original and carries on past
      a failure, naming what is left.

## Task 8: Lanes and admission

**Files:** `controller/lanes.py`, `controller/admission.py`, `tests/unit/test_lanes.py`,
`tests/unit/test_admission.py`.

- [x] Caps huge 1, large 2, medium 4, small 8; start at half; +1 slot after 10 healthy minutes
      to the lane with most queued work; halve on pause; pause order huge then large.
- [x] Admission rejects a task that would breach the disk floor, the memory share
      (buffer size x running backfills), the next blackout, or a held resource key; each
      rejection has a reason.
- [x] A schema change the console did not start locks its table.

## Task 9: Controller loop

**Files:** `controller/loop.py`, `tests/unit/test_loop.py`, `tests/integration/test_loop.py`.

- [x] One tick: read health, reconcile desired states, shed or admit, run the next step of each
      admitted task, write events.
- [x] Pause loop: up to 3 re-checks (2 min, 5 min for disk I/O), resume or stop; the same
      build paused 3 times stops the run.
- [x] Stop: pause own jobs, restore table settings, make hidden old indexes visible, alert.
- [x] Loss of the control database for two intervals pauses own jobs and exits.
- [x] Table tasks: the lane slot is kept through windows between a table's builds and given
      back after its last build; each build's job is recorded while it blocks; a failed table
      task is restored at once, with `restored` / `restore_failed` events.
- [x] Unit tests drive the loop with a fake clock, fake metrics and a fake executor.

## Task 10: Preflight

**Files:** `preflight.py`, `tests/unit/test_preflight.py`,
`tests/integration/test_privileges.py`.

- [x] Checks: version in the support matrix, session defaults, metrics readable, free disk,
      backup schedules readable, and each privilege in the spec's table.
- [x] Output lists every missing item with the exact `GRANT` that fixes it.
- [x] Integration test: a user with only the documented privileges passes and can run a full
      rebuild; removing any one privilege makes preflight name it.
- [x] Stores the cluster profile (nodes, memory, disk, buffer setting, backups).

## Task 11: API and CLI

**Files:** `api/app.py`, `cli.py`, `tests/unit/test_api.py`; also `service.py` (the
operator actions both share), `auth.py`, `secret_refs.py`, and control schema version 2
(users, sessions, audit, gates).

- [x] Routes: clusters, runs (create from dry-run, approve), tasks, desired-state changes,
      events, health samples, gates.
- [x] Local users with viewer, operator and admin roles; every action logged with the user.
- [x] CLI commands are thin wrappers over the same store functions.
- [x] Credentials never appear in responses, logs or events (planted-value test).

## Task 12: UI

**Files:** `ui/`.

- [x] Health strip, metric charts with hold and pause lines and pause/resume markers.
- [x] Run graph: lane tracks, slot sub-tracks, one bar per table task at real times with
      index boundaries, dependency edges, small lane as a band, one overall status with
      index counts, a warning for tables left with auto stats off.
- [x] Controls, gate approval, dry-run review, event log, other-jobs summary line.
- [x] Playwright smoke test against a seeded control database.

## Task 13: Container and release

**Files:** `jobconsole/Dockerfile`, `.github/workflows/jobconsole-release.yaml`.

- [ ] Multi-stage build: UI assets, then a slim Python image.
- [ ] Release on tags `jobconsole-v*` only, so dbprofiler's `v*` release is untouched.
- [ ] Support bundle command: plan, events, health samples; planted-credential test proves
      none leaks.

## Task 14: Cloud Advanced verification

- [ ] Re-run the privilege, metrics, refresh-interval and statistics checks on a Cloud
      Advanced v25.4 cluster and record the results in the spec.
- [ ] Pilot: one schema of a test cluster, then a full dry run.

## Task 15 (optional): LLM advisor

- [ ] Read-only advisor user; explains pauses, reviews the dry-run plan, answers questions,
      writes the run report; writes only to `suggestions`. Off by default.

## Fixes from the first local cluster test (2026-12-23)

A rebuild run on a local three-node v25.4 cluster with a realistic schema found these.

- [x] Preflight asked for CREATE on sequences and views. CREATE has no effect on a sequence,
      so preflight could never pass on a database that has one. It now checks tables and
      materialized views only.
- [x] Process CPU (`sys.cpu.combined.percent-normalized`) reads exactly 0 on macOS nodes. The
      metrics read the host's CPU as well, and use it in place of a zero process reading; the
      health reason then says "Host CPU".
- [x] The run graph's lane label read "2 of 8 slots", which looks like slots in use. It now
      says "4 running, limit 2 of 8", with paused tasks when there are any.
- [x] The plan's ETA left out health windows. Each index records the windows its rebuild
      holds (one after hiding a visible original, one more after the swap when hinted); the
      dry run and the run graph count them at the controller's window length.
- [x] An index named by a view or function (`t@idx`, `FORCE_INDEX`) cannot be renamed, so its
      swap would fail. The planner leaves it out with a warning naming what names it.
- [x] Unique indexes whose old copy a plain `DROP` refuses. The planner records the foreign
      keys each index serves; `drop_old` falls back to a guarded `CASCADE` (see the spec's
      step 6 and the open item below).

## Fixes from the first AWS cluster test (2026-12-23)

A rebuild of 1,125 indexes on 494 tables, on a three-node v25.4 cluster under a steady
foreground load of about 1,800 QPS, found these. All tables were rebuilt and the before and
after index checks matched.

- [x] A failed `COMMIT` in the guarded `CASCADE` hid its own error. With
      `autocommit_before_ddl` off, CockroachDB answers the `ROLLBACK` that followed with
      NoActiveSqlTransaction (25P01). The drop and the swap now roll back only a transaction
      that is still open, and the drop retries serialization failures as the swap does.
- [x] Guarded drops running at once failed to serialize: their checks read catalog tables
      that span every descriptor. The process now runs one at a time and retries with
      jittered backoff of about 20 s in all.
- [x] A controller restarted mid-run never went green. It counted tasks marked running as
      console work, so no reading was quiet and no baseline formed; the run stalled for hours.
      Only steps in flight count now.
- [x] The crash-resume integration test could hang the suite. A query cancel is lost when it
      arrives before the statement waits on its job, and a paused job left behind blocks
      `DROP DATABASE`. The test ends the session instead, waits for the job to pause before
      resuming it, and the suite's teardown cancels paused schema changes on its database.
- [x] Preflight passed a user that lacked USAGE on non-public schemas. Every role has USAGE
      on `public` but not on other schemas, so CREATE on each table was not enough there:
      `CREATE INDEX` failed with InsufficientPrivilege at `create_copy`. Preflight now checks
      USAGE on every schema in scope and prints `GRANT USAGE ON SCHEMA` for each one missing.

### Fixes from the second AWS cluster test (2026-12-24)

The second run, with the load spread over all nodes through a load balancer, was stopped by
the health rules when one 34 GB table was paused three times. That stop worked as designed
and found these.

- [x] A stopped run could not go on. `resume` only set the desired state, and the loop
      ignores a run that is not running, so the only way forward was a new run. Resuming a
      stopped run now sets it running, logs who resumed it, and starts its builds' pause
      counts over. A task an operator paused stays paused.
- [x] Memory admission logged a `waiting` event every tick for every refused task: about
      2,800 in 20 minutes. The reason text carries live numbers, so each one looked new. A
      refusal is now logged again only when its kind (memory, disk, resource...) changes.
- [x] A restarted controller had no baseline, so builds it resumed or found running were
      judged by nothing but the absolute limits, and with builds in flight no quiet window
      could form a new one. The learned baseline is now logged on the run, and a restarted
      controller starts from it.
- [x] Backups were invisible to the controller. The spec made backup schedules blackouts,
      but nothing fed them in, so a 70 s full backup took P99 to 75 ms and the controller
      paused 40 s in, when the backup was 80% done. The controller now reads backup
      schedules and jobs each tick (`controller/backups.py`). An active full schedule is a
      blackout from its next run, for its slowest of the last 5 runs x 1.5 (30 min if
      never run). Nothing is admitted while any backup runs. Huge and large builds pause
      while a full backup runs and resume when its job ends; these pauses do not count
      towards the three-pause stop. A backup started by hand counts as full: its job reads
      the same as an incremental.
- [x] Thresholds could not be changed: the spec gives admins that, but the controller
      always ran with the defaults, and the test harness changed the P99 limit only by
      restarting the controller. An admin now changes a run's thresholds from the CLI or
      API within bounds (`health.rules.TUNABLE`); each change is logged and audited, and
      the controller applies it at its next tick. Still to do: an editor in the UI.

## Open items

- **Dropping the old copy of a unique index.** A plain `DROP INDEX` is refused ("in use as
  unique constraint", 2BP01) for a unique index declared inside `CREATE TABLE` (column
  `UNIQUE`, `CONSTRAINT ... UNIQUE` or `UNIQUE INDEX`), even with no foreign key, and for any
  unique index a foreign key points at. One added later with `CREATE UNIQUE INDEX` or
  `ALTER TABLE ... ADD CONSTRAINT ... UNIQUE`, with no foreign key, drops fine. The difference
  is a descriptor flag that only `system.descriptor` shows. Until this is settled, such a
  rebuild left the old copy not visible as `<name>__rb_old` with a manual action. Measured
  on v25.4.0 and v25.4.21: with the copy in place, `DROP INDEX ... CASCADE` keeps every
  foreign key and moves it to the copy; without one, it silently drops the foreign key.
  Built: the planner records the foreign keys each index serves, and `drop_old` falls back
  to a `CASCADE` that commits only if every foreign key survived and moved to the copy. A
  rebuilt copy is made by `CREATE UNIQUE INDEX`, so later a plain `DROP` of it works where
  the original's did not. Still to confirm on Cloud Advanced (Task 14).
