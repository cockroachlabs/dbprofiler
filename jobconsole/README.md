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
jobconsole serve                                # the HTTP API on 127.0.0.1:8080
```

## Development

```sh
cd jobconsole
python3 -m venv .venv && . .venv/bin/activate
pip install -e ".[dev]"
ruff check .
pytest tests/unit
```

Requires Python 3.11 or newer.
