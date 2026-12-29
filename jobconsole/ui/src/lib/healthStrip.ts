import type { Level, OtherJobs, Run, RunEvent } from "../types";
import { clock } from "./format";

export interface Strip {
  level: Level | null;
  text: string;
  note: string | null;
}

const LABEL: Record<Level, string> = { green: "Green", hold: "Holding", pause: "Paused", stop: "Stopped" };

function last(events: RunEvent[], kind: string): RunEvent | undefined {
  for (let i = events.length - 1; i >= 0; i -= 1) if (events[i].kind === kind) return events[i];
  return undefined;
}

function operatorNote(run: Run, events: RunEvent[]): string | null {
  if (run.desired_state !== "held" && run.desired_state !== "paused") return null;
  const asked = [...events]
    .reverse()
    .find((e) => e.kind === "desired_state" && e.task_id === null && e.detail.state === run.desired_state);
  const who = asked ? ` by ${asked.actor}` : "";
  const why = asked && asked.detail.reason ? `: ${String(asked.detail.reason)}` : "";
  return `${run.desired_state === "held" ? "Held" : "Paused"}${who}${why}`;
}

/** The health strip: the level and the controller's reason in one line. */
export function healthStrip(run: Run, events: RunEvent[]): Strip {
  const level = (run.health_level ?? null) as Level | null;
  if (run.state === "planned") {
    return { level, text: "Waiting for the dry-run plan to be approved", note: null };
  }
  if (run.state === "finished") return { level, text: "Finished", note: null };
  if (run.state === "cancelled") return { level, text: "Cancelled", note: null };
  if (run.state === "stopped") {
    const stopped = last(events, "stopped");
    const reason = stopped ? String(stopped.detail.reason ?? "") : "";
    return {
      level: "stop",
      text: reason ? `Stopped: ${reason}` : "Stopped",
      note: "The run waits for a person.",
    };
  }
  const health = last(events, "health");
  if (!health && !level) return { level: null, text: "No health reading yet", note: operatorNote(run, events) };
  const shown = (health?.detail.level as Level | undefined) ?? level ?? "hold";
  const reason = health ? String(health.detail.reason ?? "") : "";
  return {
    level: shown,
    text: reason ? `${LABEL[shown]}: ${reason}` : LABEL[shown],
    note: operatorNote(run, events),
  };
}

/** The other-jobs line under the strip. A failed read says what went wrong (the server
 * words it) and keeps the last good reading with its time; a failed request to the
 * console itself says only that the line is not available. */
export function otherJobsLine(data: OtherJobs | null | undefined, error: string | null | undefined): string | null {
  if (data) {
    const last = data.problem ? data.last_seen : null;
    if (!last) return data.line;
    const what = last.line.replace(/^Other jobs: /, "");
    return `${data.line}. Last seen at ${clock(last.checked_at)}: ${what}`;
  }
  return error ? "Other jobs: not available right now" : null;
}
