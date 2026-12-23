// A thin client for the API. The bearer token lives in sessionStorage, so closing the
// tab signs out; it is never written anywhere else.
import type {
  Cluster,
  Edge,
  Gate,
  HealthSample,
  Me,
  OtherJobs,
  Plan,
  Run,
  RunDesired,
  RunEvent,
  Task,
} from "./types";

const KEY = "jobconsole.token";

export class ApiError extends Error {
  constructor(
    public status: number,
    message: string,
  ) {
    super(message);
  }
}

export const token = {
  get: () => sessionStorage.getItem(KEY),
  set: (t: string) => sessionStorage.setItem(KEY, t),
  clear: () => sessionStorage.removeItem(KEY),
};

let onSignedOut: () => void = () => {};
export const whenSignedOut = (fn: () => void) => {
  onSignedOut = fn;
};

async function call<T>(method: string, path: string, body?: unknown): Promise<T> {
  const headers: Record<string, string> = {};
  const t = token.get();
  if (t) headers.Authorization = `Bearer ${t}`;
  if (body !== undefined) headers["Content-Type"] = "application/json";
  const r = await fetch(path, { method, headers, body: body === undefined ? undefined : JSON.stringify(body) });
  if (r.status === 401 && path !== "/api/session") {
    token.clear();
    onSignedOut();
  }
  if (!r.ok) {
    let detail = r.statusText;
    try {
      const j = await r.json();
      detail = typeof j.detail === "string" ? j.detail : "the request was refused";
    } catch {
      // keep the status text
    }
    throw new ApiError(r.status, detail);
  }
  return (r.status === 204 ? undefined : await r.json()) as T;
}

export const api = {
  signIn: (name: string, password: string) =>
    call<{ token: string; user: Me }>("POST", "/api/session", { name, password }),
  signOut: () => call<void>("DELETE", "/api/session"),
  me: () => call<Me>("GET", "/api/me"),
  clusters: () => call<Cluster[]>("GET", "/api/clusters"),
  runs: () => call<Run[]>("GET", "/api/runs"),
  run: (id: string) => call<Run>("GET", `/api/runs/${id}`),
  plan: (id: string) => call<Plan>("GET", `/api/runs/${id}/plan`),
  tasks: (id: string) => call<Task[]>("GET", `/api/runs/${id}/tasks`),
  edges: (id: string) => call<Edge[]>("GET", `/api/runs/${id}/edges`),
  events: (id: string) => call<RunEvent[]>("GET", `/api/runs/${id}/events`),
  gates: (id: string) => call<Gate[]>("GET", `/api/runs/${id}/gates`),
  otherJobs: (id: string) => call<OtherJobs>("GET", `/api/runs/${id}/other-jobs`),
  health: (clusterId: string, since: Date) =>
    call<HealthSample[]>("GET", `/api/clusters/${clusterId}/health?since=${encodeURIComponent(since.toISOString())}`),
  approve: (id: string) => call<Run>("POST", `/api/runs/${id}/approve`),
  setRun: (id: string, state: RunDesired, reason: string) =>
    call<Run>("POST", `/api/runs/${id}/desired-state`, { state, reason }),
  setTask: (id: string, state: "running" | "paused" | "cancelled", reason: string) =>
    call<unknown>("POST", `/api/tasks/${id}/desired-state`, { state, reason }),
  approveGate: (id: string) => call<unknown>("POST", `/api/gates/${id}/approve`),
};
