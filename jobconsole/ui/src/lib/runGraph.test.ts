import { describe, expect, it } from "vitest";
import { layoutRunGraph } from "./runGraph";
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
    // A running task past its estimate is drawn to now.
    expect([byId[running.id].start, byId[running.id].end]).toEqual([T0 + 500_000, NOW]);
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
      ["b", "running", T0 + 300_000, T0 + 400_000],
    ]);
  });

  it("finished tasks that never ran (skipped or cancelled before start) are left out", () => {
    const g = layoutRunGraph([task({ state: "skipped" }), task({ state: "cancelled" })], [], lanes, T0);
    expect(g.bars).toEqual([]);
  });
});
