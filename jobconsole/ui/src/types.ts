// The shapes the API returns (jobconsole/src/jobconsole/service.py). Times are ISO 8601.

export type Level = "green" | "hold" | "pause" | "stop";
export type SizeClass = "small" | "medium" | "large" | "huge";
export const SIZE_CLASSES: SizeClass[] = ["huge", "large", "medium", "small"];

export type Role = "viewer" | "operator" | "admin";

export interface Me {
  name: string;
  role: Role;
}

export interface Cluster {
  id: string;
  name: string;
  health_level: Level | null;
}

export interface Lanes {
  caps: Record<SizeClass, number>;
  current: Record<SizeClass, number>;
}

export interface Thresholds {
  cpu: { hold: number; pause: number };
  memory: { hold: number; pause: number };
  io: { hold: number; pause: number };
  disk_free_floor: number;
  p99_limit_seconds: number | null;
  p99_hold_share: number;
}

export type RunState = "planned" | "running" | "stopped" | "cancelled" | "finished";
export type RunDesired = "running" | "held" | "paused" | "cancelled";

export interface Run {
  id: string;
  cluster_id: string;
  name: string;
  kind: string;
  policy: { database?: string } & Record<string, unknown>;
  state: RunState;
  desired_state: RunDesired | null;
  created_at: string;
  task_counts?: Record<string, number>;
  health_level?: Level | null;
  cluster_name?: string;
  lanes?: Lanes;
  thresholds?: Thresholds;
  // Seconds of continuous green a health window lasts at its shortest: between two of a
  // table's indexes, and after its last.
  health_window_seconds?: number;
  final_health_window_seconds?: number;
  /** Windows in which nothing starts (full backups), epoch seconds, not yet ended. */
  blackouts?: { start: number; end: number; label: string }[];
}

export type TaskState =
  | "pending"
  | "ready"
  | "running"
  | "paused"
  | "succeeded"
  | "failed"
  | "skipped"
  | "cancelled";

export interface Sizing {
  size_class: SizeClass;
  work_bytes: number;
  est_seconds: number;
  reason: string;
  disk_bytes?: number;
  backfill?: boolean;
}

// One index of a table task, in the order the task rebuilds them.
export interface IndexEntry {
  index: { name: string; visibility: number } & Record<string, unknown>;
  sizing?: Sizing;
}

export interface TaskSpec extends Record<string, unknown> {
  action?: string;
  table?: string;
  sizing?: Sizing;
  indexes?: IndexEntry[];
  auto_stats?: { turn_off: boolean; restore: "reset" | "true" | "false" | null };
  // Health windows the task holds between its steps (planner); older plans lack it.
  health_windows?: number;
}

export interface Task {
  id: string;
  run_id: string;
  name: string;
  kind: string;
  size_class: SizeClass;
  state: TaskState;
  desired_state: "running" | "paused" | "cancelled" | null;
  current_step: string | null;
  attempts: number;
  crdb_job_ids: number[];
  resource_keys: string[];
  priority: number;
  spec: TaskSpec;
  started_at: string | null;
  finished_at: string | null;
}

export interface Edge {
  task_id: string;
  depends_on: string;
}

export interface RunEvent {
  run_id: string;
  task_id: string | null;
  ts: string;
  actor: string;
  kind: string;
  detail: Record<string, unknown>;
}

export interface Gate {
  id: string;
  run_id: string;
  name: string;
  kind: "manual" | "automatic";
  rule: string | null;
  state: "open" | "closed";
  opened_by: string | null;
  opened_at: string | null;
}

// One node's reading. The metrics keys the UI draws; any may be missing.
export interface SampleMetrics {
  qps?: number;
  p50_seconds?: number;
  p99_seconds?: number;
  cpu_fraction?: number;
  memory_fraction?: number;
  io_overload?: number;
  disk_free_fraction?: number;
}

export interface HealthSample {
  cluster_id: string;
  ts: string;
  node_id: number;
  metrics: SampleMetrics;
  level: Level;
}

export interface Plan {
  text: string;
  tasks: number;
  warnings: string[];
  notes: string[];
}

export interface OtherJobs {
  line: string;
  groups: { kind: string; text: string; count: number; tables: string[] }[];
  checked_at: string;
  /** Why the last read failed; null when it worked. */
  problem?: "unreachable" | "privilege" | "query" | null;
  /** The last reading that worked, when this one failed. */
  last_seen?: { line: string; checked_at: string } | null;
}
