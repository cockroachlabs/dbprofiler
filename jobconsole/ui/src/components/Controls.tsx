import { useState } from "react";
import { runActions } from "../lib/actions";
import type { Role, Run, RunDesired } from "../types";

export function Controls({
  run,
  role,
  onAct,
}: {
  run: Run;
  role: Role;
  onAct: (state: RunDesired | "approve", reason: string) => void;
}) {
  const [reason, setReason] = useState("");
  const actions = runActions(run, role).filter((a) => a.state !== "approve");
  if (!actions.length) return null;
  return (
    <section className="controls" aria-label="Run controls">
      <label>
        Reason
        <input value={reason} maxLength={500} onChange={(e) => setReason(e.target.value)} placeholder="logged with your name" />
      </label>
      {actions.map((a) => (
        <button
          key={a.state}
          className={a.danger ? "danger" : undefined}
          onClick={() => {
            if (a.danger && !window.confirm(`${a.label}? Running work is cancelled and changes are restored.`)) return;
            onAct(a.state, reason);
            setReason("");
          }}
        >
          {a.label}
        </button>
      ))}
    </section>
  );
}
