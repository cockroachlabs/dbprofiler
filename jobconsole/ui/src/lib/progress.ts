import type { Task } from "../types";
import { indexStates } from "./tableTask";

export interface Progress {
  // Table tasks; every other count is of index rebuilds.
  tables: number;
  total: number;
  done: number;
  running: number;
  paused: number;
  failed: number;
  queued: number;
  // Not run: its table task was cancelled, or failed at an earlier index.
  skipped: number;
}

/** One overall status for the run: index rebuilds by state, across every table task.
 * The auto-stats setting around a table's rebuilds is a step of its task, not counted. */
export function runProgress(tasks: Task[]): Progress {
  const p: Progress = { tables: 0, total: 0, done: 0, running: 0, paused: 0, failed: 0, queued: 0, skipped: 0 };
  for (const t of tasks) {
    p.tables += 1;
    for (const s of indexStates(t)) {
      p.total += 1;
      if (s === "done") p.done += 1;
      else if (s === "running") p.running += 1;
      else if (s === "paused") p.paused += 1;
      else if (s === "failed") p.failed += 1;
      else if (s === "queued") p.queued += 1;
      else p.skipped += 1;
    }
  }
  return p;
}
