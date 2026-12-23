import { useMemo, useState } from "react";
import type { ChartDef, Marker } from "../lib/charts";
import { formatValue, nodeSeries } from "../lib/charts";
import { clock } from "../lib/format";
import type { HealthSample } from "../types";

const W = 420;
const H = 180;
const M = { l: 46, r: 66, t: 10, b: 22 };
const MAX_COLOURED = 8;

function niceMax(v: number): number {
  if (v <= 0) return 1;
  const p = 10 ** Math.floor(Math.log10(v));
  for (const m of [1, 2, 2.5, 5, 10]) if (m * p >= v) return m * p;
  return 10 * p;
}

export function MetricChart({
  def,
  samples,
  markers,
  range,
}: {
  def: ChartDef;
  samples: HealthSample[];
  markers: Marker[];
  range: [number, number];
}) {
  const series = useMemo(() => nodeSeries(samples, def.key), [samples, def.key]);
  const [hover, setHover] = useState<number | null>(null);
  const [t0, t1] = range[1] > range[0] ? range : [range[0], range[0] + 1];
  const dataMax = Math.max(0, ...series.flatMap((s) => s.points.map((p) => p.v)), ...def.lines.map((l) => l.value));
  const yMax = def.max ?? niceMax(dataMax * 1.1);
  const x = (t: number) => M.l + ((t - t0) / (t1 - t0)) * (W - M.l - M.r);
  const y = (v: number) => H - M.b - (Math.min(v, yMax) / yMax) * (H - M.t - M.b);
  const coloured = series.length <= MAX_COLOURED;
  const colour = (i: number) => (coloured ? `var(--series-${i + 1})` : "var(--series-muted)");

  const nearest = (pts: { t: number; v: number }[], t: number) =>
    pts.reduce((best, p) => (Math.abs(p.t - t) < Math.abs(best.t - t) ? p : best), pts[0]);

  return (
    <figure className="chart">
      <figcaption>{def.title}</figcaption>
      {series.length === 0 ? (
        <div className="empty">No samples yet</div>
      ) : (
        <div className="chart-body">
          <svg
            viewBox={`0 0 ${W} ${H}`}
            role="img"
            aria-label={`${def.title} per node`}
            onMouseMove={(e) => {
              const box = e.currentTarget.getBoundingClientRect();
              const px = ((e.clientX - box.left) / box.width) * W;
              if (px < M.l || px > W - M.r) return setHover(null);
              setHover(t0 + ((px - M.l) / (W - M.l - M.r)) * (t1 - t0));
            }}
            onMouseLeave={() => setHover(null)}
          >
            {[0, 0.5, 1].map((f) => (
              <g key={f} className="grid">
                <line x1={M.l} x2={W - M.r} y1={y(yMax * f)} y2={y(yMax * f)} />
                <text x={M.l - 6} y={y(yMax * f) + 4} textAnchor="end">
                  {formatValue(def.unit, yMax * f)}
                </text>
              </g>
            ))}
            <text className="axis" x={M.l} y={H - 6}>
              {clock(t0)}
            </text>
            <text className="axis" x={W - M.r} y={H - 6} textAnchor="end">
              {clock(t1)}
            </text>
            {def.lines.map((l) => (
              <g key={l.label} className={`threshold ${l.kind}`}>
                <line x1={M.l} x2={W - M.r} y1={y(l.value)} y2={y(l.value)} />
                <text x={W - M.r + 4} y={y(l.value) + 4}>
                  {l.label}
                </text>
              </g>
            ))}
            {series.map((s, i) => (
              <path
                key={s.node}
                className="series"
                stroke={colour(i)}
                d={s.points.map((p, j) => `${j ? "L" : "M"}${x(p.t).toFixed(1)},${y(p.v).toFixed(1)}`).join("")}
              />
            ))}
            {markers
              .filter((m) => m.t >= t0 && m.t <= t1)
              .map((m, i) => (
                <g key={`${m.t}-${i}`} className={`marker ${m.kind}`}>
                  <title>{m.label}</title>
                  <line x1={x(m.t)} x2={x(m.t)} y1={M.t} y2={H - M.b} />
                  <rect x={x(m.t) - 5} y={M.t - 2} width={10} height={H - M.t - M.b + 2} className="hit" />
                </g>
              ))}
            {hover !== null && <line className="crosshair" x1={x(hover)} x2={x(hover)} y1={M.t} y2={H - M.b} />}
          </svg>
          {hover !== null && (
            <div
              className={`tooltip${x(hover) > W * 0.6 ? " flip" : ""}`}
              style={{ left: `${(x(hover) / W) * 100}%` }}
            >
              <div className="muted">{clock(hover)}</div>
              {series.map((s, i) => {
                const p = nearest(s.points, hover);
                return (
                  <div key={s.node}>
                    <span className="swatch" style={{ background: colour(i) }} /> node {s.node}:{" "}
                    {formatValue(def.unit, p.v)}
                  </div>
                );
              })}
            </div>
          )}
          {series.length >= 2 && (
            <ul className="legend">
              {series.map((s, i) => (
                <li key={s.node}>
                  <span className="swatch" style={{ background: colour(i) }} />
                  node {s.node}
                </li>
              ))}
            </ul>
          )}
          <details className="table-view">
            <summary>Table</summary>
            <table>
              <thead>
                <tr>
                  <th>Node</th>
                  <th>Latest</th>
                  <th>At</th>
                </tr>
              </thead>
              <tbody>
                {series.map((s) => {
                  const p = s.points[s.points.length - 1];
                  return (
                    <tr key={s.node}>
                      <td>{s.node}</td>
                      <td className="num">{formatValue(def.unit, p.v)}</td>
                      <td className="num">{clock(p.t)}</td>
                    </tr>
                  );
                })}
              </tbody>
            </table>
          </details>
        </div>
      )}
    </figure>
  );
}
