import { describe, expect, it } from "vitest";
import { runProgress } from "./progress";
import { task } from "./testdata";

describe("runProgress", () => {
  it("counts index rebuilds by state and leaves the auto-stats steps out", () => {
    const tasks = [
      task({ action: "stats_off", state: "succeeded" }),
      task({ state: "succeeded" }),
      task({ state: "succeeded" }),
      task({ state: "running" }),
      task({ state: "paused" }),
      task({ state: "failed" }),
      task({ state: "ready" }),
      task({ state: "pending" }),
      task({ state: "skipped" }),
      task({ state: "cancelled" }),
      task({ action: "stats_restore", state: "pending" }),
    ];
    expect(runProgress(tasks)).toEqual({
      total: 9,
      done: 2,
      running: 1,
      paused: 1,
      failed: 1,
      queued: 2,
      skipped: 2,
    });
  });

});
