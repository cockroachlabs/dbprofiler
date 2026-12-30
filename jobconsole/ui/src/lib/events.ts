import type { RunEvent, Task } from "../types";
import { duration, words } from "./format";

const s = (v: unknown) => (v === undefined || v === null ? "" : String(v));

/** One line per event: who did what, and why. */
export function describeEvent(e: RunEvent, tasks: Record<string, Task>): string {
  const d = e.detail;
  const subject = e.task_id ? (tasks[e.task_id]?.name ?? "a task") : "the run";
  const why = (r: unknown) => (s(r) ? `: ${s(r)}` : "");
  switch (e.kind) {
    case "plan_created":
      return `${e.actor} planned ${s(d.tasks)} tasks (dry run)`;
    case "plan_approved":
      return `${e.actor} approved the dry-run plan`;
    case "desired_state":
      return `${e.actor} asked ${subject} to be ${s(d.state)}${why(d.reason)}`;
    case "health":
      return `Health is ${s(d.level)}${why(d.reason)}`;
    case "pause":
      return `Paused work for health${why(d.reason)}`;
    case "recheck":
      return `Re-check ${s(d.count)}${why(d.reason)}`;
    case "resumed":
      return `Resumed after ${s(d.rechecks)} re-check(s)`;
    case "stopped":
      return `Stopped the run${why(d.reason)}`;
    case "admitted":
      return `Admitted ${subject} to the ${s(d.size_class)} lane`;
    case "waiting":
      return `${subject} waits: ${(d.reasons as string[] | undefined)?.join("; ") ?? ""}`;
    case "task_paused":
      return `Paused ${subject} (${s(d.by)})${why(d.reason)}`;
    case "task_resumed":
      return `Resumed ${subject} (${s(d.by)})`;
    case "task_cancelled":
      return `Cancelled ${subject}`;
    case "run_cancelled":
      return "Cancelled the run";
    case "step":
      return `${subject}: ${s(d.step)}${d.done ? " done" : ""}${why(d.note)}`;
    case "succeeded":
      return `${subject} succeeded`;
    case "failed":
      return `${subject} failed${why(d.error)}`;
    case "held_for_health_window":
      return typeof d.seconds === "number"
        ? `${subject} waits out a ${duration(d.seconds)} health window${d.release_slot ? " (its last; its lane slot is free)" : ""} before ${s(d.next_step)}`
        : `${subject} waits out a health window before ${s(d.next_step)}`;
    case "restored":
      return `Put back what ${subject} changed${(d.notes as string[] | undefined)?.length ? `: ${(d.notes as string[]).join("; ")}` : ""}`;
    case "restore_failed":
      return `Could not put back ${(d.left as string[] | undefined)?.join(", ") ?? "what it changed"} for ${subject}; check it by hand`;
    case "manual_action":
      return `Manual action needed for ${subject}${why(d.action)}`;
    case "lane_grown":
      return `Grew the ${s(d.lane)} lane to ${s(d.current)}`;
    case "gate_opened":
      return `${e.actor} opened gate ${s(d.name)}`;
    case "run_finished":
      return "The run finished";
    default:
      return words(e.kind);
  }
}
