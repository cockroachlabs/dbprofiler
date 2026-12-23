import { describe, expect, it } from "vitest";
import { runProgress } from "./progress";
import { task } from "./testdata";

describe("runProgress", () => {
  it("counts every index of every table task by where its table task stands", () => {
    const tasks = [
      task({ indexes: ["a", "b"], state: "succeeded" }),
      task({ indexes: ["c", "d", "e"], state: "running", current_step: "2:create_copy" }),
      task({ indexes: ["f"], state: "paused", current_step: "1:create_copy" }),
      task({ indexes: ["g", "h"], state: "failed", current_step: "2:check" }),
      task({ indexes: ["i"], state: "ready" }),
      task({ indexes: ["j", "k"], state: "pending" }),
      task({ indexes: ["l"], state: "cancelled" }),
    ];
    expect(runProgress(tasks)).toEqual({
      tables: 7,
      total: 12,
      done: 4,
      running: 1,
      paused: 1,
      failed: 1,
      queued: 4,
      skipped: 1,
    });
  });

  it("the auto-stats steps of a table are not counted", () => {
    const t = task({ indexes: ["a", "b"], turnOff: true, state: "running", current_step: "stats_off" });
    expect(runProgress([t])).toMatchObject({ total: 2, done: 0, running: 1, queued: 1 });
  });
});
