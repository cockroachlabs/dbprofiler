import { useMemo, useState } from "react";
import { api } from "../api";
import { chartDefs, markersFrom } from "../lib/charts";
import { otherJobsLine } from "../lib/healthStrip";
import { healthWindows, layoutRunGraph } from "../lib/runGraph";
import { restoreWarnings } from "../lib/tableTask";
import type { Me, RunDesired, Task } from "../types";
import { usePoll } from "../usePoll";
import { Controls } from "./Controls";
import { EventLog } from "./EventLog";
import { Gates } from "./Gates";
import { HealthStrip } from "./HealthStrip";
import { MetricChart } from "./MetricChart";
import { PlanReview } from "./PlanReview";
import { RunGraphView } from "./RunGraph";
import { RestoreWarnings } from "./RestoreWarnings";
import { RunProgress } from "./RunProgress";
import { TaskTable } from "./TaskPanel";

const POLL_MS = 10_000;
const WINDOWS: [string, number][] = [
  ["15 min", 15 * 60_000],
  ["1 h", 3_600_000],
  ["6 h", 6 * 3_600_000],
];

export function RunView({ runId, me }: { runId: string; me: Me }) {
  const [windowMs, setWindowMs] = useState(3_600_000);
  const [selected, setSelected] = useState<string | null>(null);
  const [message, setMessage] = useState<string | null>(null);

  const main = usePoll(
    async () => {
      const run = await api.run(runId);
      const [tasks, edges, events, gates, samples] = await Promise.all([
        api.tasks(runId),
        api.edges(runId),
        api.events(runId),
        api.gates(runId),
        api.health(run.cluster_id, new Date(Date.now() - windowMs)),
      ]);
      const plan = run.state === "planned" ? await api.plan(runId).catch(() => null) : null;
      return { run, tasks, edges, events, gates, samples, plan, now: Date.now() };
    },
    POLL_MS,
    [runId, windowMs],
  );
  // The other-jobs line reads the target cluster; a failure there must not blank the page.
  const other = usePoll(() => api.otherJobs(runId), 30_000, [runId]);

  const d = main.data;
  const graph = useMemo(
    () => (d && d.run.lanes ? layoutRunGraph(
            d.tasks,
            d.edges,
            d.run.lanes,
            d.now,
            d.events,
            healthWindows(d.run),
            (d.run.blackouts ?? []).map((b) => ({ start: b.start * 1000, end: b.end * 1000, label: b.label })),
          ) : null),
    [d],
  );
  const markers = useMemo(() => (d ? markersFrom(d.events) : []), [d]);
  const leftChanged = useMemo(() => (d ? restoreWarnings(d.tasks, d.events) : []), [d]);

  if (main.error && !d) return <p role="alert">{main.error}</p>;
  if (!d) return <p className="muted">Loading…</p>;

  const act = async (fn: () => Promise<unknown>, done: string) => {
    setMessage(null);
    try {
      await fn();
      setMessage(done);
    } catch (e) {
      setMessage((e as Error).message);
    }
    main.reload();
  };
  const onRun = (state: RunDesired | "approve", reason: string) =>
    state === "approve"
      ? act(() => api.approve(runId), "Plan approved.")
      : act(() => api.setRun(runId, state, reason), `Asked the run to be ${state}.`);
  const onTask = (t: Task, state: "running" | "paused" | "cancelled") =>
    act(() => api.setTask(t.id, state, ""), `Asked ${t.name} to be ${state}.`);

  const tasksById = Object.fromEntries(d.tasks.map((t) => [t.id, t]));
  const active = d.tasks.filter((t) => ["running", "paused", "failed"].includes(t.state));
  const chosen = selected ? tasksById[selected] : null;
  const otherLine = otherJobsLine(other.data, other.error);

  return (
    <main className="run-view">
      <header className="run-head">
        <h1>{d.run.name}</h1>
        <span className="muted">
          {d.run.cluster_name} · {d.run.policy.database} · {d.run.state}
        </span>
      </header>
      <HealthStrip run={d.run} events={d.events} otherJobs={otherLine} />
      <RestoreWarnings warnings={leftChanged} />
      {message && (
        <p className="message" role="alert">
          {message}
        </p>
      )}
      {main.error && <p className="message">Refresh failed: {main.error}. Showing the last reading.</p>}
      {d.plan && <PlanReview plan={d.plan} role={me.role} onApprove={() => onRun("approve", "")} />}
      <Controls run={d.run} role={me.role} onAct={onRun} />
      <RunProgress tasks={d.tasks} estimate={graph && { finish: graph.finish, pace: graph.pace, now: d.now }} />
      {graph && (
        <section aria-label="Run graph section">
          <h2>Run graph</h2>
          <RunGraphView graph={graph} now={d.now} onSelect={setSelected} selected={selected} />
        </section>
      )}
      {chosen && (
        <TaskTable title="Selected task" tasks={[chosen]} role={me.role} onAct={onTask} />
      )}
      <TaskTable title="Running, paused and failed tasks" tasks={active} role={me.role} onAct={onTask} onSelect={setSelected} />
      <Gates gates={d.gates} role={me.role} onApprove={(id) => act(() => api.approveGate(id), "Gate opened.")} />
      <section aria-label="Cluster metrics">
        <div className="section-head">
          <h2>Cluster metrics</h2>
          <div className="segmented" role="group" aria-label="Time range">
            {WINDOWS.map(([label, ms]) => (
              <button key={label} aria-pressed={ms === windowMs} onClick={() => setWindowMs(ms)}>
                {label}
              </button>
            ))}
          </div>
        </div>
        <div className="charts">
          {d.run.thresholds &&
            chartDefs(d.run.thresholds).map((def) => (
              <MetricChart key={def.key} def={def} samples={d.samples} markers={markers} range={[d.now - windowMs, d.now]} />
            ))}
        </div>
      </section>
      <EventLog events={d.events} tasks={tasksById} samples={d.samples} />
    </main>
  );
}
