# Job Console

A load-aware scheduler for heavy background work on a CockroachDB cluster: secondary-index
rebuilds first, migrations later. It reads cluster health over SQL, admits work into
size-based lanes, pauses its own jobs when the cluster is under pressure, and shows all of
it in a web UI.

**Status: under construction.** Nothing here is ready to run against a real cluster yet.

- Design: [`docs/superpowers/specs/2026-12-22-job-console-design.md`](../docs/superpowers/specs/2026-12-22-job-console-design.md)
- Plan: [`docs/superpowers/plans/2026-12-22-job-console-v1.md`](../docs/superpowers/plans/2026-12-22-job-console-v1.md)
- Rules for contributors: [`.claude/rules/jobconsole.md`](../.claude/rules/jobconsole.md)

The Job Console is separate from `dbprofiler.py`. It has its own dependencies, tests and
releases (`jobconsole-v*` tags), and it changes the target cluster on purpose, which
`dbprofiler.py` never does.

## Command line

The control database's connection string is read from `JOBCONSOLE_CONTROL_URL`, never
from the command line. A cluster is registered by a reference to where its connection
string is kept (`env:JOBCONSOLE_<NAME>` or `file:/absolute/path`), never the string itself.

```sh
jobconsole init
jobconsole user add ada --role admin            # asks for the password
jobconsole cluster add prod --secret env:JOBCONSOLE_PROD_URL
jobconsole preflight prod --database app        # prints the GRANTs for anything missing
jobconsole plan prod --database app --name first-pass
jobconsole approve <run-id>
jobconsole run <run-id>
jobconsole status <run-id>
jobconsole serve --ui-dir ui/dist               # the API and the web UI on 127.0.0.1:8080
```

## Web UI

`ui/` is a React and TypeScript app built with Vite into static files that `jobconsole
serve --ui-dir` serves beside the API. Sign in with a local user. For a run it shows:

- the health strip (level and the controller's reason in one line) and the other-jobs line
  (jobs the console did not start, read from the cluster at most every 15 seconds);
- one overall status: index rebuilds done of total, with running, paused, failed and
  queued counts;
- the run graph: one track per lane, its slots as sub-tracks, tasks at their real times
  and queued ones at their estimated start, dependency edges, the small lane as one band;
- charts per node with hold and pause lines and markers where work was paused or resumed;
- controls by role (hold, pause, resume, cancel; task pause, resume, cancel; open a gate;
  approve the dry-run plan) and the event log with who, why and the metrics then.

The charts read health samples (`GET /api/clusters/{id}/health`). Each sample's `metrics`
uses these keys, all optional: `qps`, `p50_seconds`, `p99_seconds`, `cpu_fraction`,
`memory_fraction`, `io_overload`, `disk_free_fraction`. The controller saves one sample
per fresh node every 30 seconds while its run is running, held or paused: QPS is the
node's rate since the previous sample, and the two disk metrics are the node's worst
store. Stale or unreported nodes are left out rather than drawn as zeros.

## Development

```sh
cd jobconsole
python3 -m venv .venv && . .venv/bin/activate
pip install -e ".[dev]"
ruff check .
pytest tests/unit
```

Requires Python 3.11 or newer.

The UI needs Node.js 22:

```sh
cd jobconsole/ui
npm ci
npm test            # unit tests (Vitest)
npm run build       # into ui/dist
npm run dev         # live reload, with /api proxied to a local `jobconsole serve`
```

The Playwright smoke test seeds a throwaway control database on a local CockroachDB and
serves the built UI against it. Set `JOBCONSOLE_TEST_URL` to a disposable local cluster, as
for the integration tests, then run `npx playwright test` (`JOBCONSOLE_PYTHON` names the
Python that has `jobconsole` installed, if not `python3`).
