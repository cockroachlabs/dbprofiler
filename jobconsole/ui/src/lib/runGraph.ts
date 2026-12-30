// The run graph's layout: swim lanes as tracks, their slots as sub-tracks, one bar per
// table task at real times (queued ones at their estimated start) cut at its index
// boundaries, dependency edges across tracks, and the small lane as one band with a
// count. Pure, so it is tested without a DOM.
import type { Edge, Lanes, RunEvent, SizeClass, Task } from "../types";
import { SIZE_CLASSES } from "../types";
import { indexSegments, position, type Segment } from "./tableTask";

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
  // When the last unfinished task should end; null when every task has finished.
  finish: number | null;
  // How much longer than the plan's estimates each lane's tables have taken in this run,
  // which the projection applies to the work still to come.
  pace: Pace;
}

export interface Pace {
  ratio: Record<SizeClass, number>;
  // Finished tables the ratio comes from; 0 when the lane has none and borrows the
  // other lanes' ratio (or the plan's estimates, 1).
  samples: Record<SizeClass, number>;
  // How many of the lane's tasks held a slot at once, on average, lately: holds, halved
  // lanes and backups keep it under the lane's limit. The projection runs this many.
  width: Record<SizeClass, number>;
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

// A task's estimated time in its lane slot: its builds plus the health windows between
// its indexes, each at its shortest. The window after its last index comes on top, with
// the slot already given back.
const slotEstimate = (w: HealthWindows) => (t: Task) => {
  const n = t.spec.health_windows ?? 0;
  return ((t.spec.sizing?.est_seconds ?? DEFAULT_EST_SECONDS) + Math.max(0, n - 1) * w.between) * 1000;
};
const finalWindowMs = (w: HealthWindows, t: Task) => ((t.spec.health_windows ?? 0) > 0 ? w.final * 1000 : 0);

// A pace needs this many tables finished under the controller now running before it
// stops counting tables from before its restart (other windows, other code). The time
// the run stood stopped is never counted.
const MIN_RECENT = 5;
// A lane's concurrency is measured over the time since the controller started, at most
// this far back, and at least this much of it.
const WIDTH_LOOKBACK_MS = 3 * 3600_000;
const WIDTH_MIN_SPAN_MS = 20 * 60_000;

/** When each task gave its lane slot back: the window after its last index began. */
function slotReleases(events: RunEvent[]): Map<string, number> {
  const out = new Map<string, number>();
  for (const e of events) {
    if (e.kind === "held_for_health_window" && e.task_id && e.detail.release_slot) out.set(e.task_id, Date.parse(e.ts));
  }
  return out;
}

/** How this run's finished tables compare with the plan: their time in a lane slot over
 * the estimate of it, per lane. Pauses, holds and backups are in it, as they will be in
 * the rest of the run. */
export function measurePace(
  tasks: Task[],
  events: RunEvent[],
  windows: HealthWindows = DEFAULT_HEALTH_WINDOWS,
  lanes?: Lanes,
  now: number = Date.now(),
): Pace {
  const est = slotEstimate(windows);
  const released = slotReleases(events);
  const restarts = events.filter((e) => e.kind === "controller_started").map((e) => Date.parse(e.ts));
  const since = restarts.length ? Math.max(...restarts) : -Infinity;
  const stops = stoppedSpans(events, now);
  const ratio = {} as Record<SizeClass, number>;
  const samples = {} as Record<SizeClass, number>;
  let pooledActual = 0;
  let pooledEst = 0;
  for (const cls of SIZE_CLASSES) {
    const done = tasks
      .filter((t) => t.size_class === cls && t.state === "succeeded" && t.started_at && t.finished_at)
      .map((t) => {
        const end = released.get(t.id) ?? Date.parse(t.finished_at!);
        const start = Date.parse(t.started_at!);
        return { end, actual: Math.max(0, end - start - overlap(stops, start, end)), est: est(t) };
      })
      .filter((x) => x.est > 0);
    const recent = done.filter((x) => x.end >= since);
    const use = recent.length >= MIN_RECENT ? recent : done;
    const actual = use.reduce((a, x) => a + x.actual, 0);
    const estimated = use.reduce((a, x) => a + x.est, 0);
    samples[cls] = use.length;
    ratio[cls] = use.length ? actual / estimated : NaN;
    pooledActual += actual;
    pooledEst += estimated;
  }
  const pooled = pooledEst > 0 ? pooledActual / pooledEst : 1;
  for (const cls of SIZE_CLASSES) if (!samples[cls]) ratio[cls] = pooled;
  return { ratio, samples, width: measureWidth(tasks, released, since, lanes, now) };
}

/** When the run stood stopped for a person: from each stop to the resume after it. */
function stoppedSpans(events: RunEvent[], now: number): [number, number][] {
  const spans: [number, number][] = [];
  let from: number | null = null;
  for (const e of events) {
    if (e.kind === "stopped" && from === null) from = Date.parse(e.ts);
    else if (e.kind === "run_resumed" && from !== null) {
      spans.push([from, Date.parse(e.ts)]);
      from = null;
    }
  }
  if (from !== null) spans.push([from, now]);
  return spans;
}

const overlap = (spans: [number, number][], a: number, b: number) =>
  spans.reduce((sum, [s, e]) => sum + Math.max(0, Math.min(b, e) - Math.max(a, s)), 0);

/** Each lane's average count of tasks holding a slot over the recent past, rounded, at
 * least one and at most its limit; the lane's current limit when there is too little
 * history to measure. */
function measureWidth(
  tasks: Task[],
  released: Map<string, number>,
  since: number,
  lanes: Lanes | undefined,
  now: number,
): Record<SizeClass, number> {
  const starts = tasks.filter((t) => t.started_at).map((t) => Date.parse(t.started_at!));
  const first = starts.length ? Math.min(...starts) : now;
  const from = Math.max(since, first, now - WIDTH_LOOKBACK_MS);
  const width = {} as Record<SizeClass, number>;
  for (const cls of SIZE_CLASSES) {
    const cap = lanes?.caps[cls] ?? Infinity;
    const fallback = Math.max(1, lanes?.current[cls] ?? 1);
    if (now - from < WIDTH_MIN_SPAN_MS) {
      width[cls] = fallback;
      continue;
    }
    let held = 0;
    for (const t of tasks) {
      if (t.size_class !== cls || !t.started_at) continue;
      const start = Date.parse(t.started_at);
      const end = released.get(t.id) ?? (t.finished_at ? Date.parse(t.finished_at) : now);
      held += Math.max(0, Math.min(end, now) - Math.max(start, from));
    }
    width[cls] = Math.min(cap, Math.max(1, Math.round(held / (now - from))));
  }
  return width;
}

interface Interval {
  start: number;
  end: number;
  estimated: boolean;
  // When it gives its lane slot back: after its last index, before its last window.
  slotEnd: number;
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
  const pace = measurePace(tasks, events, windows, lanes, now);
  const est = slotEstimate(windows);
  const slotMs = (t: Task) => est(t) * pace.ratio[t.size_class];
  const released = slotReleases(events);
  const byId = new Map(tasks.map((t) => [t.id, t]));
  const deps = new Map<string, string[]>();
  for (const e of edges) {
    if (!byId.has(e.task_id) || !byId.has(e.depends_on)) continue;
    deps.set(e.task_id, [...(deps.get(e.task_id) ?? []), e.depends_on]);
  }

  // Real times first. A task still in its lane has what is left of its indexes to go, at
  // the lane's pace; one waiting out its last window has only that window left.
  const iv = new Map<string, Interval>();
  for (const t of tasks) {
    if (!t.started_at) continue;
    const start = Date.parse(t.started_at);
    if (t.finished_at) {
      const end = Date.parse(t.finished_at);
      iv.set(t.id, { start, end, estimated: false, slotEnd: Math.min(end, released.get(t.id) ?? end) });
      continue;
    }
    const release = released.get(t.id);
    if (release !== undefined) {
      iv.set(t.id, { start, end: Math.max(now, release + finalWindowMs(windows, t)), estimated: false, slotEnd: release });
      continue;
    }
    const slotEnd = now + remainingSlotMs(t, events, windows, pace.ratio[t.size_class], now);
    iv.set(t.id, { start, end: slotEnd + finalWindowMs(windows, t), estimated: false, slotEnd });
  }

  // Queued tasks: simulate each lane's slots from when its running work gives them back.
  const slotFree: Record<SizeClass, number[]> = { huge: [], large: [], medium: [], small: [] };
  for (const cls of SIZE_CLASSES) {
    const holding = tasks
      .filter((t) => t.size_class === cls && t.started_at && !t.finished_at && !released.has(t.id))
      .map((t) => iv.get(t.id)!.slotEnd);
    // Running at its measured width: a slot opens when the lane holds fewer tasks than
    // that, so with more held now, the first opens at the end that brings it under.
    const width = Math.max(1, pace.width[cls]);
    const ends = holding.sort((a, b) => a - b).slice(Math.max(0, holding.length - width));
    slotFree[cls] = Array.from({ length: width }, (_, i) => ends[i] ?? now);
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
    const length = slotMs(next);
    const start = clearOfBlackouts(Math.max(slots[slot], depEnd), length, blackouts);
    const slotEnd = start + length;
    slots[slot] = slotEnd;
    iv.set(next.id, { start, end: slotEnd + finalWindowMs(windows, next), estimated: true, slotEnd });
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
  const open = tasks.filter((t) => !FINISHED.includes(t.state) && iv.has(t.id)).map((t) => iv.get(t.id)!.end);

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
    finish: open.length ? Math.max(...open) : null,
    pace,
  };
}

// A build past its paced estimate is not about to end: count this share of it as left.
const OVERRUN_LEFT = 0.1;

/** A running or paused task's time still in its lane slot, at the lane's pace: what is
 * left of the index it is on (its paced estimate less the time since that index began,
 * never under a tenth of it), the indexes after it, and the windows between them. */
function remainingSlotMs(t: Task, events: RunEvent[], windows: HealthWindows, ratio: number, now: number): number {
  const entries = t.spec.indexes ?? [];
  if (!entries.length) return slotEstimate(windows)(t) * ratio;
  const at = position(t);
  const est = (i: number) => (entries[i]?.sizing?.est_seconds ?? DEFAULT_EST_SECONDS) * 1000 * ratio;
  const previous = at > 0 ? events.filter((e) => e.task_id === t.id && e.kind === "step" && e.detail.step === `${at}:drop_old` && e.detail.done === true).pop() : undefined;
  const begun = previous ? Date.parse(previous.ts) : Date.parse(t.started_at ?? new Date(now).toISOString());
  const current = at < entries.length ? Math.max(est(at) - (now - begun), est(at) * OVERRUN_LEFT) : 0;
  let rest = 0;
  for (let i = at + 1; i < entries.length; i += 1) rest += est(i);
  const between = Math.max(0, (t.spec.health_windows ?? 0) - 1 - at) * windows.between * 1000 * ratio;
  return current + rest + between;
}

function isQueued(t: Task): boolean {
  return !t.started_at && !FINISHED.includes(t.state);
}
