import type { Plan, Role } from "../types";

export function PlanReview({ plan, role, onApprove }: { plan: Plan; role: Role; onApprove: () => void }) {
  return (
    <section className="plan-review" aria-label="Dry-run plan">
      <h2>Dry-run plan · {plan.tasks} tasks</h2>
      <p>Nothing changes on the cluster until an admin approves this plan.</p>
      {plan.warnings.length > 0 && (
        <div className="warnings">
          <h3>Needs your attention</h3>
          <ul>
            {plan.warnings.map((w) => (
              <li key={w}>{w}</li>
            ))}
          </ul>
        </div>
      )}
      {plan.notes.length > 0 && (
        <div className="notes">
          <h3>Decisions the planner made</h3>
          <ul>
            {plan.notes.map((n) => (
              <li key={n}>{n}</li>
            ))}
          </ul>
        </div>
      )}
      <pre className="plan-text">{plan.text}</pre>
      {role === "admin" && <button onClick={onApprove}>Approve plan</button>}
    </section>
  );
}
