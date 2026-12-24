"""Every SQL statement the Job Console issues, as a named constant.

A reviewer who wants to know what this tool can do to a cluster reads this one file.
The unit suite (tests/unit/test_safety.py) fails if a statement appears anywhere else
under src/jobconsole/, and audits each constant here with jobconsole.safety.

Values are always bound parameters (%s). Identifiers that cannot be parameters, such
as table and index names, go through quote_ident() and nothing else.
"""

from __future__ import annotations

import re
from dataclasses import dataclass


def quote_ident(name: str) -> str:
    """Quote one SQL identifier: wrap it in double quotes and double any inside it."""
    if not name:
        raise ValueError("an identifier cannot be empty")
    if "\x00" in name:
        raise ValueError("an identifier cannot contain a NUL byte")
    return '"' + name.replace('"', '""') + '"'


def qualified_name(*parts: str) -> str:
    """A dotted name with every part quoted: qualified_name("db", "public", "t")."""
    return ".".join(quote_ident(p) for p in parts)


_PLAIN_IDENT = re.compile(r"^[a-z_][a-z0-9_$]*$")


def display_ident(name: str) -> str:
    """A name as CockroachDB prints it: bare when it is a plain lower-case name, quoted
    otherwise. For people to read; statements use quote_ident()."""
    return name if _PLAIN_IDENT.match(name) else quote_ident(name)


# Words CockroachDB v25.4 reserves (pg_get_keywords() categories R and T): a name that is
# one of them must be quoted even when it is otherwise plain.
_RESERVED = frozenset(
    (
        "all analyse analyze and any array as asc asymmetric authorization both case "
        "cast check collate collation column concurrently constraint create cross "
        "current_catalog current_date current_role current_schema current_time "
        "current_timestamp current_user default deferrable desc distinct do else end "
        "except false family fetch for foreign from full grant group having ilike in "
        "initially inner intersect into is isnull join lateral leading left like limit "
        "localtime localtimestamp natural none not notnull null offset on only or order "
        "outer overlaps placing primary references returning right select session_user "
        "similar some symmetric table then to trailing true union unique user using "
        "variadic when where window with "
    ).split()
)


def sql_ident(name: str) -> str:
    """A name as it may be pasted into a statement: bare when plain and not reserved,
    quoted otherwise. For statements a person runs; the console's own use quote_ident()."""
    if _PLAIN_IDENT.match(name) and name not in _RESERVED:
        return name
    return quote_ident(name)


# --- Index definitions ----------------------------------------------------------------
# An index rebuild copies an index from the definition CockroachDB itself prints in
# crdb_internal.table_indexes.create_statement. The definition is parsed, checked
# against the catalog's own names, and put back together around quoted identifiers;
# only the part after the table name is kept verbatim.

_IDENT = r'(?:"(?:[^"]|"")+"|[A-Za-z_][A-Za-z0-9_$]*)'
_CREATE_INDEX = re.compile(
    r"^CREATE (?P<unique>UNIQUE )?(?P<kind>(?:INVERTED |VECTOR )?)INDEX "
    rf"(?P<name>{_IDENT}) ON (?P<schema>{_IDENT})\.(?P<table>{_IDENT}) "
    r"(?P<definition>\(.*)$",
    re.DOTALL,
)
_STORING = re.compile(r"\) STORING \((?P<cols>[^)]*)\)")
_PARTIAL = re.compile(r"\) WHERE ")


def unquote_ident(text: str) -> str:
    if text.startswith('"'):
        return text[1:-1].replace('""', '"')
    return text


@dataclass(frozen=True)
class IndexDefinition:
    unique: bool
    kind: str  # "", "INVERTED " or "VECTOR "
    name: str
    schema: str
    table: str
    definition: str  # columns onward, verbatim: "(a ASC) STORING (b) WHERE ..."

    @property
    def partial(self) -> bool:
        return bool(_PARTIAL.search(self.definition))

    @property
    def storing(self) -> list[str]:
        m = _STORING.search(self.definition)
        if not m:
            return []
        return [unquote_ident(c.strip()) for c in m.group("cols").split(",")]

    def same_shape(self, other: IndexDefinition) -> bool:
        """The same index on the same table, whatever its name."""
        return (self.unique, self.kind, self.schema, self.table, self.definition) == (
            other.unique,
            other.kind,
            other.schema,
            other.table,
            other.definition,
        )


def parse_create_index(statement: str) -> IndexDefinition:
    m = _CREATE_INDEX.match(statement)
    if not m:
        raise ValueError(f"not a CREATE INDEX statement this console can copy: {statement!r}")
    return IndexDefinition(
        unique=bool(m.group("unique")),
        kind=m.group("kind"),
        name=unquote_ident(m.group("name")),
        schema=unquote_ident(m.group("schema")),
        table=unquote_ident(m.group("table")),
        definition=m.group("definition"),
    )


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

# Schema version 2: local users, their sign-in sessions, the audit log of operator
# actions, and gates. Tasks gain gate_id; a task behind a closed gate is not ready.

SQL_CONTROL_DDL_USERS = """
CREATE TABLE IF NOT EXISTS users (
  name STRING PRIMARY KEY,
  password_hash STRING NOT NULL,
  role STRING NOT NULL CHECK (role IN ('viewer', 'operator', 'admin')),
  created_at TIMESTAMPTZ NOT NULL DEFAULT now()
)"""

# A session is stored as the SHA-256 of its token, never the token.
SQL_CONTROL_DDL_SESSIONS = """
CREATE TABLE IF NOT EXISTS sessions (
  token_hash STRING PRIMARY KEY,
  user_name STRING NOT NULL REFERENCES users (name) ON DELETE CASCADE,
  expires_at TIMESTAMPTZ NOT NULL
)"""

SQL_CONTROL_DDL_AUDIT = """
CREATE TABLE IF NOT EXISTS audit (
  id INT PRIMARY KEY DEFAULT unique_rowid(),
  ts TIMESTAMPTZ NOT NULL DEFAULT now(),
  actor STRING NOT NULL,
  action STRING NOT NULL,
  target STRING NOT NULL,
  detail JSONB NOT NULL DEFAULT '{}',
  INDEX audit_by_ts (ts, id)
)"""

SQL_CONTROL_DDL_GATES = """
CREATE TABLE IF NOT EXISTS gates (
  id UUID PRIMARY KEY DEFAULT gen_random_uuid(),
  run_id UUID NOT NULL REFERENCES runs (id),
  name STRING NOT NULL,
  kind STRING NOT NULL DEFAULT 'manual' CHECK (kind IN ('manual', 'automatic')),
  rule STRING,
  state STRING NOT NULL DEFAULT 'closed' CHECK (state IN ('closed', 'open')),
  opened_by STRING,
  opened_at TIMESTAMPTZ,
  UNIQUE (run_id, name)
)"""

SQL_CONTROL_DDL_TASK_GATE = (
    "ALTER TABLE tasks ADD COLUMN IF NOT EXISTS gate_id UUID REFERENCES gates (id)"
)

SQL_CONTROL_GET_SCHEMA_VERSION = "SELECT version FROM schema_version"
SQL_CONTROL_SET_SCHEMA_VERSION = "UPSERT INTO schema_version (singleton, version) VALUES (true, %s)"


# --- Control database: clusters, runs, tasks ------------------------------------------

SQL_CONTROL_INSERT_CLUSTER = (
    "INSERT INTO clusters (name, conn_secret_ref) VALUES (%s, %s) RETURNING id"
)
SQL_CONTROL_GET_CLUSTER = """
SELECT id, name, conn_secret_ref, profile, health_level FROM clusters WHERE id = %s"""
SQL_CONTROL_LIST_CLUSTERS = """
SELECT id, name, conn_secret_ref, profile, health_level FROM clusters ORDER BY name"""
SQL_CONTROL_SET_CLUSTER_PROFILE = "UPDATE clusters SET profile = %s WHERE id = %s"
SQL_CONTROL_INSERT_RUN = (
    "INSERT INTO runs (cluster_id, name, kind, policy) VALUES (%s, %s, %s, %s) RETURNING id"
)
SQL_CONTROL_INSERT_TASK = """
INSERT INTO tasks (run_id, kind, name, size_class, resource_keys, spec, priority)
VALUES (%s, %s, %s, %s, %s, %s, %s)
RETURNING id"""


SQL_CONTROL_GET_TASK = """
SELECT id, run_id, kind, name, size_class, resource_keys, spec, priority, state,
       desired_state, current_step, attempts, crdb_job_ids, started_at, finished_at
  FROM tasks
 WHERE id = %s"""

# Every task of a run, those that started first in the order they started: the
# controller pauses the most recently started task of a lane first.
SQL_CONTROL_LIST_RUN_TASKS = """
SELECT id, run_id, kind, name, size_class, resource_keys, spec, priority, state,
       desired_state, current_step, attempts, crdb_job_ids, started_at, finished_at
  FROM tasks
 WHERE run_id = %s
 ORDER BY started_at ASC NULLS LAST, priority DESC, id"""

SQL_CONTROL_SET_TASK_STEP = "UPDATE tasks SET current_step = %s, crdb_job_ids = %s WHERE id = %s"

SQL_CONTROL_FAIL_TASK = """
UPDATE tasks SET state = 'failed', last_error = %s, finished_at = now() WHERE id = %s"""

SQL_CONTROL_GET_RUN = "SELECT state, desired_state, policy FROM runs WHERE id = %s"
SQL_CONTROL_SET_RUN_POLICY = "UPDATE runs SET policy = %s WHERE id = %s"
SQL_CONTROL_SET_RUN_STATE = "UPDATE runs SET state = %s WHERE id = %s"
SQL_CONTROL_SET_RUN_DESIRED_STATE = "UPDATE runs SET desired_state = %s WHERE id = %s"
SQL_CONTROL_SET_CLUSTER_HEALTH = "UPDATE clusters SET health_level = %s WHERE id = %s"

SQL_CONTROL_SET_TASK_STATE = """
UPDATE tasks
   SET state = %s,
       started_at = CASE WHEN %s = 'running' THEN COALESCE(started_at, now()) ELSE started_at END,
       finished_at = CASE WHEN %s IN ('succeeded', 'failed', 'skipped', 'cancelled')
                          THEN now() ELSE finished_at END
 WHERE id = %s"""

SQL_CONTROL_SET_TASK_DESIRED_STATE = "UPDATE tasks SET desired_state = %s WHERE id = %s"

# A task is ready when it is pending, its gate (if any) is open, every task it depends
# on has succeeded, and no
# task in the same run that holds a resource key (running or paused) shares one of its
# keys. Highest priority first; the ID breaks ties so the order is stable.
SQL_CONTROL_LIST_READY_TASKS = """
SELECT t.id, t.run_id, t.kind, t.name, t.size_class, t.resource_keys, t.spec, t.priority, t.state,
       t.desired_state, t.current_step, t.attempts, t.crdb_job_ids, t.started_at, t.finished_at
  FROM tasks AS t
 WHERE t.run_id = %s
   AND t.state = 'pending'
   AND (t.gate_id IS NULL
        OR EXISTS (SELECT 1 FROM gates AS g WHERE g.id = t.gate_id AND g.state = 'open'))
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


# --- Control database: runs, users, sessions, audit, gates, health samples -----------

SQL_CONTROL_GET_RUN_INFO = """
SELECT id, cluster_id, name, kind, policy, state, desired_state, created_at
  FROM runs
 WHERE id = %s"""
SQL_CONTROL_LIST_RUNS = """
SELECT id, cluster_id, name, kind, policy, state, desired_state, created_at
  FROM runs
 WHERE %s::UUID IS NULL OR cluster_id = %s::UUID
 ORDER BY created_at DESC, id"""
# The dry-run approval: only a planned run can be approved, and only once.
SQL_CONTROL_APPROVE_RUN = (
    "UPDATE runs SET state = 'running' WHERE id = %s AND state = 'planned' RETURNING id"
)
SQL_CONTROL_RESUME_STOPPED_RUN = """
UPDATE runs SET state = 'running', desired_state = 'running'
 WHERE id = %s AND state = 'stopped'
RETURNING id
"""

SQL_CONTROL_INSERT_USER = "INSERT INTO users (name, password_hash, role) VALUES (%s, %s, %s)"
SQL_CONTROL_GET_USER = "SELECT name, password_hash, role FROM users WHERE name = %s"
SQL_CONTROL_LIST_USERS = "SELECT name, role FROM users ORDER BY name"

SQL_CONTROL_INSERT_SESSION = """
INSERT INTO sessions (token_hash, user_name, expires_at)
VALUES (%s, %s, now() + %s * INTERVAL '1 second')"""
SQL_CONTROL_SESSION_USER = """
SELECT u.name, u.role
  FROM sessions AS s
  JOIN users AS u ON u.name = s.user_name
 WHERE s.token_hash = %s AND s.expires_at > now()"""
SQL_CONTROL_DELETE_SESSION = "DELETE FROM sessions WHERE token_hash = %s"

SQL_CONTROL_INSERT_AUDIT = (
    "INSERT INTO audit (actor, action, target, detail) VALUES (%s, %s, %s, %s)"
)
SQL_CONTROL_LIST_AUDIT = """
SELECT ts, actor, action, target, detail FROM audit ORDER BY ts DESC, id DESC LIMIT %s"""

SQL_CONTROL_INSERT_GATE = """
INSERT INTO gates (run_id, name, kind, rule) VALUES (%s, %s, %s, %s) RETURNING id"""
SQL_CONTROL_SET_TASK_GATE = "UPDATE tasks SET gate_id = %s WHERE run_id = %s AND id = ANY(%s)"
SQL_CONTROL_GET_GATE = """
SELECT id, run_id, name, kind, rule, state, opened_by, opened_at FROM gates WHERE id = %s"""
SQL_CONTROL_LIST_GATES = """
SELECT id, run_id, name, kind, rule, state, opened_by, opened_at
  FROM gates
 WHERE run_id = %s
 ORDER BY name"""
SQL_CONTROL_OPEN_GATE = """
UPDATE gates SET state = 'open', opened_by = %s, opened_at = now()
 WHERE id = %s AND state = 'closed'
RETURNING id"""

SQL_CONTROL_INSERT_HEALTH_SAMPLE = """
UPSERT INTO health_samples (cluster_id, ts, node_id, metrics, level) VALUES (%s, %s, %s, %s, %s)"""
SQL_CONTROL_LIST_HEALTH_SAMPLES = """
SELECT cluster_id, ts, node_id, metrics, level
  FROM health_samples
 WHERE cluster_id = %s AND (%s::TIMESTAMPTZ IS NULL OR ts >= %s::TIMESTAMPTZ)
 ORDER BY ts, node_id
 LIMIT %s"""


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
       (metrics->>'sys.cpu.host.combined.percent-normalized')::FLOAT AS host_cpu,
       (metrics->>'sys.rss')::FLOAT AS rss,
       (metrics->>'sys.totalmem')::FLOAT AS total_mem,
       (metrics->>'sql.query.count')::FLOAT AS query_count,
       (metrics->>'sql.txn.contended.count')::FLOAT AS contended_count,
       (metrics->>'sql.service.latency-p50')::FLOAT AS p50_ns,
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


# --- Target cluster: what the controller watches --------------------------------------

# Schema changes in flight on every table of the cluster, ours included. A table with
# one the console did not start is locked until it ends. Needs no privilege beyond
# the tables' own visibility.
SQL_TARGET_SCHEMA_CHANGES = """
SELECT table_id, name, type, target_name, state
  FROM crdb_internal.schema_changes
 ORDER BY table_id"""

# Schema changes for the other-jobs line, on live tables only. A dropped table keeps its
# index mutations (direction DROP) in crdb_internal.schema_changes until its data is
# garbage-collected, hours later (measured on v25.4.0), and is no one's work now.
SQL_TARGET_OTHER_SCHEMA_CHANGES = """
SELECT sc.table_id, sc.name
  FROM crdb_internal.schema_changes AS sc
  JOIN crdb_internal.tables AS t ON t.table_id = sc.table_id
 WHERE t.drop_time IS NULL
 ORDER BY sc.table_id"""

# Running jobs that weigh on the cluster, for the UI's other-jobs line (needs VIEWJOB).
# The description is read only for statistics jobs, where it names the table: a backup
# job's description carries its storage URI, which can hold credentials. Schema changes
# are named by table from SQL_TARGET_OTHER_SCHEMA_CHANGES.
SQL_TARGET_OTHER_JOBS = """
SELECT job_id, job_type, status,
       CASE WHEN job_type IN ('AUTO CREATE STATS', 'AUTO CREATE PARTIAL STATS', 'CREATE STATS')
            THEN description END
  FROM crdb_internal.jobs
 WHERE status = 'running'
   AND job_type IN ('BACKUP', 'RESTORE', 'IMPORT', 'CHANGEFEED', 'ROW LEVEL TTL',
                    'AUTO CREATE STATS', 'AUTO CREATE PARTIAL STATS', 'CREATE STATS')
 ORDER BY job_id"""


# Backup schedules and backup jobs, for the controller to work around (controller.backups).
# Neither reads a schedule's command or a job's description: both carry the storage
# location, which can hold a credential. Recent finished jobs give each schedule's usual
# length. Both need the VIEWSYSTEMTABLE system privilege.
SQL_TARGET_BACKUP_SCHEDULES = """
SELECT id::STRING, label, schedule_status = 'ACTIVE',
       extract(epoch FROM next_run)::FLOAT8, backup_type = 'FULL'
  FROM [SHOW SCHEDULES FOR BACKUP]
 ORDER BY id"""

SQL_TARGET_BACKUP_JOBS = """
SELECT id, status, extract(epoch FROM created)::FLOAT8, extract(epoch FROM finished)::FLOAT8,
       CASE WHEN created_by_type = 'crdb_schedule' THEN created_by_id::STRING END
  FROM system.jobs
 WHERE job_type = 'BACKUP'
   AND (status = 'running' OR created > now() - INTERVAL '7 days')
 ORDER BY id"""


# --- Target cluster: index-rebuild planner --------------------------------------------
# Read-only catalog and statistics queries, run in the database being planned. None
# of them reads a customer table: sizes come from span statistics, which sum counters
# each range already keeps, and row counts only from existing table statistics.

SQL_PLANNER_LIST_TABLES = """
SELECT t.table_id,
       t.parent_id AS database_id,
       t.database_name,
       t.schema_name,
       t.name AS table_name,
       COALESCE(array_to_string(c.reloptions, ','), '') AS reloptions,
       s.estimated_row_count
  FROM crdb_internal.tables AS t
  LEFT JOIN pg_catalog.pg_class AS c ON c.oid = t.table_id::OID
  LEFT JOIN crdb_internal.table_row_statistics AS s ON s.table_id = t.table_id
 WHERE t.database_name = current_database()
   AND t.state = 'PUBLIC'
   AND t.drop_time IS NULL
 ORDER BY t.table_id"""

SQL_PLANNER_LIST_INDEXES = """
SELECT i.descriptor_id AS table_id,
       i.index_id,
       i.index_name,
       i.index_type,
       i.is_unique,
       i.is_inverted,
       i.is_sharded,
       i.visibility,
       i.create_statement
  FROM crdb_internal.table_indexes AS i
  JOIN crdb_internal.tables AS t ON t.table_id = i.descriptor_id
 WHERE t.database_name = current_database()
 ORDER BY i.descriptor_id, i.index_id"""

# One row per table (index_id NULL) and one per secondary index. Both come from
# crdb_internal.tenant_span_stats: the table form takes the database ID, the index
# form takes each index's key span. Needs the VIEWACTIVITY system privilege.
SQL_PLANNER_SPAN_STATS = """
WITH spans AS (
  SELECT i.descriptor_id AS table_id,
         i.index_id,
         crdb_internal.index_span(i.descriptor_id, i.index_id) AS span
    FROM crdb_internal.table_indexes AS i
    JOIN crdb_internal.tables AS t ON t.table_id = i.descriptor_id
   WHERE t.database_name = current_database()
     AND i.index_type = 'secondary'
)
SELECT spans.table_id,
       spans.index_id,
       (st.stats->'approximate_total_stats'->>'live_bytes')::INT8 AS live_bytes
  FROM spans
  JOIN crdb_internal.tenant_span_stats(ARRAY(SELECT (span[1], span[2]) FROM spans)) AS st
    ON st.start_key = spans.span[1]
UNION ALL
SELECT table_id, NULL, live_bytes
  FROM crdb_internal.tenant_span_stats(
         (SELECT id FROM crdb_internal.databases WHERE name = current_database())::INT8)
ORDER BY 1, 2"""

# Statement fingerprints that name an index with table@index. Fingerprints replace
# literals with placeholders, so the text carries no row values.
SQL_PLANNER_HINTED_QUERIES = """
SELECT DISTINCT metadata->>'query' AS query
  FROM crdb_internal.statement_statistics
 WHERE metadata->>'db' = current_database()
   AND app_name NOT LIKE '$ internal%'
   AND strpos(metadata->>'query', '@') > 0"""

# Foreign keys, from tables in any database, served by a unique index of this one: the
# index each one resolves to now. The "" catalog reaches every database; the plain
# crdb_internal views cover only the current one.
SQL_PLANNER_FOREIGN_KEYS = """
SELECT d.dependson_id AS table_id,
       d.dependson_index_id AS index_id,
       d.dependson_name AS constraint_name,
       r.database_name,
       r.schema_name,
       r.name AS table_name
  FROM "".crdb_internal.backward_dependencies AS d
  JOIN crdb_internal.tables AS t
    ON t.table_id = d.dependson_id
   AND t.database_name = current_database()
  JOIN "".crdb_internal.tables AS r ON r.table_id = d.descriptor_id
 WHERE d.dependson_type = 'fk'
 ORDER BY d.dependson_id, d.dependson_index_id, r.database_name, r.name"""

# Views and functions that name an index (t@idx or a FORCE_INDEX hint), in any database.
# Both show as type 'view'; dependedonby_index_id is 0 when no index is named. A view's
# name is in crdb_internal.tables; a function has none there (see SQL_FUNCTION_NAMES).
SQL_PLANNER_INDEX_DEPENDENTS = """
SELECT d.descriptor_id AS table_id,
       d.dependedonby_index_id AS index_id,
       d.dependedonby_id AS dependent_id,
       v.database_name,
       v.schema_name,
       v.name AS dependent_name
  FROM "".crdb_internal.forward_dependencies AS d
  JOIN crdb_internal.tables AS t
    ON t.table_id = d.descriptor_id
   AND t.database_name = current_database()
  LEFT JOIN "".crdb_internal.tables AS v ON v.table_id = d.dependedonby_id
 WHERE d.dependedonby_type = 'view'
   AND d.dependedonby_index_id > 0
 ORDER BY d.descriptor_id, d.dependedonby_index_id, d.dependedonby_id"""

# Every function's name, in any database, by descriptor ID; the caller picks the ones it
# needs. Read whole and on its own: on v25.4 a lookup by function_id in the "" catalog
# fails, joined with "empty database name" and filtered with an internal error.
SQL_FUNCTION_NAMES = """
SELECT function_id, database_name, schema_name, function_name
  FROM "".crdb_internal.create_function_statements"""

SQL_PLANNER_CLUSTER_AUTO_STATS = "SHOW CLUSTER SETTING sql.stats.automatic_collection.enabled"


# --- Target cluster: index-rebuild executor -------------------------------------------
# What the executor reads to find out how far a task already got. Every step starts
# with these, so a re-run after a crash picks up where the last run stopped.

SQL_CURRENT_DATABASE = "SELECT current_database()"

SQL_EXEC_TABLE_INDEXES = """
SELECT index_id, index_name, index_type, visibility, create_statement
  FROM crdb_internal.table_indexes
 WHERE descriptor_id = %s
 ORDER BY index_id"""

# Schema changes in flight on one table, including indexes still being built, which
# table_indexes does not list until they are public.
SQL_EXEC_SCHEMA_CHANGES = """
SELECT type, target_name, state, direction
  FROM crdb_internal.schema_changes
 WHERE table_id = %s"""

# The schema-change jobs whose description names an index; newest first. Used only to
# learn the ID of the job the console's own CREATE INDEX started.
SQL_EXEC_INDEX_JOBS = """
SELECT job_id, description, status
  FROM crdb_internal.jobs
 WHERE job_type = 'NEW SCHEMA CHANGE'
   AND strpos(description, %s) > 0
 ORDER BY created DESC"""

SQL_EXEC_TABLE_OPTIONS = """
SELECT COALESCE(array_to_string(reloptions, ','), '')
  FROM pg_catalog.pg_class
 WHERE oid = %s::OID"""

SQL_EXEC_STORE_SPACE = """
SELECT node_id, store_id, capacity, available
  FROM crdb_internal.kv_store_status
 ORDER BY node_id, store_id"""

# Statements that change the target. Identifiers are filled in only by the builder
# functions below, which quote every one of them; nothing else formats these.

# Foreign keys, from any database, pointing at one table: the referencing table, the
# constraint, and the index of this table each resolves to. Read before and after a
# DROP INDEX ... CASCADE in the same transaction, which already sees the drop's effect.
SQL_EXEC_INBOUND_FKS = """
SELECT d.descriptor_id,
       d.dependson_name,
       d.dependson_index_id,
       r.database_name,
       r.schema_name,
       r.name
  FROM "".crdb_internal.backward_dependencies AS d
  LEFT JOIN "".crdb_internal.tables AS r ON r.table_id = d.descriptor_id
 WHERE d.dependson_type = 'fk'
   AND d.dependson_id = %s
 ORDER BY d.descriptor_id, d.dependson_name"""

# Views and functions, from any database, that name one index of a table. A CASCADE
# would drop them, so their presence rules one out. Functions come back unnamed.
SQL_EXEC_INDEX_DEPENDENTS = """
SELECT d.dependedonby_id, v.database_name, v.schema_name, v.name
  FROM "".crdb_internal.forward_dependencies AS d
  LEFT JOIN "".crdb_internal.tables AS v ON v.table_id = d.dependedonby_id
 WHERE d.descriptor_id = %s
   AND d.dependedonby_type = 'view'
   AND d.dependedonby_index_id = %s
 ORDER BY d.dependedonby_id"""

SQL_CREATE_INDEX_COPY = "CREATE {unique}{kind}INDEX {name} ON {table} {definition}"
SQL_ALTER_INDEX_VISIBILITY = "ALTER INDEX {table}@{index} VISIBILITY {visibility}"
SQL_RENAME_INDEX = "ALTER INDEX {table}@{index} RENAME TO {new_name}"
SQL_DROP_INDEX = "DROP INDEX {table}@{index} RESTRICT"
# Only ever run by executor.drop_keeping_foreign_keys(), inside a transaction that checks
# every foreign key on the table survived it and rolls back otherwise.
SQL_DROP_INDEX_CASCADE = "DROP INDEX {table}@{index} CASCADE"
SQL_TABLE_AUTO_STATS_SET = (
    "ALTER TABLE {table} SET (sql_stats_automatic_collection_enabled = {value})"
)
SQL_TABLE_AUTO_STATS_RESET = "ALTER TABLE {table} RESET (sql_stats_automatic_collection_enabled)"

# The swap: both renames in one serializable transaction, in a session of the
# console's own where DDL does not commit the transaction around it. Readers then see
# the old index under the name or the new one, never neither.
SQL_SWAP_SESSION_SETUP = "SET autocommit_before_ddl = false"
SQL_BEGIN_SERIALIZABLE = "BEGIN TRANSACTION ISOLATION LEVEL SERIALIZABLE"
SQL_COMMIT = "COMMIT"
SQL_ROLLBACK = "ROLLBACK"

# --- Target cluster: preflight --------------------------------------------------------
# Read-only checks run as the console's own SQL user before a cluster is used. Each one
# is run on its own, so one the user may not run is reported and the rest still are.

SQL_PREFLIGHT_IDENTITY = (
    "SELECT current_user, current_database(), version(), pg_has_role('admin', 'MEMBER')"
)

# Session defaults as the console's user gets them, before the console changes any.
SQL_PREFLIGHT_SESSION = """
SELECT current_setting('autocommit_before_ddl'),
       current_setting('default_transaction_read_only'),
       current_setting('statement_timeout')"""

# has_system_privilege() counts privileges held through roles, and admin's.
SQL_PREFLIGHT_SYSTEM_PRIVILEGES = (
    "SELECT p, has_system_privilege(p) FROM unnest(%s::STRING[]) AS p ORDER BY p"
)

# CREATE and SELECT on every table of the current database, held directly, through a
# role, or by public. has_table_privilege() does not know CockroachDB's CREATE on a
# table, so the grants are read from information_schema instead. Only relations that
# can carry a secondary index count: tables and materialized views (relkind r and m).
# Sequences and views are left out: nothing is rebuilt on them, and CREATE has no
# effect on a sequence, so asking for it there could never be satisfied.
SQL_PREFLIGHT_TABLE_PRIVILEGES = """
SELECT t.table_id,
       t.schema_name,
       t.name,
       COALESCE(bool_or(p.privilege_type IN ('CREATE', 'ALL')), false) AS can_create,
       COALESCE(bool_or(p.privilege_type IN ('SELECT', 'ALL')), false) AS can_select,
       has_schema_privilege(t.schema_name, 'USAGE') AS can_use_schema
  FROM crdb_internal.tables AS t
  JOIN pg_catalog.pg_class AS c
    ON c.oid = t.table_id::OID
   AND c.relkind IN ('r', 'm')
  LEFT JOIN information_schema.table_privileges AS p
    ON p.table_catalog = t.database_name
   AND p.table_schema = t.schema_name
   AND p.table_name = t.name
   AND (p.grantee = current_user
        OR p.grantee = 'public'
        OR (p.grantee <> 'public' AND pg_has_role(p.grantee, 'MEMBER')))
 WHERE t.database_name = current_database()
   AND t.state = 'PUBLIC'
   AND t.drop_time IS NULL
 GROUP BY t.table_id, t.schema_name, t.name
 ORDER BY t.table_id"""

SQL_PREFLIGHT_BACKFILL_BUFFER = "SHOW CLUSTER SETTING schemachanger.backfiller.max_buffer_size"

# Backup schedules, for blackout windows. The command column is never read: it holds
# the backup's storage location, which can carry a cloud credential. Needs the
# VIEWSYSTEMTABLE system privilege.
SQL_PREFLIGHT_BACKUP_SCHEDULES = """
SELECT id::STRING, label, schedule_status, next_run, recurrence, backup_type
  FROM [SHOW SCHEDULES FOR BACKUP]
 ORDER BY id"""

# What preflight prints for an operator to run as an admin. The console never issues
# these; it has no privilege to. Filled in only by the builders below.
SQL_GRANT_SYSTEM_PRIVILEGE = "GRANT SYSTEM {privilege} TO {user};"
SQL_GRANT_TABLE_PRIVILEGES = "GRANT {privileges} ON TABLE {table} TO {user};"
SQL_GRANT_SCHEMA_TABLE_PRIVILEGES = "GRANT {privileges} ON ALL TABLES IN SCHEMA {schema} TO {user};"
SQL_GRANT_SCHEMA_USAGE = "GRANT USAGE ON SCHEMA {schema} TO {user};"
SQL_ALTER_ROLE_READ_WRITE = "ALTER ROLE {user} SET default_transaction_read_only = false;"

GRANTABLE_SYSTEM_PRIVILEGES = (
    "VIEWACTIVITY",
    "VIEWCLUSTERMETADATA",
    "VIEWCLUSTERSETTING",
    "VIEWJOB",
    "VIEWSYSTEMTABLE",
)
GRANTABLE_TABLE_PRIVILEGES = ("CREATE", "SELECT")


def _table_privileges(privileges: list[str]) -> str:
    unknown = set(privileges) - set(GRANTABLE_TABLE_PRIVILEGES)
    if unknown or not privileges:
        raise ValueError(f"not a table privilege preflight grants: {sorted(unknown)}")
    return ", ".join(p for p in GRANTABLE_TABLE_PRIVILEGES if p in privileges)


def grant_system_privilege(privilege: str, user: str) -> str:
    if privilege not in GRANTABLE_SYSTEM_PRIVILEGES:
        raise ValueError(f"not a system privilege preflight grants: {privilege!r}")
    return SQL_GRANT_SYSTEM_PRIVILEGE.format(privilege=privilege, user=sql_ident(user))


def grant_table_privileges(privileges: list[str], table: TableName, user: str) -> str:
    return SQL_GRANT_TABLE_PRIVILEGES.format(
        privileges=_table_privileges(privileges),
        table=".".join(sql_ident(p) for p in table),
        user=sql_ident(user),
    )


def grant_schema_table_privileges(
    privileges: list[str], database: str, schema: str, user: str
) -> str:
    return SQL_GRANT_SCHEMA_TABLE_PRIVILEGES.format(
        privileges=_table_privileges(privileges),
        schema=f"{sql_ident(database)}.{sql_ident(schema)}",
        user=sql_ident(user),
    )


def grant_schema_usage(database: str, schema: str, user: str) -> str:
    return SQL_GRANT_SCHEMA_USAGE.format(
        schema=f"{sql_ident(database)}.{sql_ident(schema)}", user=sql_ident(user)
    )


def alter_role_read_write(user: str) -> str:
    return SQL_ALTER_ROLE_READ_WRITE.format(user=sql_ident(user))


TableName = tuple[str, str, str]  # database, schema, table


def create_index_copy(definition: IndexDefinition, *, database: str, copy_name: str) -> str:
    """CREATE INDEX for a copy of `definition` named copy_name, on the fully qualified
    table the definition names."""
    return SQL_CREATE_INDEX_COPY.format(
        unique="UNIQUE " if definition.unique else "",
        kind=definition.kind,
        name=quote_ident(copy_name),
        table=qualified_name(database, definition.schema, definition.table),
        definition=definition.definition,
    )


def alter_index_visibility(table: TableName, index: str, visibility: float) -> str:
    if not 0.0 <= visibility <= 1.0:
        raise ValueError(f"visibility must be between 0 and 1: {visibility}")
    return SQL_ALTER_INDEX_VISIBILITY.format(
        table=qualified_name(*table), index=quote_ident(index), visibility=f"{visibility:.2f}"
    )


def rename_index(table: TableName, index: str, new_name: str) -> str:
    return SQL_RENAME_INDEX.format(
        table=qualified_name(*table), index=quote_ident(index), new_name=quote_ident(new_name)
    )


def drop_index(table: TableName, index: str) -> str:
    return SQL_DROP_INDEX.format(table=qualified_name(*table), index=quote_ident(index))


def drop_index_cascade(table: TableName, index: str) -> str:
    return SQL_DROP_INDEX_CASCADE.format(table=qualified_name(*table), index=quote_ident(index))


def set_table_auto_stats(table: TableName, enabled: bool) -> str:
    return SQL_TABLE_AUTO_STATS_SET.format(
        table=qualified_name(*table), value="true" if enabled else "false"
    )


def reset_table_auto_stats(table: TableName) -> str:
    return SQL_TABLE_AUTO_STATS_RESET.format(table=qualified_name(*table))
