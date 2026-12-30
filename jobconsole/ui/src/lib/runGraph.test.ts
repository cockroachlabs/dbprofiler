import { describe, expect, it } from "vitest";
import { clearOfBlackouts, healthWindows, layoutRunGraph, measurePace } from "./runGraph";
import { T0, at, event, run, task } from "./testdata";

const lanes = run().lanes!;
const NOW = T0 + 1000 * 1000;

describe("layoutRunGraph", () => {
  it("puts finished and running tasks at their real times", () => {
    const done = task({ state: "succeeded", started_at: at(0), finished_at: at(300) });
    const running = task({ state: "running", started_at: at(500), est: 200 });
    const g = layoutRunGraph([done, running], [], lanes, NOW);
    const byId = Object.fromEntries(g.bars.map((b) => [b.task.id, b]));
    expect([byId[done.id].start, byId[done.id].end]).toEqual([T0, T0 + 300_000]);
    // The finished task took 3x its estimate, so the running one is paced the same: 600 s,
    // 500 s of which have passed.
    expect([byId[running.id].start, byId[running.id].end]).toEqual([T0 + 500_000, NOW + 100_000]);
    expect(g.pace.ratio.large).toBe(3);
    expect(g.finish).toBe(NOW + 100_000);
    expect(byId[running.id].estimated).toBe(false);
  });

  it("gives overlapping tasks of a lane separate slots, and reuses a free slot", () => {
    const a = task({ state: "succeeded", started_at: at(0), finished_at: at(100) });
    const b = task({ state: "succeeded", started_at: at(50), finished_at: at(150) });
    const c = task({ state: "succeeded", started_at: at(120), finished_at: at(200) });
    const g = layoutRunGraph([a, b, c], [], lanes, NOW);
    const slot = Object.fromEntries(g.bars.map((x) => [x.task.id, x.slot]));
    expect([slot[a.id], slot[b.id], slot[c.id]]).toEqual([0, 1, 0]);
    expect(g.lanes.find((l) => l.sizeClass === "large")!.slots).toBe(2);
  });

  it("puts queued tasks at their estimated start, after the lane frees a slot", () => {
    // Large lane runs 1 at a time now; the running task is due to end at 600 s.
    const running = task({ state: "running", started_at: at(0), est: 600 });
    const next = task({ state: "ready", est: 300, priority: 5 });
    const after = task({ state: "pending", est: 100, priority: 1 });
    const g = layoutRunGraph([running, next, after], [], lanes, T0 + 100_000);
    const byId = Object.fromEntries(g.bars.map((b) => [b.task.id, b]));
    expect(byId[next.id]).toMatchObject({ start: T0 + 600_000, end: T0 + 900_000, estimated: true });
    expect(byId[after.id]).toMatchObject({ start: T0 + 900_000, end: T0 + 1_000_000 });
  });

  it("a queued task never starts before what it depends on ends", () => {
    const dep = task({ state: "running", size_class: "huge", started_at: at(0), est: 1000 });
    const child = task({ state: "pending", size_class: "medium", est: 10 });
    const g = layoutRunGraph([dep, child], [{ task_id: child.id, depends_on: dep.id }], lanes, T0);
    const byId = Object.fromEntries(g.bars.map((b) => [b.task.id, b]));
    expect(byId[child.id].start).toBe(T0 + 1_000_000);
    expect(g.edges).toEqual([{ from: dep.id, to: child.id }]);
  });

  it("draws the small lane as one band with a count, not per task", () => {
    const s1 = task({ size_class: "small", state: "succeeded", started_at: at(0), finished_at: at(10) });
    const s2 = task({ size_class: "small", state: "succeeded", started_at: at(5), finished_at: at(20) });
    const g = layoutRunGraph([s1, s2], [], lanes, NOW);
    expect(g.bars).toEqual([]);
    expect(g.smallBand.total).toBe(2);
    expect(g.smallBand.running).toBe(0);
    expect(g.smallBand.steps).toEqual([
      { t: T0, count: 1 },
      { t: T0 + 5000, count: 2 },
      { t: T0 + 10_000, count: 1 },
      { t: T0 + 20_000, count: 0 },
    ]);
    expect(g.lanes.find((l) => l.sizeClass === "small")).toMatchObject({ band: true, slots: 1 });
  });

  it("counts small tasks running now, even one past its estimate", () => {
    const late = task({ size_class: "small", state: "running", started_at: at(0), est: 10 });
    const paused = task({ size_class: "small", state: "paused", started_at: at(5), est: 10 });
    const g = layoutRunGraph([late, paused], [], lanes, NOW);
    expect(g.smallBand.running).toBe(2);
  });

  it("counts each lane's running and paused tasks apart from its limit", () => {
    // Halving a lane never stops work already running, so running can exceed the limit.
    const m = [0, 1, 2].map((i) => task({ size_class: "medium", state: "running", started_at: at(i), est: 100 }));
    const held = task({ size_class: "medium", state: "paused", started_at: at(3), est: 100 });
    const done = task({ size_class: "medium", state: "succeeded", started_at: at(0), finished_at: at(1) });
    const g = layoutRunGraph([...m, held, done], [], lanes, NOW);
    expect(g.lanes.find((l) => l.sizeClass === "medium")).toMatchObject({ running: 3, paused: 1, current: 2, cap: 4 });
    expect(g.lanes.find((l) => l.sizeClass === "huge")).toMatchObject({ running: 0, paused: 0 });
  });

  it("the next task of a lane starts when the one before gives its slot back, before its last window", () => {
    const queued = task({ state: "pending", est: 100 });
    queued.spec.health_windows = 2;
    const running = task({ state: "running", started_at: at(0), est: 100 });
    running.spec.health_windows = 1;
    const g = layoutRunGraph([queued, running], [], lanes, T0, [], { between: 300, final: 300 });
    const byId = Object.fromEntries(g.bars.map((b) => [b.task.id, b]));
    expect(byId[running.id].end).toBe(T0 + 400_000);
    // Large runs one at a time, but the running task frees its slot at 100 s, when its
    // last window begins. The queued one: 100 s building, one window between, one after.
    expect([byId[queued.id].start, byId[queued.id].end]).toEqual([T0 + 100_000, T0 + 800_000]);
  });

  it("an estimate counts short windows between a table's indexes and a long one after its last", () => {
    const queued = task({ state: "pending", est: 100 });
    queued.spec.health_windows = 3;
    const running = task({ state: "running", started_at: at(0), est: 100 });
    running.spec.health_windows = 1;
    const g = layoutRunGraph([queued, running], [], lanes, T0, [], { between: 60, final: 300 });
    const byId = Object.fromEntries(g.bars.map((b) => [b.task.id, b]));
    expect(byId[running.id].end).toBe(T0 + 400_000); // its one window is its last
    // 100 s of building, two 60 s windows between, one 300 s after.
    expect([byId[queued.id].start, byId[queued.id].end]).toEqual([T0 + 100_000, T0 + 620_000]);
  });

  it("reads the run's windows, and one length for both from an older controller", () => {
    expect(healthWindows({})).toEqual({ between: 60, final: 300 });
    expect(healthWindows({ health_window_seconds: 60, final_health_window_seconds: 300 })).toEqual({ between: 60, final: 300 });
    expect(healthWindows({ health_window_seconds: 15 })).toEqual({ between: 15, final: 15 });
  });

  it("a task waiting out its last window holds no slot: the next huge task starts now", () => {
    const H = { between: 60, final: 300 };
    const last = task({ size_class: "huge", state: "running", started_at: at(0), current_step: "1:swap", est: 1000 });
    last.spec.health_windows = 1;
    const next = task({ size_class: "huge", state: "ready", est: 500 });
    const events = [event("held_for_health_window", 900, { release_slot: true, seconds: 300 }, { task_id: last.id })];
    const g = layoutRunGraph([last, next], [], lanes, T0 + 950_000, events, H);
    const byId = Object.fromEntries(g.bars.map((b) => [b.task.id, b]));
    expect(byId[last.id].end).toBe(T0 + 1_200_000); // its window: 900 s + 300 s
    expect(byId[next.id].start).toBe(T0 + 950_000);
    expect(g.finish).toBe(T0 + 950_000 + 500_000);
  });

  it("paces each lane by its own finished tables, preferring those since the controller started", () => {
    const old = [0, 1, 2, 3, 4].map((i) => task({ state: "succeeded", started_at: at(i * 1000), finished_at: at(i * 1000 + 400), est: 100 }));
    const recent = [5, 6, 7, 8, 9].map((i) => task({ state: "succeeded", started_at: at(i * 1000), finished_at: at(i * 1000 + 200), est: 100 }));
    const restart = event("controller_started", 4999, {});
    const both = measurePace([...old, ...recent], [restart]);
    expect(both.ratio.large).toBe(2); // the five since the restart
    expect(both.samples.large).toBe(5);
    const few = measurePace([...old, recent[0]], [restart]);
    expect(few.ratio.large).toBeCloseTo(2200 / 600); // too few since: all of them
    // A lane with none finished borrows the others' pace.
    expect(both.ratio.huge).toBe(2);
    expect(both.samples.huge).toBe(0);
    expect(measurePace([], []).ratio.small).toBe(1);
  });

  it("runs each lane at the concurrency it has held lately, not its limit", () => {
    const wide = { caps: { huge: 1, large: 4, medium: 4, small: 16 }, current: { huge: 1, large: 4, medium: 4, small: 16 } };
    const now = T0 + 3600_000;
    // Over the last hour two large tasks held slots, never four.
    const a = task({ state: "succeeded", started_at: at(0), finished_at: at(3600), est: 3600 });
    const b = task({ state: "running", started_at: at(0), est: 7200 });
    const queued = [0, 1, 2].map(() => task({ state: "pending", est: 600 }));
    const g = layoutRunGraph([a, b, ...queued], [], wide, now);
    expect(g.pace.width.large).toBe(2);
    const starts = queued.map((t) => g.anchors[t.id].start).sort((x, y) => x - y);
    expect(starts).toEqual([now, now + 600_000, now + 1_200_000]); // one slot free beside b
  });

  it("leaves the time the run stood stopped out of the pace", () => {
    const t = task({ state: "succeeded", started_at: at(0), finished_at: at(1000), est: 100 });
    const events = [event("stopped", 200, {}), event("run_resumed", 900, {})];
    expect(measurePace([t], events).ratio.large).toBe(3); // 1000 s less 700 s stopped
  });

  it("has no finish once every task has finished", () => {
    const g = layoutRunGraph([task({ state: "succeeded", started_at: at(0), finished_at: at(10) })], [], lanes, NOW);
    expect(g.finish).toBeNull();
  });

  it("leaves out an edge between tasks in the same sub-track: left to right already says it", () => {
    const off = task({ size_class: "huge", state: "succeeded", started_at: at(0), finished_at: at(5) });
    const build = task({ size_class: "huge", state: "succeeded", started_at: at(5), finished_at: at(50) });
    const other = task({ size_class: "large", state: "running", started_at: at(60), est: 100 });
    const edges = [
      { task_id: build.id, depends_on: off.id },
      { task_id: other.id, depends_on: build.id },
    ];
    const g = layoutRunGraph([off, build, other], edges, lanes, NOW);
    expect(g.edges).toEqual([{ from: build.id, to: other.id }]);
  });

  it("an edge to or from a small task attaches to the band", () => {
    const s = task({ size_class: "small", state: "succeeded", started_at: at(0), finished_at: at(10) });
    const big = task({ state: "succeeded", started_at: at(10), finished_at: at(50) });
    const g = layoutRunGraph([s, big], [{ task_id: big.id, depends_on: s.id }], lanes, NOW);
    expect(g.edges).toEqual([{ from: s.id, to: big.id }]);
    expect(g.anchors[s.id]).toEqual({ lane: "small", slot: 0, start: T0, end: T0 + 10_000 });
  });

  it("never fewer sub-tracks than the lane's current concurrency, and spans the whole run", () => {
    const g = layoutRunGraph([task({ state: "pending", est: 50 })], [], lanes, T0);
    expect(g.lanes.map((l) => [l.sizeClass, l.slots])).toEqual([
      ["huge", 1],
      ["large", 1],
      ["medium", 2],
      ["small", 1],
    ]);
    expect([g.t0, g.t1]).toEqual([T0, T0 + 50_000]);
  });

  it("cuts each table's bar at its index boundaries, from the step events", () => {
    const t = task({ indexes: ["a", "b"], state: "running", current_step: "2:create_copy", started_at: at(0), est: 400 });
    const events = [event("step", 300, { step: "1:drop_old", done: true }, { task_id: t.id })];
    const g = layoutRunGraph([t], [], lanes, T0 + 350_000, events);
    expect(g.bars[0].segments.map((s) => [s.name, s.state, s.start, s.end])).toEqual([
      ["a", "done", T0, T0 + 300_000],
      ["b", "running", T0 + 300_000, T0 + 500_000], // its 200 s estimate, from when it began
    ]);
  });

  it("finished tasks that never ran (skipped or cancelled before start) are left out", () => {
    const g = layoutRunGraph([task({ state: "skipped" }), task({ state: "cancelled" })], [], lanes, T0);
    expect(g.bars).toEqual([]);
  });
});

describe("blackouts in the projection", () => {
  const H = 3600_000;
  it("moves a queued task past a blackout it would start in or run into", () => {
    const b = [{ start: 10 * H, end: 11 * H, label: "full backup" }];
    expect(clearOfBlackouts(8 * H, H, b)).toBe(8 * H); // ends 9 h: clear
    expect(clearOfBlackouts(9.5 * H, H, b)).toBe(11 * H); // would run into it
    expect(clearOfBlackouts(10.5 * H, H, b)).toBe(11 * H); // would start inside it
  });
  it("keeps moving while the next window is also in the way", () => {
    const b = [
      { start: 10 * H, end: 11 * H, label: "a" },
      { start: 11.5 * H, end: 12 * H, label: "b" },
    ];
    expect(clearOfBlackouts(9.5 * H, H, b)).toBe(12 * H);
  });
});
