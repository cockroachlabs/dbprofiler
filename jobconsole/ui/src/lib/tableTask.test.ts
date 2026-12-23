import { describe, expect, it } from "vitest";
import { indexSegments, indexStates, restoreWarnings, stepLabel } from "./tableTask";
import { T0, at, event, task } from "./testdata";

const three = ["a_idx", "b_idx", "c_idx"];

describe("indexStates", () => {
  it("a queued table has every index queued", () => {
    expect(indexStates(task({ indexes: three, state: "pending" }))).toEqual(["queued", "queued", "queued"]);
  });

  it("indexes before the current step are done, the current one shares the task state", () => {
    const t = task({ indexes: three, state: "running", current_step: "2:create_copy" });
    expect(indexStates(t)).toEqual(["done", "running", "queued"]);
    expect(indexStates({ ...t, state: "paused" })).toEqual(["done", "paused", "queued"]);
  });

  it("auto stats off counts as the first index starting, the restore as all done", () => {
    expect(indexStates(task({ indexes: three, state: "running", current_step: "stats_off" }))).toEqual([
      "running",
      "queued",
      "queued",
    ]);
    expect(indexStates(task({ indexes: three, state: "running", current_step: "stats_restore" }))).toEqual([
      "done",
      "done",
      "done",
    ]);
  });

  it("a failed table: done before, failed at, and not run after the index that failed", () => {
    const t = task({ indexes: three, state: "failed", current_step: "2:check" });
    expect(indexStates(t)).toEqual(["done", "failed", "not_run"]);
  });

  it("a succeeded table has every index done; a cancelled one keeps what it finished", () => {
    expect(indexStates(task({ indexes: three, state: "succeeded", current_step: "3:drop_old" }))).toEqual([
      "done",
      "done",
      "done",
    ]);
    expect(indexStates(task({ indexes: three, state: "cancelled", current_step: "2:swap" }))).toEqual([
      "done",
      "not_run",
      "not_run",
    ]);
    expect(indexStates(task({ indexes: three, state: "cancelled" }))).toEqual(["not_run", "not_run", "not_run"]);
  });
});

describe("stepLabel", () => {
  it("names the index a step works on", () => {
    expect(stepLabel(task({ indexes: three, current_step: "2:create_copy" }))).toBe("b_idx (2 of 3): create_copy");
    expect(stepLabel(task({ indexes: three, current_step: "stats_off" }))).toBe("auto stats off");
    expect(stepLabel(task({ indexes: three, current_step: "stats_restore" }))).toBe("restore auto stats");
    expect(stepLabel(task({ indexes: three }))).toBe("");
  });
});

describe("indexSegments", () => {
  it("finished indexes end where their last step finished; the rest share what is left by estimate", () => {
    const t = task({
      indexes: three,
      indexEst: [100, 100, 200],
      state: "running",
      current_step: "2:verify",
      started_at: at(0),
    });
    const events = [
      event("step", 10, { step: "1:create_copy", done: true }, { task_id: t.id }),
      event("step", 150, { step: "1:drop_old", done: true }, { task_id: t.id }),
    ];
    const segs = indexSegments(t, events, T0, T0 + 450_000);
    expect(segs.map((s) => [s.name, s.state, s.start, s.end])).toEqual([
      ["a_idx", "done", T0, T0 + 150_000],
      ["b_idx", "running", T0 + 150_000, T0 + 250_000],
      ["c_idx", "queued", T0 + 250_000, T0 + 450_000],
    ]);
  });

  it("a queued table splits its estimated bar by each index's estimate", () => {
    const t = task({ indexes: ["a", "b"], indexEst: [300, 100], state: "pending" });
    const segs = indexSegments(t, [], T0, T0 + 400_000);
    expect(segs.map((s) => [s.start, s.end])).toEqual([
      [T0, T0 + 300_000],
      [T0 + 300_000, T0 + 400_000],
    ]);
  });

  it("ignores other tasks' events and keeps boundaries inside the bar", () => {
    const t = task({ indexes: ["a", "b"], state: "running", current_step: "2:check", started_at: at(0) });
    const events = [
      event("step", 50, { step: "1:drop_old", done: true }, { task_id: "someone-else" }),
      event("step", 900, { step: "1:drop_old", done: true }, { task_id: t.id }),
    ];
    const segs = indexSegments(t, events, T0, T0 + 100_000);
    expect(segs[0].end).toBe(T0 + 100_000);
    expect(segs[1]).toMatchObject({ start: T0 + 100_000, end: T0 + 100_000 });
  });
});

describe("restoreWarnings", () => {
  it("warns about a table whose auto-stats setting could not be put back, with the statement", () => {
    const t = task({ indexes: three, turnOff: true, state: "failed", name: "rebuild 3 indexes on app.public.orders" });
    t.spec.table = "app.public.orders";
    const events = [
      event("step", 1, { step: "stats_off", done: true }, { task_id: t.id }),
      event("failed", 5, { step: "2:check", error: "x" }, { task_id: t.id }),
      event("restore_failed", 5, { error: "RestoreIncomplete", left: ["auto stats"] }, { task_id: t.id }),
    ];
    expect(restoreWarnings([t], events)).toEqual([
      {
        task: t,
        text: "Automatic statistics may still be off on app.public.orders.",
        statement: "ALTER TABLE app.public.orders RESET (sql_stats_automatic_collection_enabled);",
      },
    ]);
  });

  it("an explicit original value is set back as it was", () => {
    const t = task({ turnOff: true, restore: "true", state: "failed" });
    const events = [
      event("step", 1, { step: "stats_off", done: true }, { task_id: t.id }),
      event("restore_failed", 5, { error: "OperationalError" }, { task_id: t.id }),
    ];
    expect(restoreWarnings([t], events)[0].statement).toBe(
      `ALTER TABLE ${t.spec.table} SET (sql_stats_automatic_collection_enabled = true);`,
    );
  });

  it("a later successful restore or restore step clears the warning", () => {
    const t = task({ turnOff: true, state: "paused" });
    const off = event("step", 1, { step: "stats_off", done: true }, { task_id: t.id });
    const failed = event("restore_failed", 5, { left: ["auto stats"] }, { task_id: t.id });
    expect(restoreWarnings([t], [off, failed, event("restored", 9, { notes: [] }, { task_id: t.id })])).toEqual([]);
    expect(
      restoreWarnings([t], [off, failed, event("step", 9, { step: "stats_restore", done: true }, { task_id: t.id })]),
    ).toEqual([]);
  });

  it("no warning when the task never turned auto stats off, or only an index was left", () => {
    const keeps = task({ turnOff: false, state: "failed" });
    const plain = [event("restore_failed", 5, { left: ["auto stats"] }, { task_id: keeps.id })];
    expect(restoreWarnings([keeps], plain)).toEqual([]);
    const before = task({ turnOff: true, state: "failed" });
    expect(restoreWarnings([before], [event("restore_failed", 5, { left: ["auto stats"] }, { task_id: before.id })])).toEqual([]);
  });

  it("an index left hidden is named, with no statement to guess", () => {
    const t = task({ indexes: ["a_idx"], state: "failed" });
    const events = [event("restore_failed", 5, { left: ["visibility of a_idx"] }, { task_id: t.id })];
    expect(restoreWarnings([t], events)).toEqual([
      { task: t, text: `Could not put back visibility of a_idx on ${t.spec.table}; check it by hand.`, statement: null },
    ]);
  });
});
