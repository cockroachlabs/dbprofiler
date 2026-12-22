"""Every SQL statement the Job Console issues, as a named constant.

A reviewer who wants to know what this tool can do to a cluster reads this one file.
The unit suite (tests/unit/test_safety.py) fails if a statement appears anywhere else
under src/jobconsole/, and audits each constant here with jobconsole.safety.

Values are always bound parameters (%s). Identifiers that cannot be parameters, such
as table and index names, go through quote_ident() and nothing else.
"""

from __future__ import annotations


def quote_ident(name: str) -> str:
    """Quote one SQL identifier: wrap it in double quotes and double any inside it."""
    if not name:
        raise ValueError("an identifier cannot be empty")
    if "\x00" in name:
        raise ValueError("an identifier cannot contain a NUL byte")
    return '"' + name.replace('"', '""') + '"'


# --- Jobs the console started ---------------------------------------------------------
# Only ever called with a job ID the console recorded when it started the job. Jobs
# the console did not start are observed and never controlled.

SQL_PAUSE_OWN_JOB = "PAUSE JOB %s"
SQL_RESUME_OWN_JOB = "RESUME JOB %s"
SQL_CANCEL_OWN_JOB = "CANCEL JOB %s"


# --- Control database: schema ---------------------------------------------------------
# The control database holds the console's own state. It is a database the operator
# named for the console, never a customer table. Applied in order by
# control.store.apply_schema(); every statement is idempotent.

SQL_CONTROL_DDL_SCHEMA_VERSION = """
CREATE TABLE IF NOT EXISTS schema_version (
  singleton BOOL PRIMARY KEY DEFAULT true CHECK (singleton),
  version INT NOT NULL
)"""

SQL_CONTROL_DDL_CLUSTERS = """
CREATE TABLE IF NOT EXISTS clusters (
  id UUID PRIMARY KEY DEFAULT gen_random_uuid(),
  name STRING NOT NULL UNIQUE,
  conn_secret_ref STRING NOT NULL,
  profile JSONB NOT NULL DEFAULT '{}',
  health_level STRING,
  controller_lease_holder STRING,
  controller_lease_until TIMESTAMPTZ
)"""

SQL_CONTROL_DDL_RUNS = """
CREATE TABLE IF NOT EXISTS runs (
  id UUID PRIMARY KEY DEFAULT gen_random_uuid(),
  cluster_id UUID NOT NULL REFERENCES clusters (id),
  name STRING NOT NULL,
  kind STRING NOT NULL,
  policy JSONB NOT NULL DEFAULT '{}',
  state STRING NOT NULL DEFAULT 'planned',
  desired_state STRING,
  created_at TIMESTAMPTZ NOT NULL DEFAULT now()
)"""

SQL_CONTROL_DDL_TASKS = """
CREATE TABLE IF NOT EXISTS tasks (
  id UUID PRIMARY KEY DEFAULT gen_random_uuid(),
  run_id UUID NOT NULL REFERENCES runs (id),
  kind STRING NOT NULL,
  name STRING NOT NULL,
  size_class STRING NOT NULL CHECK (size_class IN ('small', 'medium', 'large', 'huge')),
  spec JSONB NOT NULL DEFAULT '{}',
  resource_keys STRING[] NOT NULL DEFAULT ARRAY[],
  priority INT NOT NULL DEFAULT 0,
  state STRING NOT NULL DEFAULT 'pending',
  desired_state STRING,
  current_step STRING,
  crdb_job_ids INT[] NOT NULL DEFAULT ARRAY[],
  progress FLOAT,
  attempts INT NOT NULL DEFAULT 0,
  started_at TIMESTAMPTZ,
  finished_at TIMESTAMPTZ,
  last_error STRING,
  INDEX tasks_by_run_state (run_id, state, size_class)
)"""

SQL_CONTROL_DDL_TASK_EDGES = """
CREATE TABLE IF NOT EXISTS task_edges (
  task_id UUID NOT NULL REFERENCES tasks (id),
  depends_on UUID NOT NULL REFERENCES tasks (id),
  PRIMARY KEY (task_id, depends_on),
  INDEX task_edges_by_dependency (depends_on)
)"""

SQL_CONTROL_DDL_EVENTS = """
CREATE TABLE IF NOT EXISTS events (
  id INT PRIMARY KEY DEFAULT unique_rowid(),
  run_id UUID NOT NULL,
  task_id UUID,
  ts TIMESTAMPTZ NOT NULL DEFAULT now(),
  actor STRING NOT NULL,
  kind STRING NOT NULL,
  detail JSONB NOT NULL DEFAULT '{}',
  INDEX events_by_run (run_id, ts, id)
)"""

SQL_CONTROL_DDL_HEALTH_SAMPLES = """
CREATE TABLE IF NOT EXISTS health_samples (
  cluster_id UUID NOT NULL,
  ts TIMESTAMPTZ NOT NULL,
  node_id INT NOT NULL,
  metrics JSONB NOT NULL,
  level STRING NOT NULL,
  PRIMARY KEY (cluster_id, ts, node_id)
)"""

SQL_CONTROL_DDL_SUGGESTIONS = """
CREATE TABLE IF NOT EXISTS suggestions (
  id UUID PRIMARY KEY DEFAULT gen_random_uuid(),
  run_id UUID NOT NULL,
  created_at TIMESTAMPTZ NOT NULL DEFAULT now(),
  body STRING NOT NULL,
  status STRING NOT NULL DEFAULT 'proposed'
    CHECK (status IN ('proposed', 'accepted', 'rejected'))
)"""

SQL_CONTROL_GET_SCHEMA_VERSION = "SELECT version FROM schema_version"
SQL_CONTROL_SET_SCHEMA_VERSION = "UPSERT INTO schema_version (singleton, version) VALUES (true, %s)"


# --- Control database: clusters, runs, tasks ------------------------------------------

SQL_CONTROL_INSERT_CLUSTER = (
    "INSERT INTO clusters (name, conn_secret_ref) VALUES (%s, %s) RETURNING id"
)
SQL_CONTROL_INSERT_RUN = (
    "INSERT INTO runs (cluster_id, name, kind, policy) VALUES (%s, %s, %s, %s) RETURNING id"
)
SQL_CONTROL_INSERT_TASK = """
INSERT INTO tasks (run_id, kind, name, size_class, resource_keys, spec, priority)
VALUES (%s, %s, %s, %s, %s, %s, %s)
RETURNING id"""


SQL_CONTROL_GET_TASK = """
SELECT id, run_id, kind, name, size_class, resource_keys, spec, priority, state,
       desired_state, current_step, attempts
  FROM tasks
 WHERE id = %s"""

SQL_CONTROL_SET_TASK_STATE = """
UPDATE tasks
   SET state = %s,
       started_at = CASE WHEN %s = 'running' THEN COALESCE(started_at, now()) ELSE started_at END,
       finished_at = CASE WHEN %s IN ('succeeded', 'failed', 'skipped', 'cancelled')
                          THEN now() ELSE finished_at END
 WHERE id = %s"""

SQL_CONTROL_SET_TASK_DESIRED_STATE = "UPDATE tasks SET desired_state = %s WHERE id = %s"

# A task is ready when it is pending, every task it depends on has succeeded, and no
# task in the same run that holds a resource key (running or paused) shares one of its
# keys. Highest priority first; the ID breaks ties so the order is stable.
SQL_CONTROL_LIST_READY_TASKS = """
SELECT t.id, t.run_id, t.kind, t.name, t.size_class, t.resource_keys, t.spec, t.priority, t.state,
       t.desired_state, t.current_step, t.attempts
  FROM tasks AS t
 WHERE t.run_id = %s
   AND t.state = 'pending'
   AND NOT EXISTS (
         SELECT 1
           FROM task_edges AS e
           JOIN tasks AS d ON d.id = e.depends_on
          WHERE e.task_id = t.id AND d.state <> 'succeeded')
   AND NOT EXISTS (
         SELECT 1
           FROM tasks AS h
          WHERE h.run_id = t.run_id
            AND h.state IN ('running', 'paused')
            AND h.resource_keys && t.resource_keys)
 ORDER BY t.priority DESC, t.id"""

SQL_CONTROL_LIST_EDGES = """
SELECT e.task_id, e.depends_on
  FROM task_edges AS e
  JOIN tasks AS t ON t.id = e.task_id
 WHERE t.run_id = %s
 ORDER BY e.task_id, e.depends_on"""

SQL_CONTROL_INSERT_EDGE = "INSERT INTO task_edges (task_id, depends_on) VALUES (%s, %s)"
SQL_CONTROL_TASKS_IN_RUN = "SELECT id FROM tasks WHERE run_id = %s AND id = ANY(%s)"


# --- Control database: events and the controller lease --------------------------------

SQL_CONTROL_INSERT_EVENT = """
INSERT INTO events (run_id, task_id, actor, kind, detail) VALUES (%s, %s, %s, %s, %s)"""

SQL_CONTROL_LIST_EVENTS = """
SELECT run_id, task_id, ts, actor, kind, detail
  FROM events
 WHERE run_id = %s
 ORDER BY ts, id"""

# Take the lease if it is free, expired, or already ours; renewing is the same call.
# Returns a row only when this holder now has it.
SQL_CONTROL_CLAIM_LEASE = """
UPDATE clusters
   SET controller_lease_holder = %s,
       controller_lease_until = now() + %s * INTERVAL '1 second'
 WHERE id = %s
   AND (controller_lease_until IS NULL
        OR controller_lease_until <= now()
        OR controller_lease_holder = %s)
RETURNING controller_lease_until"""


# --- Target cluster: health metrics ---------------------------------------------------
# Read from the metrics JSON each node publishes about every 10 seconds. Ages are
# computed on the server so the console's own clock does not matter. Needs the
# VIEWCLUSTERMETADATA system privilege.

SQL_SET_STATEMENT_TIMEOUT = "SELECT set_config('statement_timeout', %s, false)"

SQL_READ_NODE_METRICS = """
SELECT node_id,
       extract(epoch FROM updated_at::TIMESTAMPTZ) AS updated_epoch,
       extract(epoch FROM now() - updated_at::TIMESTAMPTZ) AS age_seconds,
       (metrics->>'sys.cpu.combined.percent-normalized')::FLOAT AS cpu,
       (metrics->>'sys.rss')::FLOAT AS rss,
       (metrics->>'sys.totalmem')::FLOAT AS total_mem,
       (metrics->>'sql.query.count')::FLOAT AS query_count,
       (metrics->>'sql.txn.contended.count')::FLOAT AS contended_count,
       (metrics->>'sql.service.latency-p99')::FLOAT AS p99_ns,
       (metrics->>'rpc.connection.avg_round_trip_latency')::FLOAT AS rtt_ns,
       (metrics->>'liveness.livenodes')::FLOAT AS live_nodes
  FROM crdb_internal.kv_node_status
 ORDER BY node_id"""

# kv_store_status has no timestamp of its own; a store is as fresh as its node.
SQL_READ_STORE_METRICS = """
SELECT s.node_id,
       s.store_id,
       extract(epoch FROM now() - n.updated_at::TIMESTAMPTZ) AS age_seconds,
       (s.metrics->>'admission.io.overload')::FLOAT AS io_overload,
       (s.metrics->>'storage.l0-sublevels')::FLOAT AS l0_sublevels,
       s.capacity,
       s.available
  FROM crdb_internal.kv_store_status AS s
  JOIN crdb_internal.kv_node_status AS n ON n.node_id = s.node_id
 ORDER BY s.node_id, s.store_id"""
