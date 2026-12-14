# Testing

Three suites, in increasing order of what they need from you.

| Suite | Command | Needs |
| --- | --- | --- |
| Safety audit | `python3 dbprofiler.py --check-safety` | nothing |
| Unit | `python3 -m unittest -v` | nothing |
| Integration | `python3 -m unittest integration_test -v` | a local PostgreSQL 16 |
| Reproduction | `python3 -m unittest integration_test.TestReproduceIntoCockroachDB -v` | a local CockroachDB, `dbworkload`, `psql` |

The first two open no sockets and start no containers. Run both before every commit.
CI runs all three, on every pull request and every push to `main`.

## The safety audit

```bash
python3 dbprofiler.py --check-safety
```

Reads the tool's own source and exits non-zero on a violation: a SQL constant containing
a forbidden operation, a relation outside the allowlist, more than one child-process call
site, a missing `env=`, a `shell=`, or a credentialed URL literal. It is the check that
has to pass; the others tell you whether the tool works, this one tells you whether it is
still safe.

## Unit tests

```bash
python3 -m unittest -v
```

No network, no database, no container. Collector tests replay recorded `psql --csv`
output from `testdata/golden/`; every value in there is synthetic.

## Integration tests

These run the whole tool against a real PostgreSQL 16 and are **skipped unless
configured**, so a plain `python3 -m unittest` stays offline. They need one environment
variable:

- `DBPROFILER_POSTGRES_TEST_URL` — a connection string for a database you are willing to
  have fixtures created and dropped in.

CI runs this suite too, on every pull request and every push to `main`, from the same
`docker-compose.postgres-test.yml` you use here — a second server definition written for
CI is how the two would quietly stop agreeing about `shared_preload_libraries`. There the
variables come from the job's environment rather than `.env.test.local`, since Compose
interpolates from the process environment either way, and the job fails if the suite would
skip: a green run has to mean the tests ran, not that they were configured out.

### Configuration lives in `.env.test.local`

Create that file yourself; it is gitignored and must never be committed, echoed, or
pasted into an issue. Confirm before you write anything into it:

```bash
git check-ignore -v .env.test.local   # must print a .gitignore line and exit 0
```

It defines, one `NAME=value` per line:

| Variable | Used by |
| --- | --- |
| `DBPROFILER_TEST_PGUSER` | Compose, as `POSTGRES_USER` |
| `DBPROFILER_TEST_PGPASSWORD` | Compose, as `POSTGRES_PASSWORD` |
| `DBPROFILER_TEST_PGDATABASE` | Compose, as `POSTGRES_DB` |
| `DBPROFILER_TEST_PGPORT` | Compose, the loopback port to publish |
| `DBPROFILER_POSTGRES_URL` | the tool, when you run it by hand |
| `DBPROFILER_POSTGRES_TEST_URL` | the integration suite |

Both URLs point at `127.0.0.1` on `DBPROFILER_TEST_PGPORT` with the user, password, and
database above. There is deliberately no committed example file: an example env file is
where a real connection string eventually gets pasted, and nobody reviewing the diff can
tell that the value in it was supposed to be fake.

Pick throwaway values. The container is disposable and reachable only from this machine.

### Start the server

Every Compose subcommand interpolates the file, so every one of them needs
`--env-file` — not just `up`. An alias keeps that from being something you can forget:

```bash
alias pgtest='docker compose --env-file .env.test.local -f docker-compose.postgres-test.yml'
pgtest up -d --wait
```

`--wait` blocks until the health check passes, so the next command cannot race the first
connection. The Compose file publishes the port on `127.0.0.1` only, starts the server
with `shared_preload_libraries=pg_stat_statements`, and runs
`testdata/postgres-test-init.sql` on first boot to create the extension in the target
database.

Check it without printing anything secret:

```bash
pgtest ps --format '{{.Name}} {{.Status}}'
pgtest exec -T postgres sh -c 'psql -U "$POSTGRES_USER" -d "$POSTGRES_DB" \
    -Atc "select extname from pg_extension"'
```

The credentials are expanded by the shell inside the container, from the environment the
server already has, so they never appear in your history or in the command line of a
process on your machine. You should see `pg_stat_statements` listed; if you do not, the
volume predates the init script — see the reset below.

Podman works too: `docker compose` delegates to `podman-compose` if that is what is
installed. The Compose file uses no Docker-specific extension. Verified against
PostgreSQL 16.15 under Podman 5.8.

### Run the suite

```bash
set -a; . ./.env.test.local; set +a
python3 -m unittest integration_test -v
```

`set -a` exports each assignment as it is read, and `set +a` turns that back off; nothing
is echoed. Prefer a subshell — `( set -a; . ./.env.test.local; set +a; python3 -m unittest
integration_test -v )` — if you would rather the variables not outlive the run.

If the suite reports skips instead of results, the required variable is unset. Check
without revealing its value:

```bash
[ -n "${DBPROFILER_POSTGRES_TEST_URL-}" ] && echo set || echo MISSING
```

### Stop, and reset

```bash
# Stop, keep the data.
pgtest down

# Stop and delete the volume. Do this after changing the init script or the
# server command line -- the init script only runs against an empty volume, so
# a stale volume will not have the extension.
pgtest down -v
```

`down -v` destroys the test database. That is the intent: nothing in it is worth keeping,
and a reused volume is how a fixture from an earlier run leaks into a later assertion.

## Before you commit

```bash
python3 dbprofiler.py --check-safety
python3 -m unittest -v
python3.9 -m unittest        # the oldest supported version
ruff check                   # optional, development-only
git diff --staged            # read it for credentials, URLs, and debug prints
```

Run the suite on a real 3.9 interpreter, not just a 3.9 grammar check. `ast.parse` with
`feature_version=(3, 9)` catches syntax and nothing else, and this does not break as
syntax: `dbprofiler.py` and `integration_test.py` have `from __future__ import
annotations`, so their annotations are never evaluated, but `test_dbprofiler.py` does
not — a `str | None` in a signature there parses on every version and raises `TypeError`
at import time on 3.9. The CI matrix covers 3.9 through 3.14; this is how you find out
before the push rather than after.

Nothing about the tool needs `ruff` or `mypy` at runtime; they are development aids and
must never become dependencies.

## A note on writing tests here

For anything that writes a bundle, assert on the exact bytes on disk — the archive as
stored *and* every member decompressed, because a DEFLATE-compressed literal is invisible
to a search of the raw file. `zip_bytes()` in `test_dbprofiler.py` does both.

Which direction the assertion runs depends on what was planted. A statistic value is
published deliberately, so plant one and prove it arrives *intact*: that catches a
collector that silently drops a column or an encoder that mangles a separator, which an
assertion of absence would not. A credential has no route into a bundle at all, so for
those the assertion stays negative.

## Reproduction tests

The other half of the tool: `reproduce` driving a kit into a real CockroachDB. The suite
writes a synthetic bundle — two tables and a handful of `pg_stat_statements` rows — runs
the shipped script's `reproduce --bundle ... --run` against a uniquely named
`dbprofiler_it_` database, checks every table loaded and every drafted transaction shape
ran, runs the kit's own `reproduce.sh --start-at run`, confirms a stub workload is refused,
and drops the database.

Skipped unless `DBPROFILER_CRDB_TEST_URL` is set. It needs `dbworkload` (with its
`postgres` extra) and `psql` on `PATH`.

```bash
DBPROFILER_TEST_CRDB_PORT=26257 \
    docker compose -f docker-compose.cockroach-test.yml up -d --wait

DBPROFILER_CRDB_TEST_URL='postgresql://root@127.0.0.1:26257/defaultdb?sslmode=disable' \
    python3 -m unittest integration_test.TestReproduceIntoCockroachDB -v

docker compose -f docker-compose.cockroach-test.yml down -v
```

The server is insecure, in memory and on loopback, so there is no credential to keep out
of `.env.test.local`. CI runs this as the `reproduce` job, with the same guard as the
integration job: it fails if the suite would skip.
