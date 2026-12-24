import { runProgress } from "../lib/progress";
import type { Task } from "../types";

export function RunProgress({ tasks }: { tasks: Task[] }) {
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
    </section>
  );
}
