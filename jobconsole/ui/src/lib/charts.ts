// Chart data: one series per node, the hold and pause lines, and markers where the
// console paused or resumed work.
import type { HealthSample, RunEvent, SampleMetrics, Thresholds } from "../types";
import { ms, pct } from "./format";

export type MetricKey = keyof SampleMetrics;
export type Unit = "qps" | "seconds" | "fraction" | "score";

export interface Line {
  label: string;
  value: number;
  kind: "hold" | "pause";
}

export interface ChartDef {
  key: MetricKey;
  title: string;
  unit: Unit;
  lines: Line[];
  // Fixed top of the y scale, when the metric has a natural one.
  max?: number;
}

export interface Series {
  node: number;
  points: { t: number; v: number }[];
}

export interface Marker {
  t: number;
  kind: "pause" | "resume" | "stop" | "hold";
  label: string;
}

const round = (x: number) => Math.round(x * 1e9) / 1e9;

export function formatValue(unit: Unit, v: number): string {
  if (unit === "fraction") return pct(v);
  if (unit === "seconds") return ms(v);
  if (unit === "score") return v.toFixed(2);
  return v >= 100 ? Math.round(v).toLocaleString() : v.toFixed(1);
}

export function chartDefs(t: Thresholds): ChartDef[] {
  const p99: Line[] =
    t.p99_limit_seconds === null
      ? []
      : [
          { label: `hold ${ms(round(t.p99_limit_seconds * t.p99_hold_share))}`, value: round(t.p99_limit_seconds * t.p99_hold_share), kind: "hold" },
          { label: `limit ${ms(t.p99_limit_seconds)}`, value: t.p99_limit_seconds, kind: "pause" },
        ];
  const pair = (h: number, p: number, f: (v: number) => string): Line[] => [
    { label: `hold ${f(h)}`, value: h, kind: "hold" },
    { label: `pause ${f(p)}`, value: p, kind: "pause" },
  ];
  return [
    { key: "qps", title: "QPS", unit: "qps", lines: [] },
    { key: "p50_seconds", title: "P50 latency", unit: "seconds", lines: [] },
    { key: "p99_seconds", title: "P99 latency", unit: "seconds", lines: p99 },
    { key: "cpu_fraction", title: "CPU", unit: "fraction", lines: pair(t.cpu.hold, t.cpu.pause, pct), max: 1 },
    { key: "memory_fraction", title: "Memory", unit: "fraction", lines: pair(t.memory.hold, t.memory.pause, pct), max: 1 },
    { key: "io_overload", title: "I/O overload", unit: "score", lines: pair(t.io.hold, t.io.pause, (v) => v.toFixed(2)) },
    {
      key: "disk_free_fraction",
      title: "Free disk",
      unit: "fraction",
      lines: [{ label: `floor ${pct(t.disk_free_floor)}`, value: t.disk_free_floor, kind: "pause" }],
      max: 1,
    },
  ];
}

export function nodeSeries(samples: HealthSample[], key: MetricKey): Series[] {
  const byNode = new Map<number, { t: number; v: number }[]>();
  for (const s of samples) {
    const v = s.metrics[key];
    if (typeof v !== "number" || !Number.isFinite(v)) continue;
    byNode.set(s.node_id, [...(byNode.get(s.node_id) ?? []), { t: Date.parse(s.ts), v }]);
  }
  return [...byNode.entries()]
    .sort((a, b) => a[0] - b[0])
    .map(([node, points]) => ({ node, points: points.sort((a, b) => a.t - b.t) }));
}

export function markersFrom(events: RunEvent[]): Marker[] {
  const out: Marker[] = [];
  for (const e of events) {
    const t = Date.parse(e.ts);
    const reason = e.detail.reason ? `: ${String(e.detail.reason)}` : "";
    if (e.kind === "pause") out.push({ t, kind: "pause", label: `Paused by health${reason}` });
    else if (e.kind === "resumed") out.push({ t, kind: "resume", label: "Resumed after re-check" });
    else if (e.kind === "stopped") out.push({ t, kind: "stop", label: `Stopped${reason}` });
    else if (e.kind === "desired_state" && e.task_id === null) {
      const state = e.detail.state;
      if (state === "paused") out.push({ t, kind: "pause", label: `Paused by ${e.actor}` });
      else if (state === "running") out.push({ t, kind: "resume", label: `Resumed by ${e.actor}` });
      else if (state === "held") out.push({ t, kind: "hold", label: `Held by ${e.actor}` });
      else if (state === "cancelled") out.push({ t, kind: "stop", label: `Cancelled by ${e.actor}` });
    }
  }
  return out;
}

const WINDOW_MS = 120_000;

/** The worst node's readings at a moment: the latest sample within two minutes before. */
export function metricsAt(samples: HealthSample[], t: number): string {
  let latest = -Infinity;
  for (const s of samples) {
    const ts = Date.parse(s.ts);
    if (ts <= t && ts >= t - WINDOW_MS && ts > latest) latest = ts;
  }
  if (latest === -Infinity) return "";
  const at = samples.filter((s) => Date.parse(s.ts) === latest).map((s) => s.metrics);
  const worst = (k: MetricKey) => {
    const vs = at.map((m) => m[k]).filter((v): v is number => typeof v === "number");
    return vs.length ? Math.max(...vs) : undefined;
  };
  const parts: string[] = [];
  const cpu = worst("cpu_fraction");
  const mem = worst("memory_fraction");
  const p99 = worst("p99_seconds");
  if (cpu !== undefined) parts.push(`CPU ${pct(cpu)}`);
  if (mem !== undefined) parts.push(`memory ${pct(mem)}`);
  if (p99 !== undefined) parts.push(`P99 ${ms(p99)}`);
  return parts.join(" · ");
}
