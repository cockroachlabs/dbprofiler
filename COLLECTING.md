# Collecting a source profile

This page is for the person running the collection against their own PostgreSQL
database. It takes a few minutes, puts no measurable load on the server, and
produces one file to send back: a profile bundle.

You run `dbprofiler-collect.py`, the collection-only build of dbprofiler. It reads
catalog and statistics views and writes a ZIP. It cannot generate data, write to a
database, or run a workload: that code is not in the file.

## What it reads, and what it does not

- **It reads** the schema (through `pg_dump --schema-only`), the catalog, the
  planner's statistics (`pg_stats`, `pg_stats_ext`, `pg_class`), index and table
  activity counters, and `pg_stat_statements`.
- **It does not read your tables.** No `SELECT` from user tables, no `COUNT(*)`, no
  `ANALYZE`, no `CREATE STATISTICS`. Row counts are the planner's own estimates.
- **This is enforced by the file itself.** `python3 dbprofiler-collect.py
  --check-safety` lists every SQL statement the file can issue, checks each against
  an allowlist of catalog and statistics relations, and confirms there is exactly
  one place it starts a child process (`psql` or `pg_dump`), with credentials passed
  through the environment only.

**What the bundle contains.** PostgreSQL's statistics include literal values from
your tables: the most-common values and histogram bounds of each column (a few
hundred values per column at most), and normalized query text from
`pg_stat_statements` (literals replaced by `$1`, `$2`, except in utility
statements). These are published as PostgreSQL computed them, because their order
and skew are what the profile is for. **Treat the bundle as a small sample of your
data** and review it before sending (see below).

## Requirements

- Python 3.9 or newer. No packages to install.
- The PostgreSQL 16 client tools `psql` and `pg_dump` on `PATH`, version 16.
- Network access from where you run it to the database.
- A PostgreSQL 16 server.
- The `pg_stat_statements` extension installed in the database, for the workload
  profile. Without it the bundle still has the schema and data profile, and the
  manifest records a warning.

## 1. Create a role for the collection

Run as a superuser or the database owner, replacing the database and schema names.
Repeat the last two grants for each schema you want profiled.

```sql
CREATE ROLE dbprofiler_collector LOGIN PASSWORD '<choose one>';
GRANT CONNECT ON DATABASE your_database TO dbprofiler_collector;
GRANT pg_read_all_stats TO dbprofiler_collector;
GRANT USAGE ON SCHEMA your_schema TO dbprofiler_collector;
GRANT SELECT ON ALL TABLES IN SCHEMA your_schema TO dbprofiler_collector;
```

Why each grant is needed:

| Grant | Without it |
| --- | --- |
| `pg_read_all_stats` | `pg_stat_statements` shows only this role's own statements. The collection still succeeds, with no warning, but the workload profile is nearly empty. |
| `SELECT` on the tables | `pg_dump --schema-only` fails: it takes an `ACCESS SHARE` lock on each table, which needs `SELECT`. PostgreSQL also hides a table's `pg_stats` rows from a role that cannot select from it. |

The `SELECT` grant is what PostgreSQL requires to see the statistics, not something
the tool uses to read rows; `--check-safety` shows that no statement it can issue
selects from a user table. This set of grants was tested against PostgreSQL 16 to
produce the same bundle as a superuser.

## 2. Download and verify

```bash
curl -LO https://github.com/cockroachlabs/dbprofiler/releases/latest/download/dbprofiler-collect.py
curl -LO https://github.com/cockroachlabs/dbprofiler/releases/latest/download/dbprofiler-collect.py.sha256
sha256sum -c dbprofiler-collect.py.sha256        # macOS: shasum -a 256 -c ...
```

To confirm the file was built by this repository's release workflow, not just that
it arrived intact:

```bash
gh attestation verify dbprofiler-collect.py --repo cockroachlabs/dbprofiler
```

It is one file with no dependencies, so you can read all of it before running it.
It is generated from `dbprofiler.py` by removing lines, never by adding any, and the
release refuses to publish a collector that does not match. To check that yourself
against the same release:

```bash
curl -LO https://github.com/cockroachlabs/dbprofiler/releases/latest/download/dbprofiler.py
python3 dbprofiler.py --build-collector rebuilt.py && cmp rebuilt.py dbprofiler-collect.py
```

## 3. Run it

```bash
python3 dbprofiler-collect.py --check-safety     # must print OK

export DBPROFILER_POSTGRES_URL='postgres://dbprofiler_collector@db-host:5432/your_database?sslmode=require'
export PGPASSWORD='...'                          # or use ~/.pgpass
python3 dbprofiler-collect.py postgres --output source-profile.zip
```

- Pass the connection string through `DBPROFILER_POSTGRES_URL` rather than `--url`:
  a command-line argument is visible to other users in the process list. The tool
  never puts credentials on a child process's command line, in its output, or in
  the bundle.
- Limit the scope with `--schema-include NAME` or `--schema-exclude NAME`, both
  repeatable.
- Progress goes to stderr; stdout is the bundle path and nothing else.
- **When to run it.** `pg_stat_statements` accumulates from its last reset, so run
  the collection at the end of a period that represents normal traffic, and do not
  reset it beforehand. The bundle records when the statistics were last reset.
- If a migration changes the schema while it runs, it stops and writes nothing;
  run it again when no DDL is in flight. Ctrl-C also leaves no partial file.

## 4. Review the bundle before sending it

```bash
unzip -l source-profile.zip
unzip -p source-profile.zip manifest.json                       # "warnings" should be empty
unzip -p source-profile.zip observations/pg_stats.csv | less    # most-common values, histograms
unzip -p source-profile.zip observations/pg_stat_statements.csv | less
```

If a column's most-common values are something you would not send in a data
sample, exclude that schema and collect again, or raise it with the team you are
sending the bundle to before you send it.

## 5. Send it, then clean up

Send `source-profile.zip` through the channel you have agreed for data samples. Do
not commit it to a repository.

```sql
DROP ROLE dbprofiler_collector;
```

## Troubleshooting

| Message | Cause |
| --- | --- |
| `permission denied for table ...` from `pg_dump` | The role lacks `SELECT` on that table; see step 1. |
| `pg_dump ... version` mismatch | Put PostgreSQL 16 client tools first on `PATH`. |
| a refusal naming the server version | The server is not PostgreSQL 16; other versions are not supported yet. |
| `the source schema changed during collection` | DDL ran during the collection; run it again. |
| a `pg_stat_statements` warning in the manifest | The extension is not installed in that database; the rest of the bundle is complete. |

## What happens next

The team you send it to derives a reproduction from the bundle without connecting
to your database again:

```bash
python3 dbprofiler.py reproduce --bundle source-profile.zip --scale 100 --run
```
