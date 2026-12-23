import { gateActions } from "../lib/actions";
import type { Gate, Role } from "../types";

export function Gates({ gates, role, onApprove }: { gates: Gate[]; role: Role; onApprove: (id: string) => void }) {
  if (!gates.length) return null;
  return (
    <section className="gates" aria-label="Gates">
      <h2>Gates</h2>
      <ul>
        {gates.map((g) => (
          <li key={g.id}>
            <span className={`gate-state ${g.state}`}>{g.state === "open" ? "✓ open" : "⏸ closed"}</span>{" "}
            <strong>{g.name}</strong> <span className="muted">({g.kind}{g.rule ? `: ${g.rule}` : ""})</span>
            {g.opened_by && <span className="muted"> · opened by {g.opened_by}</span>}
            {gateActions(g, role) && (
              <button onClick={() => onApprove(g.id)} aria-label={`Open gate ${g.name}`}>
                Open gate
              </button>
            )}
          </li>
        ))}
      </ul>
    </section>
  );
}
