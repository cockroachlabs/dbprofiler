import { describe, expect, it } from "vitest";
import { chartDefs, markersFrom, metricsAt, nodeSeries } from "./charts";
import type { HealthSample } from "../types";
import { T0, at, event, run } from "./testdata";

const sample = (s: number, node: number, metrics: HealthSample["metrics"]): HealthSample => ({
  cluster_id: "c1",
  ts: at(s),
  node_id: node,
  metrics,
  level: "green",
});

describe("charts", () => {
  it("splits samples into one series per node, oldest first, skipping gaps", () => {
    const samples = [
      sample(10, 2, { cpu_fraction: 0.5 }),
      sample(0, 1, { cpu_fraction: 0.2 }),
      sample(10, 1, { cpu_fraction: 0.3 }),
      sample(20, 1, {}),
    ];
    expect(nodeSeries(samples, "cpu_fraction")).toEqual([
      { node: 1, points: [{ t: T0, v: 0.2 }, { t: T0 + 10_000, v: 0.3 }] },
      { node: 2, points: [{ t: T0 + 10_000, v: 0.5 }] },
    ]);
  });

  it("draws hold and pause lines from the run's thresholds", () => {
    const defs = Object.fromEntries(chartDefs(run().thresholds!).map((d) => [d.key, d]));
    expect(defs.cpu_fraction.lines).toEqual([
      { label: "hold 80%", value: 0.8, kind: "hold" },
      { label: "pause 90%", value: 0.9, kind: "pause" },
    ]);
    expect(defs.io_overload.lines.map((l) => l.value)).toEqual([0.5, 1.0]);
    expect(defs.qps.lines).toEqual([]);
    expect(defs.disk_free_fraction.lines).toEqual([{ label: "floor 20%", value: 0.2, kind: "pause" }]);
    // No fixed P99 limit: it follows the baseline, so no line is drawn.
    expect(defs.p99_seconds.lines).toEqual([]);
    const fixed = chartDefs({ ...run().thresholds!, p99_limit_seconds: 0.1 });
    expect(fixed.find((d) => d.key === "p99_seconds")!.lines.map((l) => l.value)).toEqual([0.08, 0.1]);
    expect(chartDefs(run().thresholds!).map((d) => d.title)).toEqual([
      "QPS",
      "P50 latency",
      "P99 latency",
      "CPU",
      "Memory",
      "I/O overload",
      "Free disk",
    ]);
  });

  it("marks where the console paused or resumed work, and who asked", () => {
    const events = [
      event("pause", 10, { reason: "CPU 95% on node 1 over the 90% pause limit" }),
      event("resumed", 130, { rechecks: 1, level: "green" }),
      event("desired_state", 200, { state: "paused", reason: "" }, { actor: "otto" }),
      event("desired_state", 260, { state: "running", reason: "" }, { actor: "otto" }),
      event("stopped", 300, { reason: "Live nodes 2 of 3 expected" }),
      event("admitted", 310, {}),
    ];
    expect(markersFrom(events)).toEqual([
      { t: T0 + 10_000, kind: "pause", label: "Paused by health: CPU 95% on node 1 over the 90% pause limit" },
      { t: T0 + 130_000, kind: "resume", label: "Resumed after re-check" },
      { t: T0 + 200_000, kind: "pause", label: "Paused by otto" },
      { t: T0 + 260_000, kind: "resume", label: "Resumed by otto" },
      { t: T0 + 300_000, kind: "stop", label: "Stopped: Live nodes 2 of 3 expected" },
    ]);
  });

  it("gives the worst node's readings at a moment, for the event log", () => {
    const samples = [
      sample(0, 1, { cpu_fraction: 0.4, memory_fraction: 0.5, p99_seconds: 0.03 }),
      sample(0, 2, { cpu_fraction: 0.7, memory_fraction: 0.6, p99_seconds: 0.045 }),
      sample(30, 1, { cpu_fraction: 0.9 }),
    ];
    expect(metricsAt(samples, T0 + 20_000)).toBe("CPU 70% · memory 60% · P99 45 ms");
    expect(metricsAt(samples, T0 + 40_000)).toBe("CPU 90%");
    // Nothing within two minutes before: say nothing rather than mislead.
    expect(metricsAt(samples, T0 + 400_000)).toBe("");
    expect(metricsAt(samples, T0 - 10_000)).toBe("");
  });
});
