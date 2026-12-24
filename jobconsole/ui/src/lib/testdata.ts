// Small builders for the unit tests. Synthetic names only.
import type { RunEvent, Run, Task, TaskState, SizeClass } from "../types";

export const T0 = Date.parse("2026-12-22T12:00:00Z");
export const at = (seconds: number) => new Date(T0 + seconds * 1000).toISOString();

let n = 0;
// A table task. `indexes` names its indexes (one by default), with `est` split evenly
// between them unless `indexEst` gives each its own estimate; `turnOff` adds the
// auto-stats steps around them.
export function task(
  p: Partial<Task> & {
    est?: number;
    indexes?: string[];
    indexEst?: number[];
    turnOff?: boolean;
    restore?: "reset" | "true";
  } = {},
): Task {
  n += 1;
  const size: SizeClass = p.size_class ?? "large";
  const { est, indexes, indexEst, turnOff, restore, ...rest } = p;
  const names = indexes ?? [`idx${n}`];
  const total = est ?? 100;
  const each = indexEst ?? names.map(() => total / names.length);
  return {
    id: `t${n}`,
    run_id: "r1",
    name: `rebuild ${names.length} index${names.length === 1 ? "" : "es"} on app.public.t${n}`,
    kind: "index_rebuild",
    size_class: size,
    state: "pending" as TaskState,
    desired_state: null,
    current_step: null,
    attempts: 0,
    crdb_job_ids: [],
    resource_keys: [`table:${n}`],
    priority: 0,
    spec: {
      action: "rebuild_table",
      table: `app.public.t${n}`,
      indexes: names.map((name, i) => ({
        index: { name, visibility: 1 },
        sizing: { size_class: size, work_bytes: 1, est_seconds: each[i], reason: "r" },
      })),
      auto_stats: turnOff ? { turn_off: true, restore: restore ?? "reset" } : { turn_off: false, restore: null },
      sizing: { size_class: size, work_bytes: 1, est_seconds: total, reason: "r" },
    },
    started_at: null,
    finished_at: null,
    ...rest,
  };
}

export function run(p: Partial<Run> = {}): Run {
  return {
    id: "r1",
    cluster_id: "c1",
    name: "rebuild app",
    kind: "index_rebuild",
    policy: { database: "app" },
    state: "running",
    desired_state: null,
    created_at: at(0),
    health_level: "green",
    lanes: {
      caps: { huge: 1, large: 2, medium: 4, small: 8 },
      current: { huge: 1, large: 1, medium: 2, small: 4 },
    },
    thresholds: {
      cpu: { hold: 0.8, pause: 0.9 },
      memory: { hold: 0.8, pause: 0.9 },
      io: { hold: 0.5, pause: 1.0 },
      disk_free_floor: 0.2,
      p99_limit_seconds: null,
      p99_hold_share: 0.8,
    },
    ...p,
  };
}

export function event(kind: string, seconds: number, detail = {}, p: Partial<RunEvent> = {}): RunEvent {
  return { run_id: "r1", task_id: null, ts: at(seconds), actor: "controller", kind, detail, ...p };
}
