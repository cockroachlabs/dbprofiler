import { describe, expect, it } from "vitest";
import { describeEvent } from "./events";
import { event, task } from "./testdata";

const t = task({ name: "rebuild orders_status_idx on app.public.orders" });
const tasks = { [t.id]: t };

describe("describeEvent", () => {
  it("says what a restore put back, or what it could not", () => {
    expect(
      describeEvent(event("restored", 0, { notes: ["restored visibility 1.00 on a"] }, { task_id: t.id }), tasks),
    ).toBe("Put back what rebuild orders_status_idx on app.public.orders changed: restored visibility 1.00 on a");
    expect(
      describeEvent(event("restore_failed", 0, { error: "RestoreIncomplete", left: ["auto stats"] }, { task_id: t.id }), tasks),
    ).toBe("Could not put back auto stats for rebuild orders_status_idx on app.public.orders; check it by hand");
  });

  it("says how long a health window lasts and whether it is the table's last", () => {
    const held = (detail: Record<string, unknown>) =>
      describeEvent(event("held_for_health_window", 0, detail, { task_id: t.id }), tasks);
    expect(held({ next_step: "swap", seconds: 60, release_slot: false })).toBe(
      "rebuild orders_status_idx on app.public.orders waits out a 1 min health window before swap",
    );
    expect(held({ next_step: "swap", seconds: 300, release_slot: true })).toBe(
      "rebuild orders_status_idx on app.public.orders waits out a 5 min health window (its last; its lane slot is free) before swap",
    );
  });

  it("says who did what and why", () => {
    expect(describeEvent(event("desired_state", 0, { state: "paused", reason: "batch" }, { actor: "otto" }), tasks)).toBe(
      "otto asked the run to be paused: batch",
    );
    expect(
      describeEvent(event("desired_state", 0, { state: "running", reason: "" }, { actor: "otto", task_id: t.id }), tasks),
    ).toBe("otto asked rebuild orders_status_idx on app.public.orders to be running");
    expect(describeEvent(event("plan_approved", 0, {}, { actor: "ada" }), tasks)).toBe("ada approved the dry-run plan");
    expect(describeEvent(event("health", 0, { level: "hold", reason: "CPU 85%" }), tasks)).toBe(
      "Health is hold: CPU 85%",
    );
    expect(
      describeEvent(event("task_paused", 0, { by: "health", reason: "P99 high", job_ids: [1] }, { task_id: t.id }), tasks),
    ).toBe("Paused rebuild orders_status_idx on app.public.orders (health): P99 high");
    expect(describeEvent(event("waiting", 0, { reasons: ["disk", "memory"] }, { task_id: t.id }), tasks)).toBe(
      "rebuild orders_status_idx on app.public.orders waits: disk; memory",
    );
    expect(describeEvent(event("gate_opened", 0, { gate: "g1", name: "after pilot" }, { actor: "otto" }), tasks)).toBe(
      "otto opened gate after pilot",
    );
    expect(describeEvent(event("something_new", 0, { a: 1 }), tasks)).toBe("something new");
  });
});
