import { cleanup, fireEvent, render, screen } from "@testing-library/react";
import { afterEach, describe, expect, it, vi } from "vitest";
import { at, event, run, T0, task } from "../lib/testdata";
import { chartDefs } from "../lib/charts";
import { layoutRunGraph } from "../lib/runGraph";
import { restoreWarnings } from "../lib/tableTask";
import { Controls } from "./Controls";
import { EventLog } from "./EventLog";
import { HealthStrip } from "./HealthStrip";
import { MetricChart } from "./MetricChart";
import { RunProgress } from "./RunProgress";
import { PlanReview } from "./PlanReview";
import { RestoreWarnings } from "./RestoreWarnings";
import { RunGraphView, viewRange } from "./RunGraph";
import { TaskTable } from "./TaskPanel";

afterEach(cleanup);

describe("HealthStrip", () => {
  it("shows the level as a word, never colour alone, with the reason and other jobs", () => {
    render(
      <HealthStrip
        run={run({ health_level: "pause" })}
        events={[event("health", 1, { level: "pause", reason: "P99 92 ms on node 1 over the 80 ms limit" })]}
        otherJobs="Other jobs: backup running · stats on orders"
      />,
    );
    expect(screen.getByRole("status").textContent).toContain("Paused: P99 92 ms on node 1 over the 80 ms limit");
    expect(screen.getByText("Other jobs: backup running · stats on orders")).toBeTruthy();
  });
});

describe("MetricChart", () => {
  const def = chartDefs(run().thresholds!).find((d) => d.key === "cpu_fraction")!;

  it("draws one line per node, the hold and pause lines, and the markers", () => {
    const samples = [1, 2].flatMap((node) =>
      [0, 10, 20].map((s) => ({
        cluster_id: "c1",
        ts: at(s),
        node_id: node,
        metrics: { cpu_fraction: 0.3 + node / 10 },
        level: "green" as const,
      })),
    );
    const { container } = render(
      <MetricChart
        def={def}
        samples={samples}
        markers={[{ t: T0 + 10_000, kind: "pause", label: "Paused by otto" }]}
        range={[T0, T0 + 20_000]}
      />,
    );
    expect(container.querySelectorAll("path.series")).toHaveLength(2);
    expect(screen.getByText("hold 80%")).toBeTruthy();
    expect(screen.getByText("pause 90%")).toBeTruthy();
    expect(screen.getByText("node 1")).toBeTruthy();
    expect(container.querySelector("g.marker title")!.textContent).toBe("Paused by otto");
  });

  it("says so when there are no samples", () => {
    render(<MetricChart def={def} samples={[]} markers={[]} range={[T0, T0 + 1000]} />);
    expect(screen.getByText("No samples yet")).toBeTruthy();
  });
});

describe("RunGraph", () => {
  it("draws a bar per task off the small lane, a small-lane count, and edges", () => {
    const a = task({ state: "succeeded", started_at: at(0), finished_at: at(100), name: "rebuild a" });
    const b = task({ state: "pending", size_class: "medium", est: 50, name: "rebuild b" });
    const s = task({ state: "running", size_class: "small", started_at: at(10), est: 1000 });
    const g = layoutRunGraph([a, b, s], [{ task_id: b.id, depends_on: a.id }], run().lanes!, T0 + 200_000);
    const onSelect = vi.fn();
    const { container } = render(<RunGraphView graph={g} now={T0 + 200_000} onSelect={onSelect} />);
    expect(container.querySelectorAll("rect.task")).toHaveLength(2);
    expect(container.querySelectorAll("path.edge")).toHaveLength(1);
    expect(screen.getByText(/small: 1 task/)).toBeTruthy();
    fireEvent.click(screen.getByLabelText(/rebuild b, pending, estimated/));
    expect(onSelect).toHaveBeenCalledWith(b.id);
  });
});

describe("RunGraph lane labels", () => {
  it("says how many tasks run and, apart, the lane's limit", () => {
    const m = [0, 1, 2, 3].map((i) => task({ size_class: "medium", state: "running", started_at: at(i), est: 100 }));
    const s = task({ size_class: "small", state: "running", started_at: at(0), est: 100 });
    const g = layoutRunGraph([...m, s], [], run().lanes!, T0 + 50_000);
    render(<RunGraphView graph={g} now={T0 + 50_000} onSelect={vi.fn()} />);
    expect(screen.getByText("4 running, limit 2 of 4")).toBeTruthy();
    expect(screen.getByText("1 running, limit 4 of 8")).toBeTruthy();
    expect(screen.getByText("0 running, limit 1 of 1")).toBeTruthy();
    expect(screen.queryByText(/slots/)).toBeNull();
  });

  it("adds paused tasks when there are any", () => {
    const p = task({ size_class: "large", state: "paused", started_at: at(0), est: 100 });
    const g = layoutRunGraph([p], [], run().lanes!, T0 + 50_000);
    render(<RunGraphView graph={g} now={T0 + 50_000} onSelect={vi.fn()} />);
    expect(screen.getByText("0 running, 1 paused, limit 1 of 2")).toBeTruthy();
  });
});

describe("RunGraph index boundaries", () => {
  it("draws one bar per table with a tick between its indexes and names them", () => {
    const t = task({
      indexes: ["a_idx", "b_idx", "c_idx"],
      state: "running",
      current_step: "2:create_copy",
      started_at: at(0),
      est: 300,
      name: "rebuild 3 indexes on app.public.orders",
    });
    const events = [event("step", 90, { step: "1:drop_old", done: true }, { task_id: t.id })];
    const g = layoutRunGraph([t], [], run().lanes!, T0 + 100_000, events);
    const { container } = render(<RunGraphView graph={g} now={T0 + 100_000} onSelect={vi.fn()} />);
    expect(container.querySelectorAll("rect.task")).toHaveLength(1);
    expect(container.querySelectorAll("line.index-boundary")).toHaveLength(2);
    expect(container.querySelectorAll("rect.index-done")).toHaveLength(1);
    expect(screen.getByLabelText(/indexes: a_idx done, b_idx running, c_idx queued/)).toBeTruthy();
  });
});

describe("RunProgress", () => {
  it("gives one overall status of the index rebuilds across the table tasks", () => {
    render(
      <RunProgress
        tasks={[
          task({ indexes: ["a", "b"], turnOff: true, state: "succeeded" }),
          task({ indexes: ["c", "d"], state: "running", current_step: "2:verify" }),
          task({ indexes: ["e"], state: "failed", current_step: "1:check" }),
          task({ indexes: ["f"], state: "pending" }),
        ]}
      />,
    );
    const box = screen.getByLabelText("Progress");
    expect(box.textContent).toContain("Index rebuilds");
    expect(box.textContent).toContain("3 of 6 done on 4 tables");
    expect(box.textContent).toContain("1 running · 1 failed · 1 queued");
    expect(box.textContent).not.toContain("stats");
  });
});

describe("RunProgress estimate", () => {
  it("gives the estimated finish and the pace it rests on, for the lanes with work left", () => {
    const now = Date.parse("2026-12-30T05:00:00Z");
    const tasks = [
      task({ size_class: "small", state: "pending" }),
      task({ size_class: "huge", state: "running", started_at: new Date(now).toISOString() }),
      task({ size_class: "large", state: "succeeded" }),
    ];
    const pace = {
      ratio: { huge: 0.8, large: 1.4, medium: 1, small: 2.1 },
      samples: { huge: 0, large: 9, medium: 36, small: 300 },
      width: { huge: 1, large: 2, medium: 4, small: 11 },
    };
    render(<RunProgress tasks={tasks} estimate={{ finish: now + 29 * 3600_000 + 10 * 60_000, pace, now }} />);
    const box = screen.getByLabelText("Progress");
    expect(box.textContent).toContain("Estimated finish");
    expect(box.textContent).toContain("in about 29 h 10 min");
    expect(box.textContent).toContain("huge 0.8× (none finished yet), 1 at a time; small 2.1×, 11 at a time");
    expect(box.textContent).not.toContain("large 1.4×"); // no large work left
  });

  it("shows no estimate once the run has nothing left", () => {
    const one = { huge: 1, large: 1, medium: 1, small: 1 };
    const pace = { ratio: one, samples: { huge: 0, large: 0, medium: 0, small: 0 }, width: one };
    render(<RunProgress tasks={[task({ state: "succeeded" })]} estimate={{ finish: null, pace, now: 0 }} />);
    expect(screen.getByLabelText("Progress").textContent).not.toContain("Estimated finish");
  });
});

describe("RestoreWarnings", () => {
  it("names a table left with auto stats off and gives the statement to fix it", () => {
    const t = task({ indexes: ["a"], turnOff: true, state: "failed" });
    const events = [
      event("step", 1, { step: "stats_off", done: true }, { task_id: t.id }),
      event("restore_failed", 5, { error: "RestoreIncomplete", left: ["auto stats"] }, { task_id: t.id }),
    ];
    render(<RestoreWarnings warnings={restoreWarnings([t], events)} />);
    const box = screen.getByLabelText("Left changed");
    expect(box.textContent).toContain(`Automatic statistics may still be off on ${t.spec.table}`);
    expect(box.textContent).toContain(`ALTER TABLE ${t.spec.table} RESET (sql_stats_automatic_collection_enabled);`);
  });

  it("shows nothing when every restore worked", () => {
    const { container } = render(<RestoreWarnings warnings={[]} />);
    expect(container.textContent).toBe("");
  });
});

describe("TaskTable", () => {
  it("names the index the current step works on", () => {
    const t = task({ indexes: ["a_idx", "b_idx"], state: "running", current_step: "2:swap" });
    render(<TaskTable title="Tasks" tasks={[t]} role="viewer" onAct={vi.fn()} />);
    expect(screen.getByText("b_idx (2 of 2): swap")).toBeTruthy();
  });
});

describe("Controls", () => {
  it("sends the chosen state with the reason typed", () => {
    const onAct = vi.fn();
    render(<Controls run={run()} role="operator" onAct={onAct} />);
    fireEvent.change(screen.getByLabelText("Reason"), { target: { value: "batch window" } });
    fireEvent.click(screen.getByRole("button", { name: "Hold (start nothing new)" }));
    expect(onAct).toHaveBeenCalledWith("held", "batch window");
  });

  it("a viewer sees no buttons", () => {
    render(<Controls run={run()} role="viewer" onAct={vi.fn()} />);
    expect(screen.queryAllByRole("button")).toHaveLength(0);
  });
});

describe("PlanReview", () => {
  it("shows the plan, its warnings and notes, and approval for an admin only", () => {
    const plan = { text: "PLAN TEXT", tasks: 3, warnings: ["hinted index"], notes: ["stats off first"] };
    const onApprove = vi.fn();
    const { rerender } = render(<PlanReview plan={plan} role="admin" onApprove={onApprove} />);
    expect(screen.getByText("PLAN TEXT")).toBeTruthy();
    expect(screen.getByText("hinted index")).toBeTruthy();
    expect(screen.getByText("stats off first")).toBeTruthy();
    fireEvent.click(screen.getByRole("button", { name: "Approve plan" }));
    expect(onApprove).toHaveBeenCalled();
    rerender(<PlanReview plan={plan} role="operator" onApprove={onApprove} />);
    expect(screen.queryByRole("button", { name: "Approve plan" })).toBeNull();
  });
});

describe("EventLog", () => {
  it("lists every decision newest first, with who and the metrics at that moment", () => {
    const events = [
      event("plan_approved", 0, {}, { actor: "ada" }),
      event("desired_state", 30, { state: "paused", reason: "batch" }, { actor: "otto" }),
    ];
    const samples = [
      { cluster_id: "c1", ts: at(20), node_id: 1, metrics: { cpu_fraction: 0.55 }, level: "green" as const },
    ];
    render(<EventLog events={events} tasks={{}} samples={samples} />);
    const rows = screen.getAllByRole("row").slice(1);
    expect(rows[0].textContent).toContain("otto asked the run to be paused: batch");
    expect(rows[0].textContent).toContain("CPU 55%");
    expect(rows[1].textContent).toContain("ada approved the dry-run plan");
  });
});

describe("viewRange", () => {
  const H = 3600_000;
  it("opens on the recent past and the next 12 hours, not a run days long", () => {
    const now = 100 * H;
    expect(viewRange(now - 5 * H, now + 80 * H, now, false)).toEqual([now - 2 * H, now + 12 * H]);
    expect(viewRange(now - 5 * H, now + 80 * H, now, true)).toEqual([now - 5 * H, now + 80 * H]);
  });
  it("stays inside a short run", () => {
    const now = 100 * H;
    expect(viewRange(now - H, now + H, now, false)).toEqual([now - H, now + H]);
  });
});
