import { describe, expect, it } from "vitest";
import { bytes, duration, ms, pct } from "./format";

describe("format", () => {
  it("formats the units the charts and plan use", () => {
    expect(pct(0.8)).toBe("80%");
    expect(pct(0.125)).toBe("13%");
    expect(ms(0.092)).toBe("92 ms");
    expect(ms(1.5)).toBe("1.50 s");
    expect(bytes(1_500_000_000)).toBe("1.5 GB");
    expect(bytes(999)).toBe("999 B");
    expect(duration(45)).toBe("45 s");
    expect(duration(3 * 3600 + 120)).toBe("3 h 2 min");
    expect(duration(600)).toBe("10 min");
  });
});
