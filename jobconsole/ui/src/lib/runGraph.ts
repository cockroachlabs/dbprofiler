// The run graph's layout: swim lanes as tracks, their slots as sub-tracks, one bar per
// table task at real times (queued ones at their estimated start) cut at its index
// boundaries, dependency edges across tracks, and the small lane as one band with a
// count. Pure, so it is tested without a DOM.
import type { Edge, Lanes, RunEvent, SizeClass, Task } from "../types";
import { SIZE_CLASSES } from "../types";
import { indexSegments, type Segment } from "./tableTask";

export interface Bar {
  task: Task;
  lane: SizeClass;
  slot: number;
  start: number;
  end: number;
  // Queued: placed at its estimated start, not a real time.
  estimated: boolean;
  // A table task's indexes, in the order it rebuilds them.
  segments: Segment[];
}

export interface LaneTrack {
  sizeClass: SizeClass;
  slots: number;
  band: boolean;
  // Tasks of the lane running and paused now. Halving a lane never stops work already
  // running, so these can exceed `current`, the limit on new admissions.
  running: number;
  paused: number;
  current: number;
  cap: number;
}

export interface Anchor {
  lane: SizeClass;
  slot: number;
  start: number;
  end: number;
}

export interface RunGraph {
  lanes: LaneTrack[];
  bars: Bar[];
  edges: { from: string; to: string }[];
  anchors: Record<string, Anchor>;
  smallBand: { total: number; running: number; steps: { t: number; count: number }[] };
  // Windows in which nothing starts, in milliseconds, as the controller reported them.
  blackouts: Window[];
  t0: number;
  t1: number;
}

export interface Window {
  start: number;
  end: number;
  label: string;
}

// The earliest start at or after `start` for a task of `length` that neither starts
// inside a blackout nor runs into one, as admission requires.
export function clearOfBlackouts(start: number, length: number, blackouts: Window[]): number {
  let t = start;
  for (let moved = true; moved; ) {
    moved = false;
    for (const b of blackouts) {
      if (t < b.end && t + length > b.start) {
        t = b.end;
        moved = true;
      }
    }
  }
  return t;
}

const DEFAULT_EST_SECONDS = 60;
const FINISHED = ["succeeded", "failed", "skipped", "cancelled"];

/** How long a health window lasts at its shortest, in seconds: between two of a
 * table's indexes, and after its last. */
export interface HealthWindows {
  between: number;
  final: number;
}

// The controller's defaults, used when the run does not say.
export const DEFAULT_HEALTH_WINDOWS: HealthWindows = { between: 60, final: 300 };

/** The windows a run's controller uses. A controller from before the two were split
 * reports one length, which it used for both. */
export function healthWindows(run: { health_window_seconds?: number; final_health_window_seconds?: number }): HealthWindows {
  const between = run.health_window_seconds ?? DEFAULT_HEALTH_WINDOWS.between;
  const final = run.final_health_window_seconds ?? run.health_window_seconds ?? DEFAULT_HEALTH_WINDOWS.final;
  return { between, final };
}

// A task's estimated length: its builds plus the health windows it holds, each at its
// shortest: all but the last between its indexes, the last after its final index.
const estimate = (w: HealthWindows) => (t: Task) => {
  const n = t.spec.health_windows ?? 0;
  const waits = n > 0 ? (n - 1) * w.between + w.final : 0;
  return ((t.spec.sizing?.est_seconds ?? DEFAULT_EST_SECONDS) + waits) * 1000;
};

interface Interval {
  start: number;
  end: number;
  estimated: boolean;
}

export function layoutRunGraph(
  tasks: Task[],
  edges: Edge[],
  lanes: Lanes,
  now: number,
  events: RunEvent[] = [],
  windows: HealthWindows = DEFAULT_HEALTH_WINDOWS,
  blackouts: Window[] = [],
): RunGraph {
  const estMs = estimate(windows);
  const byId = new Map(tasks.map((t) => [t.id, t]));
  const deps = new Map<string, string[]>();
  for (const e of edges) {
    if (!byId.has(e.task_id) || !byId.has(e.depends_on)) continue;
    deps.set(e.task_id, [...(deps.get(e.task_id) ?? []), e.depends_on]);
  }

  // Real times first.
  const iv = new Map<string, Interval>();
  for (const t of tasks) {
    if (!t.started_at) continue;
    const start = Date.parse(t.started_at);
    const end = t.finished_at ? Date.parse(t.finished_at) : Math.max(now, start + estMs(t));
    iv.set(t.id, { start, end, estimated: false });
  }

  // Queued tasks: simulate each lane's slots from when its running work should end.
  const slotFree: Record<SizeClass, number[]> = { huge: [], large: [], medium: [], small: [] };
  for (const cls of SIZE_CLASSES) {
    const running = tasks
      .filter((t) => t.size_class === cls && t.started_at && !t.finished_at)
      .map((t) => Math.max(now, Date.parse(t.started_at!) + estMs(t)));
    const width = Math.max(1, lanes.current[cls] ?? 1, running.length);
    slotFree[cls] = Array.from({ length: width }, (_, i) => running[i] ?? now);
  }
  let queued = tasks.filter((t) => !t.started_at && !FINISHED.includes(t.state));
  const better = (a: Task, b: Task) =>
    (a.state === "ready" ? 0 : 1) - (b.state === "ready" ? 0 : 1) || b.priority - a.priority || (a.id < b.id ? -1 : 1);
  while (queued.length) {
    const placeable = queued.filter((t) => (deps.get(t.id) ?? []).every((d) => iv.has(d) || !isQueued(byId.get(d)!)));
    // A cycle cannot be stored, but never loop forever on bad data.
    const next = (placeable.length ? placeable : queued).sort(better)[0];
    const slots = slotFree[next.size_class];
    let slot = 0;
    for (let i = 1; i < slots.length; i += 1) if (slots[i] < slots[slot]) slot = i;
    const depEnd = Math.max(now, ...(deps.get(next.id) ?? []).map((d) => iv.get(d)?.end ?? now));
    const start = clearOfBlackouts(Math.max(slots[slot], depEnd), estMs(next), blackouts);
    const end = start + estMs(next);
    slots[slot] = end;
    iv.set(next.id, { start, end, estimated: true });
    queued = queued.filter((t) => t !== next);
  }

  // Sub-tracks: the lowest slot free when each task starts.
  const bars: Bar[] = [];
  const anchors: Record<string, Anchor> = {};
  const used: Record<SizeClass, number> = { huge: 0, large: 0, medium: 0, small: 1 };
  for (const cls of SIZE_CLASSES) {
    const mine = tasks
      .filter((t) => t.size_class === cls && iv.has(t.id))
      .sort((a, b) => iv.get(a.id)!.start - iv.get(b.id)!.start || (a.id < b.id ? -1 : 1));
    const ends: number[] = [];
    for (const t of mine) {
      const { start, end, estimated } = iv.get(t.id)!;
      let slot = 0;
      if (cls !== "small") {
        slot = ends.findIndex((e) => e <= start);
        if (slot < 0) slot = ends.length;
        ends[slot] = end;
        bars.push({ task: t, lane: cls, slot, start, end, estimated, segments: indexSegments(t, events, start, end) });
      }
      anchors[t.id] = { lane: cls, slot, start, end };
    }
    if (cls !== "small") used[cls] = ends.length;
  }

  const smallIv = tasks.filter((t) => t.size_class === "small" && iv.has(t.id)).map((t) => iv.get(t.id)!);
  const delta = new Map<number, number>();
  for (const i of smallIv) {
    delta.set(i.start, (delta.get(i.start) ?? 0) + 1);
    delta.set(i.end, (delta.get(i.end) ?? 0) - 1);
  }
  let count = 0;
  const steps = [...delta.keys()]
    .sort((a, b) => a - b)
    .map((t) => {
      count += delta.get(t)!;
      return { t, count };
    });

  const all = [...iv.values()];
  const t0 = all.length ? Math.min(...all.map((i) => i.start)) : now;
  const t1 = all.length ? Math.max(...all.map((i) => i.end)) : now;

  return {
    lanes: SIZE_CLASSES.map((cls) => ({
      sizeClass: cls,
      slots: cls === "small" ? 1 : Math.max(1, lanes.current[cls] ?? 1, used[cls]),
      band: cls === "small",
      running: tasks.filter((t) => t.size_class === cls && t.state === "running").length,
      paused: tasks.filter((t) => t.size_class === cls && t.state === "paused").length,
      current: lanes.current[cls] ?? 0,
      cap: lanes.caps[cls] ?? 0,
    })),
    bars,
    edges: edges
      .filter((e) => anchors[e.task_id] && anchors[e.depends_on])
      // Within one sub-track the order already reads left to right; an arrow adds clutter.
      .filter((e) => {
        const a = anchors[e.depends_on];
        const b = anchors[e.task_id];
        return a.lane !== b.lane || a.slot !== b.slot;
      })
      .map((e) => ({ from: e.depends_on, to: e.task_id })),
    anchors,
    smallBand: {
      total: smallIv.length,
      running: tasks.filter((t) => t.size_class === "small" && (t.state === "running" || t.state === "paused")).length,
      steps,
    },
    blackouts,
    t0,
    t1,
  };
}

function isQueued(t: Task): boolean {
  return !t.started_at && !FINISHED.includes(t.state);
}
