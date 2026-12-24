import type { RestoreWarning } from "../lib/tableTask";

/** Tables the console may have left changed because a restore failed. Shown until a
 * later restore works. The statement is the console's own record of the original
 * setting, for a person to run by hand. */
export function RestoreWarnings({ warnings }: { warnings: RestoreWarning[] }) {
  if (!warnings.length) return null;
  return (
    <section className="restore-warnings" aria-label="Left changed">
      <h2>Check by hand: the console could not put these back</h2>
      <ul>
        {warnings.map((w) => (
          <li key={`${w.task.id}-${w.text}`}>
            {w.text}
            {w.statement && (
              <>
                {" "}To restore it, run:
                <code>{w.statement}</code>
              </>
            )}
          </li>
        ))}
      </ul>
    </section>
  );
}
