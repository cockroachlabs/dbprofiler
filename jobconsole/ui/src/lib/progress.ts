import type { Task } from "../types";

export interface Progress {
  // Index rebuilds only.
  total: number;
  done: number;
  running: number;
  paused: number;
  failed: number;
  queued: number;
  skipped: number;
}

/** One overall status for the run: index rebuilds by state. The auto-stats table
 * settings around them are steps of a table's work, not counted. */
export function runProgress(tasks: Task[]): Progress {
  const p: Progress = {
    total: 0,
    done: 0,
    running: 0,
    paused: 0,
    failed: 0,
    queued: 0,
    skipped: 0,
  };
  for (const t of tasks) {
    if (t.spec.action === "stats_off" || t.spec.action === "stats_restore") continue;
    p.total += 1;
    if (t.state === "succeeded") p.done += 1;
    else if (t.state === "running") p.running += 1;
    else if (t.state === "paused") p.paused += 1;
    else if (t.state === "failed") p.failed += 1;
    else if (t.state === "pending" || t.state === "ready") p.queued += 1;
    else p.skipped += 1;
  }
  return p;
}
