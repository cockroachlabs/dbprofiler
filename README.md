# dbprofiler

Data and workload profiling for migrating workloads to CockroachDB, starting with PostgreSQL.

`dbprofiler` connects to a source database, collects a schema and a catalog-derived
data-shape profile, and writes a checksummed ZIP bundle you can share with a migration
team — **without scanning your tables**.

> **Status: pre-release.** The `postgres` subcommand collects and publishes a bundle,
> and the integration suite exercises it end to end against a live PostgreSQL 16. See
> `docs/superpowers/plans/` for the implementation plan.

## Safety boundary

The tool reads catalog and statistics views only. It does not scan user tables.

- No `COUNT(*)`, no table scans. Row counts come from `pg_class.reltuples`.
- No `ANALYZE` against your data. Statistics are read as PostgreSQL already computed them.
- No `CREATE STATISTICS`. Extended statistics are read only where they already exist.
- Credentials never appear on a child process command line, in logs, in errors, or in
  the bundle.

### What a bundle contains

The boundary is about *how* the tool reads, not about what the statistics happen to hold.
PostgreSQL's own statistics embed literal values from your tables — `pg_stats`
most-common values and histogram bounds, extended-statistics most-common value lists —
and `pg_stat_statements` records query text, which is normalized to `$1` placeholders for
DML but kept verbatim for utility statements. `dbprofiler` publishes all of that as
PostgreSQL computed it.

That is deliberate. The bundle's purpose is to drive synthetic data generation and
statistics injection on the target, and both need real value distributions: ordering,
range boundaries, skew, and physical clustering are exactly the properties a digest or a
token would destroy.

**Treat a bundle as carrying a sample of your data, and share it accordingly.** It is not
a full extract — a few hundred values per column at most — but it is not anonymized
either. Read `observations/pg_stats.csv` and `observations/pg_stat_statements.csv` in a
bundle before sending one anywhere you would not send a data sample.

### Mechanical enforcement

The boundary is enforced by the tool, not just documented:

```bash
python3 dbprofiler.py --check-safety
```

That mode reads the tool's own source and exits non-zero on any violation. It enumerates
every SQL statement the tool can issue and checks each one for forbidden operations and
against an explicit relation allowlist — there is no `pg_catalog` wildcard, because that
schema also holds password hashes and large objects. It then parses this file and
verifies there is exactly one child-process call site, that it passes an explicit
environment, that it never uses a shell, and that no connection string with credentials
is present in the source. CI runs it on every commit.

## Requirements

- Python 3.9 or newer. No third-party packages — standard library only.
- `psql` and `pg_dump` version 16 on `PATH`.
- A PostgreSQL 16 server, and a role that can read the catalog and statistics views.

## Collecting at a customer site

The person who owns the source database runs **`dbprofiler-collect.py`**, the
collection-only build: the `postgres` subcommand and its safety audit, without kit
generation, reproduction, or any code that writes to a database. It is generated
from `dbprofiler.py` by removing marked regions — every line of it is a line of
`dbprofiler.py`, in order — committed alongside it, checked current by the unit
suite, and published with its own checksum and attestation. Its bundle is
byte-identical to the full tool's from the same source, and `reproduce --bundle`
takes it from there. [COLLECTING.md](COLLECTING.md) is the runbook to hand them,
including the least-privilege role.

After changing `dbprofiler.py`, rebuild it:

```bash
python3 dbprofiler.py --build-collector dbprofiler-collect.py
```

## Install

Download the script and its checksum from the
[latest release](https://github.com/cockroachlabs/dbprofiler/releases/latest), verify,
then run:

```bash
curl -LO https://github.com/cockroachlabs/dbprofiler/releases/latest/download/dbprofiler.py
curl -LO https://github.com/cockroachlabs/dbprofiler/releases/latest/download/dbprofiler.py.sha256
sha256sum -c dbprofiler.py.sha256
```

On macOS, `shasum -a 256 -c dbprofiler.py.sha256` does the same thing.

The checksum proves the file survived the transfer. To prove it came from this
repository's release workflow and not from someone who could write to the release page,
verify the provenance attestation as well:

```bash
gh attestation verify dbprofiler.py --repo cockroachlabs/dbprofiler
```

That checks a signature made by GitHub's own OIDC identity for this repository, recording
which workflow built the artifact and from which commit. The release workflow publishes
the tagged file unmodified — no version stamping, no rewriting — so the bytes you verify
are the bytes in the tag, and `git show <tag>:dbprofiler.py | diff - dbprofiler.py` is
empty.

It is a single file with no dependencies, so you can read all of it before you run it.

## Usage

```bash
export DBPROFILER_POSTGRES_URL='postgres://...'   # parsed once, never logged

python3 dbprofiler.py postgres --output ./source-profile.zip
```

The connection string may also be passed with `--url`. Either way it is parsed into
libpq environment variables for the child processes and never placed on their command
lines.

Progress goes to stderr; stdout is the path of the bundle and nothing else, so
`OUT=$(python3 dbprofiler.py postgres --output ./source-profile.zip)` works. Restrict
the run with `--schema-include NAME` or `--schema-exclude NAME`, both repeatable.

The catalog is fingerprinted before and after collection. Each query is its own
transaction, so a migration running concurrently would otherwise produce a bundle that
mixed two versions of a schema; if the fingerprints disagree the run fails and writes
nothing. Cancelling with Ctrl-C leaves no partial bundle behind.

Two runs against an unchanged source produce byte-identical *payloads* — entries are
written in a fixed order, with a fixed archive timestamp, so the SHA-256 of every entry
in `manifest.json` can be compared between runs. The manifest itself records when the
collection ran, so the archive as a whole differs run to run by that one field.

## Bundle contents

```text
source-profile.zip
├── manifest.json          # written last; SHA-256 of every other payload
├── schema.sql             # pg_dump --schema-only --no-owner --no-privileges
├── schema_by_table.sql    # the same statements, regrouped one table per section
├── profile.json           # normalized contract
└── observations/
    ├── pg_class.csv             # row and page counts, TOAST presence
    ├── pg_stats.csv             # per-column distribution, ordering, correlation
    ├── pg_stats_ext.csv         # multi-column distribution where it exists
    ├── pg_index.csv             # one row per index key position
    ├── pg_sequence.csv          # sequence parameters
    ├── foreign_keys.csv
    ├── pg_stat_indexes.csv
    ├── pg_stat_tables.csv
    └── pg_stat_statements.csv   # omitted with a warning if the extension is absent
```

`observations/` holds one CSV per statistics source, as close to what the source returned
as the format allows. `profile.json` is the normalized contract derived from them —
versioned, and the thing downstream tooling should read.

`schema.sql` is the pg_dump output byte for byte and stays the authority. `pg_dump`
writes DDL in phase order, though — every `CREATE TABLE`, then every default, then every
constraint, then every index — so one table's definition is scattered over six or more
places. `schema_by_table.sql` is the same statements rearranged for reading: a preamble
of the objects that are not table-scoped, one section per table, and a trailing section
for views, triggers, and anything that spans tables. No SQL is rewritten, and table
sections are emitted in foreign-key dependency order, so the regrouped file still
replays.

`manifest.json` records a SHA-256 of every other entry's uncompressed bytes, so a
recipient can verify the bundle without trusting the transport. It is written last,
after the payloads it hashes, and it lists a warning for every section that was omitted
— an unreadable statistics view or a missing extension degrades the bundle rather than
failing the run.

The bundle is published atomically. It is built in a temporary file beside the
destination, flushed to disk, and moved into place with a rename, so an interrupted run
leaves either the previous bundle or nothing — never a truncated archive.

## Generating a reproduction

A bundle describes a database; `generate` turns that description into the kit that builds
one.

```bash
python3 dbprofiler.py generate --bundle source-profile.zip --scale 1000
```

`--output` defaults to a `-kit` directory beside the bundle, so the pair stays together;
pass it to put the kit somewhere else.

`--target-url`, or `DBPROFILER_TARGET_URL`, records the reproduction target in the kit so
`reproduce.sh` has a default to connect to — the mirror of `DBPROFILER_POSTGRES_URL` on
the collection side. Nothing in the tool connects to it. **Its username and password are
stripped before it is written**: a kit is a directory of files that gets copied and
shared, so the identity is supplied at run time by `PGUSER` and `PGPASSWORD` instead.
`DSN` and `DBPROFILER_TARGET_URL` in the environment both override what was recorded.

It reads the bundle and writes files. It opens no connection and starts no child process,
so it cannot reach either the source or the target — the kit it writes is what an operator
runs, when they choose to.

`--bundle` takes a `.zip` or an extracted directory, at any path, and `--output` is
independent of it, so a bundle can be archived wherever you keep them. Payloads are
verified against `manifest.json` before anything is derived. A bundle that has been
extracted and re-zipped is read as well as a freshly published one: a single top-level
directory prefix is resolved, and macOS resource-fork entries are ignored.

```text
kit/
├── schema.crdb.sql    # CockroachDB schema, one section per table
├── <schema>.yaml      # dbworkload generation definition
├── gen_yaml.py        # rebuilds that definition from the bundle
├── keys.py            # keys that must agree across tables, derived
├── distributions.py   # draws columns from most-common values and histograms
├── workload.py        # the workload, drafted from the bundle's statements
├── gen_import.py      # emits IMPORT INTO, in foreign-key order
├── reproduce.sh       # driver: schema, load, validate, refresh, run
└── README.md          # what was derived, and what still needs judgment
```

`schema.crdb.sql` is grouped by table rather than by kind the way a dump is: each
table's columns, primary key, indexes, foreign keys and index recommendations sit
together, and tables are in foreign-key order so the file applies top to bottom. It is
synthesized from `profile.json`, so it carries no CHECK constraints, no partial-index
predicates and no expression keys — each affected index is emitted commented out and
named, and the header says `schema.sql` remains the source of truth for the real schema.

Recommendations are structural: a foreign key with no index behind it, an index that is a
prefix of another, a primary key that only increases (and will hotspot), a leading column
with too few distinct values. A table with nothing worth saying gets no block.

Column shape is derived from the statistics: type from the declared type, value
frequencies from the most-common lists, null fractions and widths as recorded, and row
counts from the planner's estimates divided by `--scale`. A numeric, date or timestamp
column with a histogram — or an enumerable text column with one — is drawn by the kit's
`distributions.py`: a most-common value at its recorded share, otherwise a value from one of
the equi-depth histogram buckets, chosen uniformly. That keeps skew, the long tail past the
most-common list, and dense and sparse stretches of the range, which a single min/max window
flattens. Columns without a histogram keep the plain generators.

`--procs` is part of the data definition rather than a performance setting. dbworkload
derives one sub-seed per generation process from it, so the same definition generated with
a different `-x` is different data.

Three things do not follow from per-column statistics alone. `generate` derives keys from
the schema, leaves the vocabulary question to a person, and drafts the workload:

- **Keys that span tables** come from `keys.py`. Every single-column primary key and
  unique column is generated as a pure function of its row's ordinal — `ordinal + 1` for
  integers, a hash for uuids, a padded label for text — so keys are unique across
  generation processes without coordination. Every single-column foreign key onto one of
  them picks a parent ordinal and applies the parent's function, so every reference names
  a generated row: the child's own most-common values become the hottest parents, at
  their recorded share, and the rest spread uniformly. A foreign key that is itself unique
  takes parents in order. Identity columns keep `GENERATED BY DEFAULT AS IDENTITY` in
  `schema.crdb.sql`, starting past the generated keys, because the source's inserts omit
  them. Composite keys, keys of other types, and references to a column that is not
  generated are listed in `keys.py` and the kit README and stay independent. The fan-out
  each foreign key should show is listed as a range: child rows per parent row, and at
  most child rows per referenced parent, which divides by a sampled distinct count that
  undercounts a skewed key.
- **Which most-common values are a vocabulary.** They are reproduced verbatim, which is
  right for statuses and types the schema's constraints are written against, and wrong for
  identifiers that should be synthesized at the same shape and cardinality.
- **The workload** is drafted from `observations/pg_stat_statements.csv`. Every SELECT,
  INSERT, UPDATE or DELETE on the kit's schema whose placeholders can each be tied to a
  column — `col = $1`, `col IN ($2, $3)`, a position in an INSERT's column list — becomes
  a transaction in `workload.py`, weighted by its call count. At run time each placeholder
  is bound to a value sampled from the rows already loaded, so reads find rows; an
  INSERT's key columns get freshly minted values instead, so it does not collide, and its
  other columns all come from one sampled row, so combinations a CHECK constraint ties
  together stay together. A date or timestamp a statement writes — an INSERT's value, an
  UPDATE's `SET` — runs with the current time, which is what the source almost always
  wrote. An `ON CONFLICT` that names a partial index by its predicate is
  listed rather than drafted: its literals were normalized away, and PostgreSQL cannot
  match the index through placeholders. The
  busiest 25 statements are drafted. Statements recorded under several queryids — one
  bound to NULL on some calls and a value on others — are merged first. A normalized
  literal beside a single column inside `coalesce`, `nullif`, `greatest` or `least`, like
  `coalesce(sum(amount), $3)`, samples that column, while a `date_trunc` unit is reported,
  not guessed; row-locking clauses (`FOR UPDATE OF a`) are kept and are not read as table
  references; aggregates are transcribed as the source ran them. pg_stat_statements has no
  transaction boundaries, so statements with identical call counts (1,000 or more) that
  include a write or a locking read are drafted as one transaction, ordered locking reads,
  reads, inserts, updates, deletes. Everything else — utility statements, catalog queries,
  CTEs, a placeholder that cannot be tied to one column — is listed in
  `NOT_MODELED` with the reason, and in the kit README. A bundle without
  `pg_stat_statements` gets a stub, as before. Either way `workload.py` carries
  `WORKLOAD_IS_STUB`, and the run step refuses to start while it is `True`.

The generated `README.md` lists these per bundle, with the table it applies to.

Regenerating over an existing kit is safe. The derived files are refreshed, and a `keys.py`
or `workload.py` that differs from a fresh stub is kept and reported rather than
overwritten — so changing `--scale` after implementing a key generator does not cost that
work. A `workload.py` stub that was never touched — its loop, `BOOTSTRAP` and `FINALIZE`
all still empty — is replaced even when an earlier release wrote it, so regenerating picks
up a drafted workload. `--force` replaces the stubs instead.

## Building a reproduction

```bash
export DBPROFILER_POSTGRES_URL='postgres://...'      # the source
export DBPROFILER_TARGET_URL='postgresql://host:26257/reproduction?sslmode=verify-full'
export PGUSER=someone
read -rs PGPASSWORD && export PGPASSWORD

python3 dbprofiler.py reproduce --scale 1000
```

One command, from a downloaded `dbprofiler.py` in any directory: it collects the source
profile, derives a kit beside it, applies the schema, runs the workload's bootstrap,
generates the data, loads every table in foreign-key order, runs finalize, validates the
foreign keys and refreshes the target's statistics.

Add `--run` to drive the workload against the loaded database afterwards
(`--duration`, default 300 seconds; `--concurrency`, default 32):

```bash
python3 dbprofiler.py reproduce --bundle b.zip --scale 1000 --run --duration 600
```

The run is never implied: it is minutes of load on the target. It refuses a
`workload.py` whose `WORKLOAD_IS_STUB` is still `True`, and fails a run that completes no
transaction — dbworkload logs a failing transaction and carries on, so without that check
a broken workload reports success having done nothing.

How much you supply decides where it starts, so a run can be resumed rather than redone:

| Invocation | Starts at |
| --- | --- |
| `reproduce` | collect from `DBPROFILER_POSTGRES_URL` |
| `reproduce --bundle b.zip` | derive a kit from that bundle |
| `reproduce --kit ./b-kit` | drive that kit |

`--workdir` says where a collected bundle and derived kit land (default: the current
directory). `--steps` runs a subset (`schema`, `bootstrap`, `generate`, `load`,
`finalize`, `validate`, `analyze`, `run`), so each stage is independently re-runnable.
The kit's own `reproduce.sh` runs the same sequence and applies the same two checks to its
`run` step.

The target database must already exist; everything inside it is created by the kit.

Each phase connects under its own `application_name`, so the target's statement statistics
keep building the reproduction apart from verifying it: `dbprofiler-datagen` for the
schema, load, validation, `ANALYZE`, bootstrap and finalize, and `dbprofiler-verify` for
the workload run. `--datagen-app-name` and `--verify-app-name` change them; an
`application_name` in the target URL is used for the build when no flag names one. The
kit's `reproduce.sh` uses the same two names, with `--datagen-app-name` and `--app-name`.

This is the one part of the tool that writes to a database, and it writes only to the
target you name. It reuses the same single child-process call site the collector uses, so
the audited guarantees hold unchanged: credentials reach `psql` through the environment,
never on a command line, and `--check-safety` still enforces exactly one call site.
Statements issued against a target are `TARGET_SQL_*` constants, audited separately from
the `SQL_*` constants that address a source.

A key `keys.py` could not derive — composite, or of a type it does not generate — is
generated independently and can stop the load on a duplicate key or a foreign key
violation. The error says so rather than leaving you to infer it from a constraint name,
and the kit's `README.md` lists the affected columns.

## What this release does not do

Deliberately out of scope for now, so that what is here can be reviewed as a whole:

- **PostgreSQL 16 only.** Other majors are refused rather than approximated; the catalog
  and statistics shapes this reads are version-specific.
- **No other source types.** MySQL and Oracle would each be their own subcommand.
- **`generate` does not load anything.** It writes a kit; running it is the operator's
  step, and the kit's README lists what still needs a person's judgment.
- **The drafted workload is a draft.** Transactions are inferred from identical call
  counts, not recorded, and their statement order is a convention. A statement that runs
  only on some of a transaction's paths has its own count and stays separate. Think time,
  and statements it could not bind, are left to a person; `NOT_MODELED` lists the last.
- **Tier 1 workload telemetry only** — table, index, and statement counters. Per-block
  I/O, replication, bgwriter and WAL, and function statistics are not collected.
- **No redaction or masking.** Statistics are published as PostgreSQL computed them.
  There is no mode that suppresses, hashes, or masks the values they contain.
- **No `--schema-file` or `--exclude-code`.** Scope is set with `--schema-include` and
  `--schema-exclude` only.
- **Coarse unsupported-type reporting.** A column is marked supported or not; the bundle
  does not classify *how* an unsupported type should be migrated.
- **No partial-collector recovery.** A statistics source that cannot be read is omitted
  with a warning; there is no retry and no fallback query.

## Development

```bash
python3 -m unittest -v            # unit tests
python3 dbprofiler.py --check-safety
ruff check                        # optional
```

Integration tests run against a PostgreSQL 16 and a CockroachDB in Docker and are skipped
unless configured — a plain `python3 -m unittest` opens no sockets. CI runs them from the same
Compose file; locally you start the server yourself. They build a uniquely named
disposable schema, run the shipped script against it as a subprocess, check the bundle,
and drop the schema again:

```bash
python3 -m unittest integration_test -v
```

See `docs/TESTING.md` for the server and the configuration it needs.

## Releasing

```bash
# 1. Bump VERSION in dbprofiler.py, commit, merge to main.
# 2. Tag the merged commit.
git tag -a v1.2.3 -m 'v1.2.3'
git push origin v1.2.3
```

`.github/workflows/release.yaml` takes it from there: it runs the safety audit and the
unit suite on Python 3.9, refuses to continue if the tag disagrees with `VERSION`,
computes and re-verifies the checksum, attests build provenance, and creates the release
with `dbprofiler.py` and `dbprofiler.py.sha256` attached. It never edits the script, so
the asset is byte-identical to the tag.

`test_dbprofiler.py` holds guard tests over that workflow — trigger, step order,
permissions scope, action pinning, and the absence of any step that could rewrite the
script — so the release path is covered by the same suite as the tool.

## License

MIT. See [LICENSE](LICENSE).
