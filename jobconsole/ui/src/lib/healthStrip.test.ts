import { describe, expect, it } from "vitest";
import { healthStrip } from "./healthStrip";
import { event, run } from "./testdata";

describe("healthStrip", () => {
  it("says the level and the controller's reason in one line", () => {
    const events = [
      event("health", 10, { level: "hold", reason: "CPU 85% on node 2 over the 80% hold limit" }),
      event("health", 20, { level: "pause", reason: "P99 92 ms on node 1 over the 80 ms limit" }),
    ];
    expect(healthStrip(run({ health_level: "pause" }), events)).toEqual({
      level: "pause",
      text: "Paused: P99 92 ms on node 1 over the 80 ms limit",
      note: null,
    });
  });

  it("is green and healthy", () => {
    const s = healthStrip(run(), [event("health", 5, { level: "green", reason: "Healthy" })]);
    expect(s.text).toBe("Green: Healthy");
  });

  it("waits for a first reading", () => {
    expect(healthStrip(run({ health_level: null }), []).text).toBe("No health reading yet");
  });

  it("a planned run waits for its dry-run approval", () => {
    const s = healthStrip(run({ state: "planned", health_level: null }), []);
    expect(s.text).toBe("Waiting for the dry-run plan to be approved");
  });

  it("a stopped run gives the stop reason and waits for a person", () => {
    const s = healthStrip(run({ state: "stopped", health_level: "stop" }), [
      event("stopped", 30, { reason: "Live nodes 2 of 3 expected", restored: [] }),
    ]);
    expect(s).toEqual({
      level: "stop",
      text: "Stopped: Live nodes 2 of 3 expected",
      note: "The run waits for a person.",
    });
  });

  it("notes when an operator held or paused the run, and who", () => {
    const events = [
      event("health", 5, { level: "green", reason: "Healthy" }),
      event("desired_state", 9, { state: "held", reason: "batch window" }, { actor: "otto" }),
    ];
    const s = healthStrip(run({ desired_state: "held" }), events);
    expect(s.note).toBe("Held by otto: batch window");
  });

  it("a finished run says so", () => {
    expect(healthStrip(run({ state: "finished" }), []).text).toBe("Finished");
  });
});
