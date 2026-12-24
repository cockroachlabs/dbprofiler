# Job Console design

Status: approved design, v1 not yet built. Implementation plan:
`docs/superpowers/plans/2026-12-22-job-console-v1.md`.

## Goal

A console that a customer's DBA installs and runs to carry out heavy background work on a
CockroachDB cluster — rebuilding secondary indexes, and later a full migration — while it
watches cluster health, adapts how much runs at once, and lets the DBA see and steer every
step.

It lives in this repository beside `dbprofiler.py`, in its own `jobconsole/` directory, with
its own rules and CI. The two are linked: a `dbprofiler` bundle and kit are the input to the
console's migration processor.

### How it differs from `dbprofiler.py`

`dbprofiler.py` is a single read-only script: it never changes the database it reads. The
Job Console is the opposite on purpose. It runs DDL (`CREATE INDEX`, `ALTER INDEX`,
`DROP INDEX`, `CREATE STATISTICS`, `IMPORT INTO`) against a cluster the DBA names, as a
long-running service with a web UI. So it does not share `dbprofiler.py`'s single-file or
standard-library-only rules. It has its own safety rules instead (see Safety).

## Scope of v1

- Target: CockroachDB Cloud Advanced, v25.4.
- Workload: secondary-index rebuild.
- Users: customer DBAs, self-serve.
- One install manages several clusters. Each run targets one cluster.

Next: the migration processor (`IMPORT INTO`, then secondary indexes, foreign-key
validation, statistics, and a cutover gate). Later: self-hosted clusters and other metric
sources.

## Architecture

One service in one container: a Python (FastAPI) backend and a React UI. Inside, five
modules talk only through tables in a control database, so any of them can crash and restart
without losing state, and the UI and a CLI are two ways of writing the same rows.

- **Processors**, one per workload. A *planner* inspects the target and writes tasks, edges
  and impact JSON. An *executor* runs one step of a task and reports the CockroachDB job IDs
  it started.
- **Health monitor.** Samples metrics from every node and writes a health level and its
  reason.
- **Controller.** The only module that starts, pauses, resumes or cancels work. Each tick it
  reads health, the task graph, running jobs and operator requests, then admits or sheds
  work. It holds one lease row per cluster, so only one copy acts on a cluster at a time.
- **API and UI.** Operator actions set a desired state (running, held, paused, cancelled) on a
  run, a lane or a task. The controller reconciles toward it and logs who asked and why.
- **LLM advisor (optional, off by default).** Reads control tables and writes suggestions. It
  never starts or pauses anything.

Decisions are rule-based. The advisor only explains (summarises a pause, reviews a plan,
answers questions in the UI, writes the run report). Scheduling never waits on it.

The control database is a connection string. A small separate cluster is recommended in
production; a database on the target cluster is fine for pilots and tests. If the controller
cannot write its state for two intervals in a row, it pauses the jobs it started and stops.

## Task model

- A **run** is one campaign on one cluster, with a policy (lanes, thresholds, windows).
- A **task** is the unit the controller schedules, for example one index rebuild. It has a
  `kind`, a `size_class`, a `spec` (impact JSON), `resource_keys`, and named idempotent
  `steps`. The controller re-checks health before every step.
- **Edges** say "B starts after A succeeds". **Resource keys** say "never at the same time":
  two tasks sharing `table:<id>` never overlap. Most index-rebuild constraints are resource
  keys, not edges.
- **Gates** are optional checkpoints between phases. A gate is manual (an operator approves)
  or automatic (it opens when its rule passes, for example "the pilot schema finished with no
  failed task"). Tasks never wait for approval one at a time. The only default approval is
  the dry-run plan, once per run.

Task states: pending, ready, running, paused, succeeded, failed, skipped, cancelled.

### Control schema (sketch)

```sql
CREATE TABLE clusters (
  id UUID PRIMARY KEY DEFAULT gen_random_uuid(),
  name STRING UNIQUE,
  sql_conn_secret STRING,            -- reference to an encrypted secret
  profile JSONB,                     -- from preflight: nodes, memory, disk, settings, backups
  health_level STRING, controller_lease_until TIMESTAMPTZ
);
CREATE TABLE runs (
  id UUID PRIMARY KEY DEFAULT gen_random_uuid(),
  cluster_id UUID NOT NULL REFERENCES clusters (id),
  name STRING, kind STRING, policy JSONB,
  state STRING, desired_state STRING, created_at TIMESTAMPTZ DEFAULT now()
);
CREATE TABLE tasks (
  id UUID PRIMARY KEY DEFAULT gen_random_uuid(),
  run_id UUID NOT NULL REFERENCES runs (id),
  kind STRING,
  size_class STRING CHECK (size_class IN ('small', 'medium', 'large', 'huge')),
  spec JSONB, resource_keys STRING[], priority INT DEFAULT 0,
  state STRING, desired_state STRING, current_step STRING,
  crdb_job_ids INT[], progress FLOAT, attempts INT DEFAULT 0,
  started_at TIMESTAMPTZ, finished_at TIMESTAMPTZ, last_error STRING,
  INDEX (run_id, state, size_class)
);
CREATE TABLE task_edges (
  task_id UUID REFERENCES tasks (id), depends_on UUID REFERENCES tasks (id),
  PRIMARY KEY (task_id, depends_on)
);
CREATE TABLE events (
  run_id UUID, task_id UUID, ts TIMESTAMPTZ DEFAULT now(),
  actor STRING, kind STRING, detail JSONB,
  PRIMARY KEY (run_id, ts, task_id)
);
CREATE TABLE health_samples (
  cluster_id UUID, ts TIMESTAMPTZ, node_id INT, metrics JSONB, level STRING,
  PRIMARY KEY (cluster_id, ts, node_id)
);
CREATE TABLE suggestions (
  id UUID PRIMARY KEY DEFAULT gen_random_uuid(),
  run_id UUID, created_at TIMESTAMPTZ DEFAULT now(),
  body STRING, status STRING DEFAULT 'proposed'   -- proposed | accepted | rejected
);
```

### Impact JSON and sizing

Each processor sizes its own tasks and writes a common `sizing` block. The controller reads
only that block, never the workload-specific fields.

```json
{
  "kind": "index_rebuild",
  "table": "app.public.orders", "table_id": 123,
  "table_bytes": 11500000000, "has_stats": true,
  "index": {
    "name": "orders_status_idx", "create_statement": "CREATE INDEX ...",
    "unique": false, "partial": false, "storing": [], "hinted_by_app": false
  },
  "sizing": {
    "size_class": "large", "work_bytes": 12400000000, "est_seconds": 160,
    "reason": "scans 11.5 GB table, writes 0.9 GB index"
  }
}
```

Index-rebuild thresholds (bytes scanned plus written; tunable per run): small under 100 MB,
medium 100 MB to 1 GB, large 1 to 25 GB, huge over 25 GB.

Migration sizes by file set: total file bytes times expansion factor times replication
factor, moved up a class when the largest file passes a limit, because `IMPORT` spreads files
across nodes and one big file loads on one node.

## Index rebuild processor

### Planner

- Index definitions from `crdb_internal.table_indexes.create_statement`.
- Table bytes from `crdb_internal.tenant_span_stats(db_id, table_id)`. It sums counters each
  range already keeps, so its cost grows with range count, not bytes (36 ms against 22 s for
  `count(*)` on a 2M-row local table). Table statistics give row counts when present but can
  be stale. The planner never runs `count(*)`.
- Hinted indexes from statement statistics.
- Backup schedules are read by the controller, not the planner (see Backups).
- One task per table, resource key `table:<id>`, largest table first within each lane. The task
  rebuilds the table's secondary indexes one after another, largest first, and runs in the
  lane of its largest index. Its sizing is the sum of the rebuilds' work and time; its extra
  disk is the largest index, because each old index is dropped before the next build starts.

### Statistics during rebuilds

Measured on v25.4.0: `CREATE INDEX` triggers an automatic full statistics refresh of the
table about a minute later. With the table setting
`sql_stats_automatic_collection_enabled = false`, it does not. Turning the setting back on
does not trigger a refresh. One exception, also measured: a table created moments
earlier still gets its first automatic refresh after the setting is turned off; a table that
already has automatic statistics does not. Statistics are kept per column, and a rebuilt index has the same
columns, so existing statistics stay valid and the swap need not wait.

For a large or huge table with two or more indexes, the table's task wraps its rebuilds:

1. Record the table's current setting, then turn automatic statistics off for that table.
2. Rebuild each index (each swaps and drops its old copy as soon as it is verified).
3. Restore the recorded setting exactly (`RESET`, or the explicit value). Optionally run one
   `CREATE STATISTICS` if statistics were already stale.

All three are steps of the one table task, in one lane slot, so no separate tasks or edges are
needed. The restore also runs on stop, cancel, and when the task fails. If automatic
statistics are already off for the table or the cluster, steps 1 and 3 are left out and the
setting is never touched. Small tables and tables with one index leave them out too.

### Executor: steps of a table task

A table task's steps are `stats_off` (when planned), then for the n-th index the six steps
below named `<n>:<step>`, then `stats_restore`. Each index's steps run to the end before the
next index starts. If a step of one index fails, the whole table task fails: the loop at once
makes any hidden original visible again and puts the auto-stats setting back. Indexes already
rebuilt stay rebuilt, and the rest wait for a person. If a restore cannot finish, the UI warns
which table may still have automatic statistics off and shows the statement that puts the
recorded setting back.

Rebuilding one index:

1. **Check.** The index still exists with the same definition, no other schema change is
   running on the table, and every store has enough free disk.
2. **Create the copy.** `CREATE INDEX <name>__rb` with the same definition and visibility,
   built from the primary key.
3. **Verify.** The copy matches the original in every catalog field; optional row-count
   comparison.
4. **Hide the old index.** `ALTER INDEX ... NOT VISIBLE`, then one health window. Hints
   override `NOT VISIBLE`, so for hinted indexes the old index is kept through one healthy
   window after the swap.
5. **Swap names** in one transaction, in the console's own session with
   `SET autocommit_before_ddl = false` and `BEGIN TRANSACTION ISOLATION LEVEL SERIALIZABLE`.
   With `autocommit_before_ddl = true` (and READ COMMITTED) each rename commits on its own and
   hinted queries fail in the gap; in one transaction they see the old or the new index,
   never neither.
6. **Drop the old index.** A plain `DROP INDEX ... RESTRICT` first. CockroachDB refuses it
   for a unique index declared inside `CREATE TABLE` and for any unique index a foreign key
   points at. Then `DROP INDEX ... CASCADE` runs in one transaction that commits only if
   every foreign key on the table, from any database, survived and now resolves to the copy,
   and only if no view or function names the old index. The transaction already sees the
   drop's effect, so a lost key is caught before anything commits. Otherwise it rolls back,
   and the old index stays hidden, marked for a manual drop. A `CASCADE` never drops a
   foreign key silently.

Every step is safe to re-run.

## Controller

### Health

Metrics come over the controller's SQL connection, so v1 needs no Cloud API key, metrics
export or DB Console access:

- Node metrics: the `metrics` column of `crdb_internal.kv_node_status`.
- Store metrics: the `metrics` column of `crdb_internal.kv_store_status`.

Both refresh every 10 seconds (measured from `updated_at` on v25.4.0). A row more than 30
seconds old counts as a hold, and so does a metrics query that times out.

| Input | Metric | Hold new work | Pause running work |
|---|---|---|---|
| CPU, any node | `sys.cpu.combined.percent-normalized` | above 80% | above 90% |
| Memory, any node | `sys.rss` / `sys.totalmem` | above 80% | above 90% |
| Disk I/O | `admission.io.overload`, `storage.l0-sublevels` | score above 0.5 | score 1.0 or more |
| Throughput | `sql.query.count` (rate) | — | below 70% of baseline while P99 is elevated |
| Contention | `sql.txn.contended.count` (rate) | above 2x baseline | above 3x baseline and 5% |
| P99 latency | `sql.service.latency-p99` | above 80% of the P99 limit | above the P99 limit |

Also: live nodes, free disk (`capacity.available`) against a floor, and round-trip time
(logged only). A pause needs two bad readings in a row. The P99 limit defaults to 1.5x
baseline or baseline + 20 ms, whichever is higher, and can be set directly. The baseline is
learned once per run, from the first 10 quiet minutes, and logged: a restarted controller
starts from it.

Levels: **green** (admit, grow), **hold** (start nothing new), **pause** (pause running work,
heaviest first), **stop** (a node is down or disk is under the floor: pause all, alert, wait).

When a pause triggers: re-check up to 3 times (2 minutes apart, 5 for disk I/O), resume if
healthy, otherwise stop. The same build paused 3 times also stops the run.
A stopped run waits for a person. Resuming it lets it go on, holding any task an operator
paused, and its builds' pause counts start over.

### Lanes

One lane per size class with a cap and a current concurrency. Starting caps: huge 1, large 2,
medium 4, small 8. After 10 minutes at green with clear headroom, add one slot to the lane with
the most queued work. On pause, halve the lanes and pause huge tasks first, then large; let
small tasks finish.

A table task keeps its lane slot through the health windows between its indexes, since another
build follows. In the window after its last build it runs no build and has only light steps
left, so it gives back its lane slot. It keeps its table, so nothing else starts on that table,
and its disk bytes still count against the floor. Pausing to shed load never picks it. Pause,
resume and cancel act on the whole table task; cancel also restores what it changed.

### Admission check per task

- Extra disk (index bytes times replication factor) fits above the free-disk floor, counting
  what running tasks will still add.
- On every node, the memory it reports now (`sys.rss`) plus an estimate per build that RSS
  cannot show yet (this one, and any admitted in the last minute; 1 GiB each by default)
  stays under the memory hold line. Measured on a local v25.4.0 cluster, RSS rose 1.5 to 4 GB
  per busy node while index builds ran, about the same with a 64 MiB or the default 512 MiB
  `schemachanger.backfiller.max_buffer_size`, so the buffer setting does not predict memory.
- The task's estimated time ends before the next blackout (full backups, business hours).
- No running task shares its resource keys. A schema change the console did not start also
  locks its table.

### Backups

The controller reads backup schedules and backup jobs every tick. It never touches them.

- An active full backup schedule is a blackout from its next run, for as long as the
  slowest of its last 5 finished runs took, x 1.5 (30 minutes if it never ran).
- While any backup runs, nothing new is admitted, and health learns no baseline.
- While a full backup runs, huge and large builds are paused, and they resume when its
  job ends. Small and medium builds finish. These pauses do not count towards the
  three-pause stop.
- A scheduled backup is full or incremental by its schedule. One started by hand counts
  as full: CockroachDB records both kinds as `BACKUP INTO '<folder>' IN '<location>'`.
- A schedule's command and a job's description are never read: they carry the storage
  location, which can hold a credential.
- If backups cannot be read, the run goes on as before, guarded by health alone, and
  says so once.

### Changing thresholds while a run goes on

An admin may change a run's P99 limit and its CPU, memory and disk I/O hold and pause lines
from the CLI (`jobconsole thresholds <run> --set p99_limit_ms=75`) or the API
(`POST /api/runs/{id}/thresholds`); the UI's charts draw the lines in force. Each must stay in its bounds (`health.rules.TUNABLE`; the
P99 limit 5 to 500 ms), a hold line stays under its pause line, and anything else is
refused with the reason before it is saved. The overrides are kept in the run's policy,
logged with who changed them and why, and audited. The controller reads the run every tick
and applies a change at the next one, on top of the thresholds it started with, without a
restart; admission's memory line follows the health rules'. Taking an override away goes
back to the starting value.

### Other jobs

Jobs the console did not start (backups, automatic statistics, other schema changes) count
against headroom and appear in the UI as one summary line with table names, for example
"Other jobs: backup running · stats on orders, items · schema change on users".

The console never changes cluster settings and never touches jobs it did not start.

## UI

- **Health strip:** level and reason in one line ("Paused: P99 92 ms over the 80 ms limit for
  2 readings").
- **Charts:** QPS, P50/P99, CPU, memory, I/O overload and disk per node, with hold and pause
  lines and markers where the console paused or resumed work.
- **Run graph:** the swim lanes drawn as one graph over time. Each lane is a track, its slots
  are sub-tracks, and each table task is one bar at its real times, with a tick between its
  indexes (finished indexes end where their last step finished; the rest share the bar by
  estimate) and its finished indexes shaded while it runs. Dependency edges cross tracks.
  Queued tasks sit at their estimated start. The small lane draws as one band with a count.
  One overall status above gives index rebuilds done of total across the tables, with
  running, paused, failed, queued and not-run counts. The auto-stats setting around a table's
  rebuilds is a step, not counted. A warning lists any table the console could not put back.
  No node-by-node graph of thousands of tasks.
- **Controls:** pause or resume a run, lane or task; hold versus pause; live lane caps and
  thresholds; approve gates; retry, skip or cancel; approve the dry-run plan.
- **Event log:** every decision with who, why and the metrics at that moment.

## Self-serve requirements

- **Install:** one container image.
- **Preflight:** version support matrix, session defaults (`autocommit_before_ddl`), metrics
  reachable, free disk, backup schedules, the SQL user's privileges. It lists exactly what is
  missing.
- **Sign-in and roles:** local users in v1, SSO later. Viewers watch; operators pause, resume,
  approve gates, retry; admins start runs and change thresholds.
- **Safe defaults:** dry-run approval before first start, low starting caps, thresholds bounded,
  the stop level cannot be turned off.
- **Support bundle:** plan, events and metric samples, no table data.

## SQL users and privileges

| User | Where | Privileges |
|---|---|---|
| `jobconsole_ctl` | Each target cluster | Table and system privileges below, no admin role |
| `jobconsole_state` | Control database | ALL on the control database only |
| `jobconsole_advisor` | Control database | SELECT on control tables, INSERT on `suggestions` |

`jobconsole_ctl`, tested as a non-admin user on local v25.4.0:

| Privilege | Scope | Needed for |
|---|---|---|
| CREATE | Each table in scope | Index DDL and the table's automatic-statistics setting |
| SELECT | Each table in scope | `CREATE STATISTICS` and optional row-count checks |
| USAGE | Each schema in scope other than `public` | Index DDL there (every role has it on `public`) |
| VIEWACTIVITY | System | Span stats, statement statistics |
| VIEWCLUSTERMETADATA | System | `kv_node_status` and `kv_store_status` |
| VIEWCLUSTERSETTING | System | Backfill buffer and statistics settings |
| VIEWJOB | System | Jobs the console did not start |
| VIEWSYSTEMTABLE | System | `SHOW SCHEDULES` |

Not needed: admin, CONTROLJOB, MODIFYCLUSTERSETTING. A user can pause, resume and cancel the
jobs it started. VIEWSYSTEMTABLE opens every system table to reading, so backup times can be
entered by hand instead. The migration processor's privileges are still to be tested.

## Safety

- The console issues DDL only against tables in the approved plan.
- Every SQL statement is a named constant, so it can be listed and reviewed.
- It never changes cluster settings and never acts on jobs it did not start.
- Credentials live only in encrypted secrets; never in logs, events, support bundles or
  argv.
- A stop leaves jobs paused, restores any table setting it changed, and makes hidden old
  indexes visible again.

## Still to verify

- Everything above marked "measured" or "tested" was on a local v25.4.0 node. Recheck on
  Cloud Advanced and v25.4.23: privileges, metrics over SQL, refresh interval, statistics
  behaviour, and whether rename and drop trigger a statistics refresh.
- Migration: whether two `IMPORT INTO` jobs can load one table at once, how to split large
  file sets, and the privileges `IMPORT INTO` needs.
- Whether several indexes of one table can be built in one pass.
