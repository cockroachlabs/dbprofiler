import { taskActions } from "../lib/actions";
import { bytes, clock, duration } from "../lib/format";
import { stepLabel } from "../lib/tableTask";
import type { Role, Task } from "../types";

export function TaskTable({
  title,
  tasks,
  role,
  onAct,
  onSelect,
}: {
  title: string;
  tasks: Task[];
  role: Role;
  onAct: (task: Task, state: "running" | "paused" | "cancelled") => void;
  onSelect?: (id: string) => void;
}) {
  if (!tasks.length) return null;
  return (
    <section className="task-table" aria-label={title}>
      <h2>{title}</h2>
      <div className="scroll">
        <table>
          <thead>
            <tr>
              <th>Task</th>
              <th>Lane</th>
              <th>State</th>
              <th>Step</th>
              <th>Started</th>
              <th>Estimate</th>
              <th>Disk</th>
              <th />
            </tr>
          </thead>
          <tbody>
            {tasks.map((t) => (
              <tr key={t.id}>
                <td>
                  {onSelect ? (
                    <button className="link" onClick={() => onSelect(t.id)}>
                      {t.name}
                    </button>
                  ) : (
                    t.name
                  )}
                </td>
                <td>{t.size_class}</td>
                <td>
                  {t.state}
                  {t.desired_state && t.desired_state !== t.state && (
                    <span className="muted"> → {t.desired_state}</span>
                  )}
                </td>
                <td>{stepLabel(t)}</td>
                <td className="num">{t.started_at ? clock(t.started_at) : ""}</td>
                <td className="num">{t.spec.sizing ? duration(t.spec.sizing.est_seconds) : ""}</td>
                <td className="num">{t.spec.sizing?.disk_bytes ? bytes(t.spec.sizing.disk_bytes) : ""}</td>
                <td className="actions">
                  {taskActions(t, role).map((a) => (
                    <button
                      key={a.state}
                      className={a.danger ? "danger" : undefined}
                      aria-label={`${a.label} ${t.name}`}
                      onClick={() => {
                        if (a.danger && !window.confirm(`Cancel ${t.name}? Its changes are restored.`)) return;
                        onAct(t, a.state);
                      }}
                    >
                      {a.label}
                    </button>
                  ))}
                </td>
              </tr>
            ))}
          </tbody>
        </table>
      </div>
    </section>
  );
}
