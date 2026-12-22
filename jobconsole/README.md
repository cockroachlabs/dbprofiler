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

## Development

```sh
cd jobconsole
python3 -m venv .venv && . .venv/bin/activate
pip install -e ".[dev]"
ruff check .
pytest tests/unit
```

Requires Python 3.11 or newer.
