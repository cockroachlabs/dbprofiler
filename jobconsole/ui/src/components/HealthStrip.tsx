import { healthStrip } from "../lib/healthStrip";
import type { Level, Run, RunEvent } from "../types";

const ICON: Record<Level, string> = { green: "●", hold: "◐", pause: "❚❚", stop: "■" };

export function HealthStrip({ run, events, otherJobs }: { run: Run; events: RunEvent[]; otherJobs: string | null }) {
  const s = healthStrip(run, events);
  return (
    <section className={`health-strip level-${s.level ?? "none"}`} aria-label="Health">
      <div role="status" aria-live="polite">
        <span className="level-icon" aria-hidden="true">
          {s.level ? ICON[s.level] : "○"}
        </span>
        <strong>{s.text}</strong>
        {s.note && <span className="note"> · {s.note}</span>}
      </div>
      {otherJobs && <div className="other-jobs">{otherJobs}</div>}
    </section>
  );
}
