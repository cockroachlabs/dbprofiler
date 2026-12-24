import type { Gate, Role, Run, RunDesired, Task } from "../types";

export interface RunAction {
  label: string;
  // The desired state to ask for, or "approve" for the dry-run plan.
  state: RunDesired | "approve";
  danger?: boolean;
}

export interface TaskAction {
  label: string;
  state: "running" | "paused" | "cancelled";
  danger?: boolean;
}

const OPERATOR: Role[] = ["operator", "admin"];

export function runActions(run: Run, role: Role): RunAction[] {
  if (run.state === "finished" || run.state === "cancelled") return [];
  if (run.state === "planned") {
    return role === "admin"
      ? [
          { label: "Approve plan", state: "approve" },
          { label: "Cancel", state: "cancelled", danger: true },
        ]
      : [];
  }
  if (!OPERATOR.includes(role)) return [];
  const out: RunAction[] = [];
  const desired = run.desired_state ?? "running";
  if (desired !== "running" || run.state === "stopped") out.push({ label: "Resume", state: "running" });
  if (desired !== "held") out.push({ label: "Hold (start nothing new)", state: "held" });
  if (desired !== "paused") out.push({ label: "Pause running work", state: "paused" });
  if (role === "admin") out.push({ label: "Cancel run", state: "cancelled", danger: true });
  return out;
}

export function taskActions(task: Task, role: Role): TaskAction[] {
  if (!OPERATOR.includes(role)) return [];
  if (["succeeded", "failed", "skipped", "cancelled"].includes(task.state)) return [];
  const out: TaskAction[] = [];
  if (task.state === "running" && task.desired_state !== "paused") out.push({ label: "Pause", state: "paused" });
  if (task.state === "paused" || task.desired_state === "paused") out.push({ label: "Resume", state: "running" });
  if (role === "admin") out.push({ label: "Cancel", state: "cancelled", danger: true });
  return out;
}

export function gateActions(gate: Gate, role: Role): boolean {
  return gate.kind === "manual" && gate.state === "closed" && OPERATOR.includes(role);
}
