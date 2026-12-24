import { clock, duration } from "../lib/format";
import type { Bar, LaneTrack, RunGraph } from "../lib/runGraph";

const W = 1000;
const GUTTER = 120;
const RIGHT = 12;
const SLOT_H = 16;
const LANE_GAP = 10;
const BAND_H = 34;
const AXIS_H = 20;

// What runs in a lane, then its limit on new admissions: "4 running, limit 2 of 8".
export function laneLoad(lane: LaneTrack): string {
  const paused = lane.paused ? `, ${lane.paused} paused` : "";
  return `${lane.running} running${paused}, limit ${lane.current} of ${lane.cap}`;
}

export function RunGraphView({
  graph,
  now,
  onSelect,
  selected,
}: {
  graph: RunGraph;
  now: number;
  onSelect: (taskId: string) => void;
  selected?: string | null;
}) {
  const t0 = Math.min(graph.t0, now);
  const t1 = Math.max(graph.t1, now, t0 + 60_000);
  const x = (t: number) => GUTTER + ((t - t0) / (t1 - t0)) * (W - GUTTER - RIGHT);

  // Vertical layout: one track per lane, its slots as sub-tracks.
  let top = AXIS_H;
  const laneTop: Record<string, number> = {};
  const rows = graph.lanes.map((l) => {
    const h = l.band ? BAND_H : l.slots * SLOT_H;
    laneTop[l.sizeClass] = top;
    const row = { lane: l, top, h };
    top += h + LANE_GAP;
    return row;
  });
  const height = top;
  const yOf = (lane: string, slot: number) =>
    lane === "small" ? laneTop.small + BAND_H / 2 : laneTop[lane] + slot * SLOT_H + SLOT_H / 2;

  const band = graph.smallBand;
  const bandMax = Math.max(1, ...band.steps.map((s) => s.count));
  const bandRow = rows.find((r) => r.lane.band)!;
  const bandY = (c: number) => bandRow.top + BAND_H - 2 - (c / bandMax) * (BAND_H - 6);
  let bandPath = "";
  band.steps.forEach((s, i) => {
    const next = band.steps[i + 1]?.t ?? s.t;
    bandPath += `${i ? "L" : "M"}${x(s.t).toFixed(1)},${bandY(i ? band.steps[i - 1].count : 0).toFixed(1)}`;
    bandPath += `L${x(s.t).toFixed(1)},${bandY(s.count).toFixed(1)}L${x(next).toFixed(1)},${bandY(s.count).toFixed(1)}`;
  });

  const ticks = Array.from({ length: 5 }, (_, i) => t0 + ((t1 - t0) * i) / 4);
  const indexList = (b: Bar) =>
    b.segments.length > 1 ? `; indexes: ${b.segments.map((s) => `${s.name} ${s.state.replace("_", " ")}`).join(", ")}` : "";
  const label = (b: Bar) =>
    `${b.task.name}, ${b.task.state}${b.estimated ? ", estimated" : ""}, ${clock(b.start)} to ${clock(b.end)} (${duration((b.end - b.start) / 1000)})${indexList(b)}`;

  return (
    <figure className="run-graph">
      <svg viewBox={`0 0 ${W} ${height}`} role="group" aria-label="Run graph">
        <defs>
          <marker id="arrow" viewBox="0 0 6 6" refX="6" refY="3" markerWidth="6" markerHeight="6" orient="auto">
            <path d="M0,0L6,3L0,6z" className="arrowhead" />
          </marker>
          <pattern id="hatch" width="6" height="6" patternUnits="userSpaceOnUse" patternTransform="rotate(45)">
            <rect width="6" height="6" className="hatch-bg" />
            <line x1="0" y1="0" x2="0" y2="6" className="hatch-line" />
          </pattern>
        </defs>
        {ticks.map((t, i) => (
          <g key={t} className="grid">
            <line x1={x(t)} x2={x(t)} y1={AXIS_H - 4} y2={height - LANE_GAP} />
            <text x={x(t)} y={12} textAnchor={i === 0 ? "start" : i === ticks.length - 1 ? "end" : "middle"}>
              {clock(t)}
            </text>
          </g>
        ))}
        {rows.map(({ lane, top: y0, h }) => (
          <g key={lane.sizeClass} className="lane">
            <rect className="lane-bg" x={GUTTER} y={y0} width={W - GUTTER - RIGHT} height={h} />
            <text x={8} y={y0 + Math.min(h, 24) / 2 + 4} className="lane-label">
              {lane.band ? `small: ${band.total} task${band.total === 1 ? "" : "s"}` : `${lane.sizeClass}`}
            </text>
            <text x={8} y={y0 + Math.min(h, 24) / 2 + 16} className="lane-sub">
              {laneLoad(lane)}
            </text>
          </g>
        ))}
        {bandPath && <path className="band" d={bandPath} />}
        {graph.edges.map((e) => {
          const a = graph.anchors[e.from];
          const b = graph.anchors[e.to];
          const x1 = x(a.end);
          const y1 = yOf(a.lane, a.slot);
          const x2 = x(b.start);
          const y2 = yOf(b.lane, b.slot);
          const mid = Math.max(x1 + 12, (x1 + x2) / 2);
          return (
            <path
              key={`${e.from}-${e.to}`}
              className="edge"
              d={`M${x1},${y1}C${mid},${y1} ${mid},${y2} ${x2},${y2}`}
              markerEnd="url(#arrow)"
            />
          );
        })}
        {graph.bars.map((b) => (
          <rect
            key={b.task.id}
            className={`task state-${b.task.state}${b.estimated ? " estimated" : ""}${selected === b.task.id ? " selected" : ""}`}
            x={x(b.start)}
            y={laneTop[b.lane] + b.slot * SLOT_H + 2}
            width={Math.max(3, x(b.end) - x(b.start) - 2)}
            height={SLOT_H - 4}
            rx={3}
            role="button"
            tabIndex={0}
            aria-label={label(b)}
            onClick={() => onSelect(b.task.id)}
            onKeyDown={(e) => (e.key === "Enter" || e.key === " ") && onSelect(b.task.id)}
          >
            <title>{label(b)}</title>
          </rect>
        ))}
        {graph.bars.map((b) => {
          // Inside a table's bar: the indexes it has finished, shaded while the table
          // is still under way, and a tick at each boundary between two indexes.
          const y = laneTop[b.lane] + b.slot * SLOT_H + 2;
          const open = ["running", "paused", "failed"].includes(b.task.state);
          return (
            <g key={`segments-${b.task.id}`} className="segments" aria-hidden="true">
              {open &&
                b.segments
                  .filter((s) => s.state === "done" && s.end > s.start)
                  .map((s) => (
                    <rect
                      key={`done-${s.name}`}
                      className="index-done"
                      x={x(s.start)}
                      y={y}
                      width={Math.max(1, x(s.end) - x(s.start))}
                      height={SLOT_H - 4}
                    />
                  ))}
              {b.segments.slice(1).map((s) => (
                <line
                  key={`tick-${s.name}`}
                  className="index-boundary"
                  x1={x(s.start)}
                  x2={x(s.start)}
                  y1={y + 2}
                  y2={y + SLOT_H - 6}
                />
              ))}
            </g>
          );
        })}
        <line className="now" x1={x(now)} x2={x(now)} y1={AXIS_H - 4} y2={height - LANE_GAP} />
      </svg>
      <ul className="legend">
        <li>
          <span className="swatch state-running" /> running
        </li>
        <li>
          <span className="swatch state-paused" /> paused
        </li>
        <li>
          <span className="swatch state-succeeded" /> succeeded
        </li>
        <li>
          <span className="swatch state-failed" /> failed
        </li>
        <li>
          <span className="swatch estimated" /> queued, at estimated start
        </li>
        <li>
          <span className="swatch boundary-swatch" /> one bar per table, a tick between its indexes
        </li>
        <li>
          <span className="swatch now-swatch" /> now
        </li>
      </ul>
    </figure>
  );
}
