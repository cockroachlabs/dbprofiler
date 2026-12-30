import { duration, when } from "../lib/format";
import { runProgress } from "../lib/progress";
import type { Pace } from "../lib/runGraph";
import type { SizeClass, Task } from "../types";
import { SIZE_CLASSES } from "../types";

export interface Estimate {
  finish: number | null;
  pace: Pace;
  now: number;
}

/** The lanes with work left, and how their finished tables compared with the plan. */
export function paceLine(tasks: Task[], pace: Pace): string {
  const left = (cls: SizeClass) => tasks.some((t) => t.size_class === cls && !["succeeded", "failed", "skipped", "cancelled"].includes(t.state));
  const parts = SIZE_CLASSES.filter(left).map((cls) =>
    pace.samples[cls]
      ? `${cls} ${pace.ratio[cls].toFixed(1)}×, ${pace.width[cls]} at a time`
      : `${cls} ${pace.ratio[cls].toFixed(1)}× (none finished yet), ${pace.width[cls]} at a time`,
  );
  return parts.length
    ? `From this run's pace so far, against the plan's estimates: ${parts.join("; ")}. Health holds, pauses and backups move it.`
    : "";
}

export function RunProgress({ tasks, estimate }: { tasks: Task[]; estimate?: Estimate | null }) {
  const p = runProgress(tasks);
  if (!p.total) return null;
  const parts = [
    p.running && `${p.running} running`,
    p.paused && `${p.paused} paused`,
    p.failed && `${p.failed} failed`,
    p.queued && `${p.queued} queued`,
    p.skipped && `${p.skipped} not run`,
  ].filter(Boolean);
  return (
    <section className="run-progress" aria-label="Progress">
      <div className="progress-head">
        <strong>Index rebuilds</strong>
        <span className="num">
          {p.done} of {p.total} done on {p.tables} table{p.tables === 1 ? "" : "s"}
        </span>
      </div>
      <div className="progress-bar" aria-hidden="true">
        <span style={{ width: `${(100 * p.done) / p.total}%` }} />
      </div>
      <div className="progress-detail">
        {parts.join(" · ")}
      </div>
      {estimate?.finish != null && (
        <div className="progress-eta">
          <strong>
            Estimated finish {when(estimate.finish, estimate.now)}, in about {duration(Math.max(0, estimate.finish - estimate.now) / 1000)}
          </strong>
          <div className="muted">{paceLine(tasks, estimate.pace)}</div>
        </div>
      )}
    </section>
  );
}
