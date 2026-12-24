import { describe, expect, it } from "vitest";
import { gateActions, runActions, taskActions } from "./actions";
import { run, task } from "./testdata";

describe("actions", () => {
  it("operators hold, pause and resume a running run; admins also cancel", () => {
    expect(runActions(run(), "viewer")).toEqual([]);
    expect(runActions(run(), "operator").map((a) => a.state)).toEqual(["held", "paused"]);
    expect(runActions(run({ desired_state: "paused" }), "operator").map((a) => a.state)).toEqual([
      "running",
      "held",
    ]);
    expect(runActions(run(), "admin").map((a) => a.state)).toEqual(["held", "paused", "cancelled"]);
  });

  it("a finished or cancelled run takes nothing; a planned one only its approval", () => {
    expect(runActions(run({ state: "finished" }), "admin")).toEqual([]);
    expect(runActions(run({ state: "cancelled" }), "admin")).toEqual([]);
    expect(runActions(run({ state: "planned" }), "admin").map((a) => a.label)).toEqual([
      "Approve plan",
      "Cancel",
    ]);
    expect(runActions(run({ state: "planned" }), "operator")).toEqual([]);
  });

  it("task controls follow the task's state and the role", () => {
    expect(taskActions(task({ state: "running" }), "operator").map((a) => a.state)).toEqual(["paused"]);
    expect(taskActions(task({ state: "paused" }), "operator").map((a) => a.state)).toEqual(["running"]);
    expect(taskActions(task({ state: "running" }), "admin").map((a) => a.state)).toEqual([
      "paused",
      "cancelled",
    ]);
    expect(taskActions(task({ state: "pending" }), "admin").map((a) => a.state)).toEqual(["cancelled"]);
    expect(taskActions(task({ state: "succeeded" }), "admin")).toEqual([]);
    expect(taskActions(task({ state: "running" }), "viewer")).toEqual([]);
  });

  it("an operator opens a closed manual gate; automatic gates open on their own", () => {
    const g = { id: "g", run_id: "r1", name: "after pilot", rule: null, opened_by: null, opened_at: null };
    expect(gateActions({ ...g, kind: "manual", state: "closed" }, "operator")).toBe(true);
    expect(gateActions({ ...g, kind: "manual", state: "closed" }, "viewer")).toBe(false);
    expect(gateActions({ ...g, kind: "manual", state: "open" }, "admin")).toBe(false);
    expect(gateActions({ ...g, kind: "automatic", state: "closed" }, "admin")).toBe(false);
  });
});
