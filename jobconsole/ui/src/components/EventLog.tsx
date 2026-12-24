import { metricsAt } from "../lib/charts";
import { describeEvent } from "../lib/events";
import { clock } from "../lib/format";
import type { HealthSample, RunEvent, Task } from "../types";

export function EventLog({
  events,
  tasks,
  samples,
}: {
  events: RunEvent[];
  tasks: Record<string, Task>;
  samples: HealthSample[];
}) {
  const rows = [...events].reverse();
  return (
    <section className="event-log" aria-label="Event log">
      <h2>Event log</h2>
      <div className="scroll">
        <table>
          <thead>
            <tr>
              <th>Time</th>
              <th>Who</th>
              <th>What and why</th>
              <th>Metrics then</th>
            </tr>
          </thead>
          <tbody>
            {rows.map((e, i) => (
              <tr key={`${e.ts}-${i}`} className={`ev-${e.kind}`}>
                <td className="num">{clock(e.ts)}</td>
                <td>{e.actor}</td>
                <td>{describeEvent(e, tasks)}</td>
                <td className="muted">{metricsAt(samples, Date.parse(e.ts))}</td>
              </tr>
            ))}
          </tbody>
        </table>
      </div>
    </section>
  );
}
