import { cleanup, fireEvent, render, screen } from "@testing-library/react";
import { afterEach, describe, expect, it, vi } from "vitest";
import { at, event, run, T0, task } from "../lib/testdata";
import { chartDefs } from "../lib/charts";
import { layoutRunGraph } from "../lib/runGraph";
import { Controls } from "./Controls";
import { EventLog } from "./EventLog";
import { HealthStrip } from "./HealthStrip";
import { MetricChart } from "./MetricChart";
import { RunProgress } from "./RunProgress";
import { PlanReview } from "./PlanReview";
import { RunGraphView } from "./RunGraph";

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

describe("RunProgress", () => {
  it("gives one overall status of the index rebuilds", () => {
    render(
      <RunProgress
        tasks={[
          task({ action: "stats_off", state: "succeeded" }),
          task({ state: "succeeded" }),
          task({ state: "running" }),
          task({ state: "failed" }),
          task({ state: "pending" }),
        ]}
      />,
    );
    const box = screen.getByLabelText("Progress");
    expect(box.textContent).toContain("Index rebuilds");
    expect(box.textContent).toContain("1 of 4 done");
    expect(box.textContent).toContain("1 running · 1 failed · 1 queued");
    expect(box.textContent).not.toContain("stats");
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
