# Job Console rules

The Job Console under `jobconsole/` runs heavy background work (index rebuilds, later
migrations) on a CockroachDB cluster the operator names, while watching cluster health. Unlike
`dbprofiler.py`, it changes the target cluster on purpose. These rules keep those changes
bounded, visible and reversible. The design is in
`docs/superpowers/specs/2026-12-22-job-console-design.md`.

The **Credentials** and **Public repository** sections of `.claude/rules/development.md` apply
here unchanged. The single-file, stdlib-only and `--check-safety` rules there do not.

## Isolation from dbprofiler

- Everything lives under `jobconsole/`, plus `.github/workflows/jobconsole*.yaml` and this file.
- Never import from or change `dbprofiler.py`, `test_dbprofiler.py` or `integration_test.py`.
- No `__init__.py` in `jobconsole/` or `jobconsole/tests/`: `python -m unittest` at the
  repository root must discover only dbprofiler's tests.
- Releases use tags `jobconsole-v*`. The `v*` tags belong to dbprofiler.

## Dependencies

- Runtime dependencies are declared in `jobconsole/pyproject.toml` and kept few: FastAPI,
  uvicorn, psycopg. Adding one needs a reason in the PR.
- UI dependencies live in `jobconsole/ui/package.json` with a committed lockfile.
- Python 3.11 or newer.

## SQL

- Every statement is a named constant in `src/jobconsole/sql.py`. A query built elsewhere is a
  query a reviewer cannot find. A unit test enforces this.
- Values are always bound parameters. Identifiers (table and index names) are quoted with one
  helper, never formatted in by hand.
- Never `count(*)` or any full scan of customer tables. Table size comes from
  `crdb_internal.tenant_span_stats`, row counts only from existing statistics.
- Never `SET CLUSTER SETTING`. The console changes only per-table settings it records and
  restores, and only when the operator's plan says so.
- `PAUSE JOB`, `RESUME JOB` and `CANCEL JOB` only for jobs the console started and recorded.
  Other jobs are observed, never controlled.
- `CREATE STATISTICS` only as an explicit task in an approved plan, never on its own initiative.

## Changes to the target cluster

- Every step that changes the target is idempotent and starts by checking whether it already
  happened, so a re-run after a crash finishes cleanly.
- Every change that alters behaviour (a table setting, a hidden index) has a recorded
  original value and a restore path that the stop procedure runs.
- Rules decide when work starts, pauses and stops. The optional LLM advisor is read-only and
  writes only to the `suggestions` table.

## Testing

- Test-driven: write the failing test first, then the implementation.
- Unit tests: `pytest jobconsole/tests/unit`. They must not need a database.
- Integration tests run against a local CockroachDB of the supported version and skip unless
  `JOBCONSOLE_TEST_URL` is set. CI sets it and fails if they skip.
- Fixtures are synthetic. Connection strings in tests use only the synthetic values listed
  in `development.md` (`db.invalid`, `example-user`, `example-password`, `example-db`).
- For anything that writes output a person or a support bundle will see (API responses, logs,
  events, reports), plant a credential and assert it is absent from the exact output.
- An integration test that proves a safety property (atomic swap, crash recovery) also shows
  the failure it guards against, so the test is known to be able to fail.

## Committing

- Do not commit unless the user explicitly authorizes it.
- Before committing, run ruff and the unit tests, and check the diff for credentials, URLs,
  debug prints, and customer or internal names.
