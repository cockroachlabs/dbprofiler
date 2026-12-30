// A table task rebuilds a table's indexes one after another. Its steps are named
// "<n>:<step>" for the n-th index (from 1), with "stats_off" before them and
// "stats_restore" after them when the task turns the table's auto stats off
// (jobconsole/src/jobconsole/processors/index_rebuild/executor.py). Pure, so tested
// without a DOM.
import type { RunEvent, Task } from "../types";

export type IndexState = "done" | "running" | "paused" | "failed" | "queued" | "not_run";

export interface Segment {
  name: string;
  state: IndexState;
  start: number;
  end: number;
}

export interface RestoreWarning {
  task: Task;
  text: string;
  // What a person can run to put it back, when the console knows it exactly.
  statement: string | null;
}

const AUTO_STATS_OPTION = "sql_stats_automatic_collection_enabled";

export const indexNames = (t: Task): string[] => (t.spec.indexes ?? []).map((e) => e.index.name);

/** Which index the task's current step is on: 0-based, or the index count once every
 * index is done (the restore step). */
export function position(t: Task): number {
  const step = t.current_step;
  const count = indexNames(t).length;
  if (!step || step === "stats_off") return 0;
  if (step === "stats_restore") return count;
  const n = Number(step.split(":")[0]);
  return Number.isInteger(n) && n >= 1 ? Math.min(n - 1, count) : 0;
}

export function indexStates(t: Task): IndexState[] {
  const names = indexNames(t);
  if (t.state === "succeeded") return names.map(() => "done");
  if (t.state === "pending" || t.state === "ready") return names.map(() => "queued");
  const at = position(t);
  const here: IndexState =
    t.state === "running" ? "running" : t.state === "paused" ? "paused" : t.state === "failed" ? "failed" : "not_run";
  const after: IndexState = t.state === "running" || t.state === "paused" ? "queued" : "not_run";
  return names.map((_, i) => (i < at ? "done" : i === at ? here : after));
}

export function stepLabel(t: Task): string {
  const step = t.current_step;
  if (!step) return "";
  if (step === "stats_off") return "auto stats off";
  if (step === "stats_restore") return "restore auto stats";
  const [n, name] = step.split(":");
  const names = indexNames(t);
  const i = Number(n) - 1;
  return names[i] ? `${names[i]} (${i + 1} of ${names.length}): ${name}` : step;
}

const isStep = (e: RunEvent, t: Task, step: string) =>
  e.task_id === t.id && e.kind === "step" && e.detail.step === step && e.detail.done === true;

/** The bar of a table task cut into its indexes. A finished index ends when its last
 * step finished; the indexes still to come share what is left of the bar by their
 * estimates. */
export function indexSegments(t: Task, events: RunEvent[], start: number, end: number): Segment[] {
  const entries = t.spec.indexes ?? [];
  const states = indexStates(t);
  const clamp = (x: number) => Math.min(end, Math.max(start, x));
  const ends: (number | null)[] = entries.map((_, i) => {
    if (states[i] !== "done") return null;
    const last = events.filter((e) => isStep(e, t, `${i + 1}:drop_old`)).pop();
    return last ? clamp(Date.parse(last.ts)) : null;
  });
  const segments: Segment[] = [];
  let from = start;
  entries.forEach((entry, i) => {
    let to = ends[i];
    if (to === null) {
      // Share what is left of the bar by estimate, up to the next known boundary.
      const next = ends.findIndex((x, j) => j > i && x !== null);
      const stop = next >= 0 ? (ends[next] as number) : end;
      const rest = entries.slice(i, next >= 0 ? next : entries.length);
      const weights = rest.map((e) => Math.max(1, e.sizing?.est_seconds ?? 1));
      const total = weights.reduce((a, b) => a + b, 0);
      to = from + ((stop - from) * weights[0]) / total;
    }
    to = Math.max(from, to);
    segments.push({ name: entry.index.name, state: states[i], start: from, end: to });
    from = to;
  });
  return segments;
}

/** Tables the console may have left changed: a restore that failed and has not been
 * followed by one that worked. The auto-stats case gives the exact statement to run. */
export function restoreWarnings(tasks: Task[], events: RunEvent[]): RestoreWarning[] {
  const sorted = [...events].sort((a, b) => Date.parse(a.ts) - Date.parse(b.ts));
  const out: RestoreWarning[] = [];
  for (const t of tasks) {
    let statsOff = false;
    let left: string[] | null = null;
    for (const e of sorted) {
      if (e.task_id !== t.id) continue;
      if (isStep(e, t, "stats_off")) statsOff = true;
      else if (e.kind === "restored" || isStep(e, t, "stats_restore")) left = null;
      else if (e.kind === "restore_failed") {
        // Without a list, the whole restore failed: assume everything is left.
        const listed = e.detail.left;
        left = Array.isArray(listed) ? listed.map(String) : ["auto stats", "index visibility"];
      }
    }
    if (!left) continue;
    const table = t.spec.table ?? t.name;
    const stats = t.spec.auto_stats;
    for (const what of left) {
      if (what === "auto stats") {
        if (!stats?.turn_off || !statsOff) continue;
        const statement =
          stats.restore === "reset"
            ? `ALTER TABLE ${table} RESET (${AUTO_STATS_OPTION});`
            : `ALTER TABLE ${table} SET (${AUTO_STATS_OPTION} = ${stats.restore});`;
        out.push({ task: t, text: `Automatic statistics may still be off on ${table}.`, statement });
      } else {
        out.push({ task: t, text: `Could not put back ${what} on ${table}; check it by hand.`, statement: null });
      }
    }
  }
  return out;
}
