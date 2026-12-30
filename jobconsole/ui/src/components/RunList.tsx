import { api } from "../api";
import { clock } from "../lib/format";
import { usePoll } from "../usePoll";

export function RunList() {
  const { data, error } = usePoll(async () => ({ runs: await api.runs(), clusters: await api.clusters() }), 15_000, []);
  if (error) return <p role="alert">{error}</p>;
  if (!data) return <p className="muted">Loading…</p>;
  const clusterName = Object.fromEntries(data.clusters.map((c) => [c.id, c.name]));
  const runs = [...data.runs].sort((a, b) => b.created_at.localeCompare(a.created_at));
  return (
    <main>
      <h1>Runs</h1>
      {runs.length === 0 ? (
        <p>No runs yet. Plan one with <code>jobconsole plan</code> or the API.</p>
      ) : (
        <table className="run-list">
          <thead>
            <tr>
              <th>Run</th>
              <th>Cluster</th>
              <th>Database</th>
              <th>State</th>
              <th>Created</th>
            </tr>
          </thead>
          <tbody>
            {runs.map((r) => (
              <tr key={r.id}>
                <td>
                  <a href={`#/runs/${r.id}`}>{r.name}</a>
                </td>
                <td>{clusterName[r.cluster_id] ?? ""}</td>
                <td>{r.policy.database ?? ""}</td>
                <td>
                  {r.state}
                  {r.desired_state && r.desired_state !== "running" ? ` (${r.desired_state})` : ""}
                </td>
                <td className="num">
                  {new Date(r.created_at).toLocaleDateString()} {clock(r.created_at)}
                </td>
              </tr>
            ))}
          </tbody>
        </table>
      )}
    </main>
  );
}
