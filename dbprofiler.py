#!/usr/bin/env python3
# Copyright (c) 2026 Cockroach Labs, Inc.
# SPDX-License-Identifier: MIT
"""dbprofiler — source-profile collection for CockroachDB migration planning.

Connects to a source database, collects a schema and a catalog-derived data-shape
profile, and publishes a checksummed ZIP bundle suitable for sharing with a
migration team.

SAFETY BOUNDARY
===============

This tool does not read your data. Concretely, and enforced mechanically by
``python3 dbprofiler.py --check-safety``:

  * No ``COUNT(*)`` and no scans over user tables. Row counts come from the
    planner's own estimates (``pg_class.reltuples``).
  * No ``ANALYZE`` against customer data. Statistics are read as PostgreSQL
    already computed them.
  * No ``CREATE STATISTICS``. Extended statistics are read only if they already
    exist.
  * Queries touch only catalog and statistics views (``pg_catalog.*``,
    ``pg_stat_*``, ``pg_stats``, ``pg_stats_ext``, ``pg_stat_statements``).
  * Credentials are never placed on a child process command line and never
    appear in logs, errors, or the published bundle.

What the boundary does *not* do is obscure the statistics themselves. ``pg_stats``
most-common values and histogram bounds are literal user values, and they are
published as PostgreSQL computed them. That is deliberate: their order, their
spacing and their skew are the whole signal. A value-preserving transform that
destroyed ordering would leave a bundle that cannot reproduce a range scan, an
index's physical clustering, or a write hotspot -- the findings a migration plan
is being built to surface. Treat a bundle as carrying a sample of the source data
and share it accordingly.

Everything the tool does lives in this one file, so that a reviewer can read it
end to end before running it against a production database.

USAGE
=====

    export DBPROFILER_POSTGRES_URL='postgres://...'

    python3 dbprofiler.py postgres --output source-profile.zip
    python3 dbprofiler.py --check-safety
    python3 dbprofiler.py --version
"""

from __future__ import annotations

import argparse
import ast
import collections
import contextlib
import csv
import dataclasses
import datetime
import hashlib
import io
import json
import math
import os
import re
import shutil
import subprocess
import sys
import tempfile
import textwrap
import urllib.parse
import zipfile
from dataclasses import dataclass, fields
from pathlib import Path

# A single CSV field is capped at 128 KiB by default, and one statistics array
# goes past that: ANALYZE caps an individual value at about 1 KiB but collects
# statistics_target of them, and that target can be raised to 10000. 2**31-1
# rather than the usual sys.maxsize, which overflows the C long behind this
# limit on 64-bit Windows.
csv.field_size_limit(2**31 - 1)

VERSION = "0.3.0"

# Version of the normalized profile contract written to profile.json. Any change
# to field names or semantics in the contract dataclasses must bump this.
CONTRACT_VERSION = "2.0"

PROG = "dbprofiler"

URL_ENV_VAR = "DBPROFILER_POSTGRES_URL"

# The reproduction target. Only ever used to record a default in a generated
# kit -- nothing in this tool connects to it -- and recorded without its
# userinfo, because a kit is a directory of files that gets copied around.
TARGET_URL_ENV_VAR = "DBPROFILER_TARGET_URL"

DEFAULT_TIMEOUT_SECONDS = 300

# MVP supports PostgreSQL 16 only. The catalog and statistics views this tool
# reads change shape between majors, so a wrong guess yields confidently wrong
# numbers -- worse than refusing to run.
SUPPORTED_MAJOR = 16
MIN_SERVER_VERSION_NUM = 160000
MAX_SERVER_VERSION_NUM = 170000

REDACTED = "***"


# ---------------------------------------------------------------------------
# Errors
# ---------------------------------------------------------------------------


class DbprofilerError(Exception):
    """Base for errors reported to the user without a traceback.

    Messages must never contain a connection string, a credential, or any part
    of one. Assume every message is printed and pasted into a support ticket.
    """


class ConfigError(DbprofilerError):
    """Invalid or missing configuration."""


class UnsupportedServerVersion(DbprofilerError):
    """The source server is not a PostgreSQL major this release supports."""


class UnsupportedClientVersion(DbprofilerError):
    """The local psql or pg_dump is too old for the source server."""


class UnsupportedObject(DbprofilerError):
    """The source contains an object shape this release does not model."""


class CommandError(DbprofilerError):
    """A psql or pg_dump invocation failed. Any stderr here is already redacted."""


class SchemaDrift(DbprofilerError):
    """The source schema changed while it was being collected."""


class BundleError(DbprofilerError):
    """The bundle about to be written violates its own rules.

    Raised for entry paths a ZIP extractor could resolve outside its target,
    for values whose type is not part of the serialized contract, and for a
    manifest that does not describe exactly the payloads beside it. Every one
    of these is an internal invariant: if a user can trigger it, that is a bug.
    """


# ---------------------------------------------------------------------------
# Safety boundary
# ---------------------------------------------------------------------------

# Tokens that must never appear in any SQL_* constant. Matched case-insensitively
# against whitespace-normalized SQL by check_safety().
SAFETY_FORBIDDEN = (
    "COUNT(",
    "ANALYZE",
    "CREATE STATISTICS",
)


def _forbidden_pattern(token: str) -> re.Pattern[str]:
    """Compile one forbidden token, anchored at word boundaries where they apply.

    A plain substring match would reject `pg_stat_user_tables.last_analyze`,
    `analyze_count`, `autoanalyze_count` and `n_mod_since_analyze` -- exactly the
    columns that say whether the source statistics are stale enough to make the
    rest of this profile untrustworthy. Dropping them to satisfy the check would
    trade real signal for a false sense of rigour. A word boundary keeps
    `ANALYZE` as a statement forbidden while letting the column names through;
    `COUNT(` still matches `pg_catalog.count(*)`, because `.` is not a word
    character, and no longer matches the tail of `autovacuum_count`.
    """
    prefix = r"\b" if token[:1].isalnum() or token[:1] == "_" else ""
    suffix = r"\b" if token[-1:].isalnum() or token[-1:] == "_" else ""
    return re.compile(prefix + re.escape(token) + suffix)


SAFETY_FORBIDDEN_PATTERNS = tuple((token, _forbidden_pattern(token)) for token in SAFETY_FORBIDDEN)

# Every relation this tool is permitted to read, enumerated one by one. There is
# deliberately no "pg_catalog.*" wildcard: pg_catalog holds role password hashes
# (pg_authid, pg_shadow), actual user data (pg_largeobject), and raw statistic
# values that the pg_stats view would otherwise filter by permission
# (pg_statistic). A relation earns its place here in the same change as the
# collector that reads it, together with a test.
ALLOWED_RELATIONS = frozenset(
    {
        "pg_attrdef",
        "pg_attribute",
        "pg_class",
        "pg_collation",
        "pg_constraint",
        "pg_database",
        "pg_description",
        "pg_extension",
        "pg_index",
        "pg_inherits",
        "pg_namespace",
        "pg_opclass",
        "pg_sequence",
        "pg_stat_statements",
        "pg_stat_statements_info",
        "pg_stat_user_indexes",
        "pg_stat_user_tables",
        "pg_statio_user_indexes",
        "pg_stats",
        "pg_stats_ext",
        "pg_type",
    }
)

# Catalog relations that look plausible but must never be read, each with the
# reason it is out of bounds. Reported by name so a reviewer sees the "why".
DENIED_RELATIONS = {
    "pg_authid": "contains role password hashes",
    "pg_shadow": "contains role password hashes",
    "pg_largeobject": "contains user data",
    "pg_largeobject_metadata": "enumerates user large objects",
    "pg_statistic": "exposes raw statistic values without the pg_stats permission filter",
    "pg_subscription": "subconninfo contains a connection password",
    "pg_user_mapping": "umoptions can contain a password",
}

# Set-returning functions permitted in a FROM clause. These read their arguments,
# not the database.
ALLOWED_FUNCTIONS = frozenset({"unnest", "generate_series", "generate_subscripts"})

# The only schema a relation may be qualified with.
ALLOWED_SCHEMA = "pg_catalog"

# Matches the relation or set-returning function named by a FROM or JOIN clause.
# A trailing "(" distinguishes a function call from a relation reference.
RELATION_REFERENCE = re.compile(
    r"\b(?:FROM|JOIN)\s+(?:LATERAL\s+|ONLY\s+)*"
    r"([A-Za-z_][A-Za-z0-9_$]*(?:\.[A-Za-z_][A-Za-z0-9_$]*)*)"
    r"\s*(\()?",
    re.IGNORECASE,
)

# A connection URL carrying userinfo, i.e. one with an "@" before the host. A
# bare "postgres://..." placeholder in a docstring is fine; a credentialed one
# checked into the source is not.
CREDENTIALED_URL = re.compile(r"postgres(?:ql)?://[^\s'\"]*@", re.IGNORECASE)


def iter_sql_constants():
    """Yield (name, sql) for every module-level SQL_* constant.

    Every query this tool issues is declared as a module-level constant named
    SQL_* precisely so that check_safety() can enumerate them without executing
    anything.
    """
    for name, value in sorted(globals().items()):
        if name.startswith("SQL_") and isinstance(value, str):
            yield name, value


def iter_emit_constants():
    """Yield (name, text) for every module-level EMIT_* constant.

    These are the files `generate` writes, not statements this tool issues. They
    are audited on a different rule from SQL_*: a generated script legitimately
    addresses the reproduction database an operator built, but no template may
    ever carry a credential.
    """
    for name, value in sorted(globals().items()):
        if name.startswith("EMIT_") and isinstance(value, str):
            yield name, value


# COUNT as a function call, as a whole word: `count(*)` and `pg_catalog.count(`
# match; `account (` and `discount(` do not.
COUNT_CALL = re.compile(r"\bCOUNT\s*\(", re.IGNORECASE)


def audit_emitted(text: str) -> list[str]:
    """Return every safety violation in one emitted-file template."""
    violations = []
    if CREDENTIALED_URL.search(text):
        violations.append("contains a credentialed connection URL")
    # A generated script must not teach a scan over a table it just loaded.
    if COUNT_CALL.search(text):
        violations.append("contains forbidden token 'COUNT('")
    return violations


def iter_target_sql_constants():
    """Yield (name, sql) for every module-level TARGET_SQL_* constant."""
    for name, value in sorted(globals().items()):
        if name.startswith("TARGET_SQL_") and isinstance(value, str):
            yield name, value


def audit_target_sql(sql: str) -> list:
    """Return every safety violation in one target-side statement.

    A different rule from audit_sql(), because these address a reproduction the
    operator built rather than a source this tool was pointed at. Refreshing
    that target's planner statistics is the right thing to do and is allowed.
    Scanning a table still is not -- a loaded reproduction can be very large,
    and nothing here needs a row count -- and neither is computing statistics
    that the source did not have.
    """
    violations = []
    normalized = " ".join(sql.split()).upper()
    if COUNT_CALL.search(sql):
        violations.append("contains forbidden token 'COUNT('")
    if "CREATE STATISTICS" in normalized:
        violations.append("contains forbidden token 'CREATE STATISTICS'")
    if CREDENTIALED_URL.search(sql):
        violations.append("contains a credentialed connection URL")
    return violations


# collector: exclude-begin
def audit_kit_file(name: str, text: str) -> list[str]:
    """Return every safety violation in one file a generated kit contains.

    The same rules as audit_emitted, with one exception: workload.py's SHAPES
    are the source application's own statements, transcribed verbatim, and an
    aggregate among them reproduces what the source ran rather than teaching a
    scan the kit invented. So in workload.py, and only inside the SHAPES
    literal, a COUNT is allowed; anywhere else in that file it is not.
    """
    if name != "workload.py":
        return audit_emitted(text)
    try:
        tree = ast.parse(text)
    except SyntaxError as error:
        return [f"does not parse: {error.msg}"]
    lines = text.splitlines(keepends=True)
    for node in tree.body:
        target = getattr(node, "target", None) or (getattr(node, "targets", None) or [None])[0]
        if getattr(target, "id", None) == "SHAPES":
            start, end = node.lineno - 1, node.end_lineno
            lines[start:end] = ["SHAPES = ()\n"]
            break
    return audit_emitted("".join(lines))


# collector: exclude-end


def own_source() -> str:
    """Return this script's own source text, for the static audit below."""
    return Path(__file__).read_text(encoding="utf-8")


def audit_relation_reference(name: str, is_function: bool) -> str:
    """Return a violation message for one FROM/JOIN target, or "" if allowed."""
    parts = name.lower().split(".")
    schema = parts[0] if len(parts) > 1 else ""
    base = parts[-1]

    if is_function:
        if schema and schema != ALLOWED_SCHEMA:
            return f"calls set-returning function {name} outside {ALLOWED_SCHEMA}"
        if base not in ALLOWED_FUNCTIONS:
            return f"calls set-returning function {name}, which is not on the allowlist"
        return ""

    if base in DENIED_RELATIONS:
        return f"reads {base}, which is explicitly denied: {DENIED_RELATIONS[base]}"
    if schema and schema != ALLOWED_SCHEMA:
        return f"reads {name}, which is outside {ALLOWED_SCHEMA}"
    if base not in ALLOWED_RELATIONS:
        return f"reads {name}, which is not on the relation allowlist"
    return ""


def audit_sql(sql: str) -> list[str]:
    """Return every safety violation in one SQL statement."""
    violations = []

    # Collapse whitespace and close the "COUNT (*)" gap so the token match
    # cannot be evaded by formatting.
    normalized = " ".join(sql.split()).upper().replace(" (", "(")
    for token, pattern in SAFETY_FORBIDDEN_PATTERNS:
        if pattern.search(normalized):
            violations.append(f"contains forbidden token {token!r}")

    for match in RELATION_REFERENCE.finditer(sql):
        problem = audit_relation_reference(match.group(1), bool(match.group(2)))
        if problem:
            violations.append(problem)

    return violations


def audit_subprocess_usage(source: str) -> list[str]:
    """Statically audit source text for unsafe child-process usage.

    Parses rather than greps, so a violation cannot hide behind formatting. The
    rules: exactly one subprocess call site in the whole file, every call passes
    an explicit env=, none passes shell=, and no string literal anywhere carries
    a credentialed connection URL.
    """
    try:
        tree = ast.parse(source)
    except SyntaxError as error:
        return [f"source does not parse: {error.msg}"]

    violations = []
    call_sites = 0

    for node in ast.walk(tree):
        if isinstance(node, ast.Constant) and isinstance(node.value, str):
            if CREDENTIALED_URL.search(node.value):
                violations.append("a string literal contains a credentialed connection URL")
            continue

        if not isinstance(node, ast.Call):
            continue
        func = node.func
        if not (isinstance(func, ast.Attribute) and _is_name(func.value, "subprocess")):
            continue

        call_sites += 1
        keywords = {keyword.arg for keyword in node.keywords}
        if "shell" in keywords:
            violations.append(f"subprocess.{func.attr} on line {node.lineno} passes shell=")
        if "env" not in keywords:
            violations.append(f"subprocess.{func.attr} on line {node.lineno} has no env= argument")

    if call_sites > 1:
        violations.append(
            f"{call_sites} subprocess call sites; exactly one call site keeps "
            "credential handling auditable"
        )

    return violations


def _is_name(node, name: str) -> bool:
    return isinstance(node, ast.Name) and node.id == name


def check_safety() -> int:
    """Audit this file's own SQL and child-process usage against the safety boundary.

    Returns a process exit status: 0 when clean, 1 when any violation is found.
    Run in CI against every commit.
    """
    violations = []

    for name, sql in iter_sql_constants():
        violations.extend(f"{name}: {problem}" for problem in audit_sql(sql))

    for name, sql in iter_target_sql_constants():
        violations.extend(f"{name}: {problem}" for problem in audit_target_sql(sql))

    for name, text in iter_emit_constants():
        violations.extend(f"{name}: {problem}" for problem in audit_emitted(text))

    violations.extend(f"source: {problem}" for problem in audit_subprocess_usage(own_source()))

    checked = sum(1 for _ in iter_sql_constants())
    emitted = sum(1 for _ in iter_emit_constants())
    targeted = sum(1 for _ in iter_target_sql_constants())
    if violations:
        print(f"{PROG} --check-safety: FAIL ({len(violations)} violation(s))", file=sys.stderr)
        for violation in violations:
            print(f"  {violation}", file=sys.stderr)
        return 1

    print(
        f"{PROG} --check-safety: OK ({checked} source SQL constant(s), "
        f"{targeted} target SQL constant(s) and {emitted} emitted template(s) checked)"
    )
    return 0


# ---------------------------------------------------------------------------
# SQL constants
# ---------------------------------------------------------------------------
# Every query lives here, named SQL_*, so --check-safety can find it by reflection.
# A query built inline is a query the audit cannot see.

SQL_SERVER_VERSION = "SELECT current_setting('server_version_num')::int"

# The database's default collation and character classification. Text ordering is
# collation-dependent -- 'C' sorts by byte, 'en_US.UTF-8' does not -- so the
# histogram bounds below are only in sorted order with respect to this. A consumer
# rebuilding an index or a range partition on the target has to know which.
SQL_DATABASE_COLLATION = """
SELECT d.datcollate, d.datctype
FROM pg_catalog.pg_database d
WHERE d.datname = pg_catalog.current_database()
"""

# One row per user relation, for the catalog fingerprint. Reads names and kinds
# only -- no column contents, no statistics, nothing from inside a table. The
# left() test excludes pg_catalog, pg_toast, pg_temp_N and pg_toast_temp_N in one
# comparison, and avoids the backslash escaping a LIKE pattern would need.
SQL_SCHEMA_FINGERPRINT = """
SELECT n.nspname, c.relname, c.relkind
FROM pg_catalog.pg_class c
JOIN pg_catalog.pg_namespace n ON n.oid = c.relnamespace
WHERE left(n.nspname, 3) <> 'pg_' AND n.nspname <> 'information_schema'
"""

# Row-count and size estimates. reltuples is the planner's estimate, maintained
# by autovacuum -- reading it is what makes profiling a large table free. The
# relkind filter includes 'p' and 'I' deliberately: the layout check below has
# to see a partitioned object in order to reject it.
#
# relpages is the main fork in 8 KiB pages, so relpages against reltuples gives
# bytes per row as stored rather than as declared -- the number that says whether
# a synthetic table will occupy the same space. reltoastrelid is reduced to a
# boolean: the OID means nothing off the source server, but "some rows in this
# table were moved out of line" changes the storage arithmetic.
SQL_TABLES = """
SELECT n.nspname, c.relname, c.relkind, c.reltuples,
       pg_catalog.pg_total_relation_size(c.oid),
       c.relpages, (c.reltoastrelid <> 0)
FROM pg_catalog.pg_class c
JOIN pg_catalog.pg_namespace n ON n.oid = c.relnamespace
WHERE c.relkind IN ('r', 'm', 'p', 'I')
  AND left(n.nspname, 3) <> 'pg_' AND n.nspname <> 'information_schema'
"""

# Inheritance children, for the same layout check.
SQL_INHERITED = """
SELECT n.nspname, c.relname
FROM pg_catalog.pg_inherits inh
JOIN pg_catalog.pg_class c ON c.oid = inh.inhrelid
JOIN pg_catalog.pg_namespace n ON n.oid = c.relnamespace
WHERE left(n.nspname, 3) <> 'pg_' AND n.nspname <> 'information_schema'
"""

# Column shape. format_type gives the declared type as an operator would write
# it; typname, typtype and typcategory give the classifier something stable to
# match on, since "character varying(50)" and "varchar" are the same type.
#
# Four things past the declared type, each about how the column's values are
# ordered or produced:
#
#   collname is the column's collation. Two text columns with identical
#   histogram bounds sort differently under 'C' and under 'en_US.UTF-8', so the
#   bounds are not interpretable without it.
#   pg_get_expr(ad.adbin) is the DEFAULT expression, and attidentity carries the
#   GENERATED ... AS IDENTITY case, which does not appear in pg_attrdef at all.
#   Read together they say whether a column's values are sequential -- the shape
#   that produces a write hotspot on the target.
#   attstattarget is how many histogram buckets the operator asked for, -1 for
#   the default. A column whose target was lowered has a coarser histogram than
#   the rest of the profile, and the difference is not otherwise visible.
SQL_COLUMNS = """
SELECT n.nspname, c.relname, a.attname, a.attnum,
       pg_catalog.format_type(a.atttypid, a.atttypmod),
       t.typname, t.typtype, t.typcategory, a.attnotnull,
       col.collname, pg_catalog.pg_get_expr(ad.adbin, ad.adrelid),
       a.attidentity, a.attstattarget
FROM pg_catalog.pg_attribute a
JOIN pg_catalog.pg_class c ON c.oid = a.attrelid
JOIN pg_catalog.pg_namespace n ON n.oid = c.relnamespace
JOIN pg_catalog.pg_type t ON t.oid = a.atttypid
LEFT JOIN pg_catalog.pg_collation col ON col.oid = a.attcollation
LEFT JOIN pg_catalog.pg_attrdef ad
  ON ad.adrelid = a.attrelid AND ad.adnum = a.attnum AND a.atthasdef
WHERE a.attnum > 0 AND NOT a.attisdropped
  AND c.relkind IN ('r', 'm')
  AND left(n.nspname, 3) <> 'pg_' AND n.nspname <> 'information_schema'
"""

# Per-column statistics as PostgreSQL already computed them. pg_stats is a view
# over pg_statistic that shows a row only where the caller could read the table
# itself, which is why this reads the view and never the underlying catalog.
#
# most_common_vals and histogram_bounds are literal customer values, published as
# they are found. histogram_bounds is equi-depth and sorted ascending by
# construction, so the gaps between adjacent bounds are the column's distribution
# shape; most_common_vals is ordered by frequency and pairs positionally with
# most_common_freqs.
#
# correlation is the statistical correlation between physical row order and
# logical value order, from -1 to 1. It is what says whether an index scan over
# this column reads sequentially or jumps, and it is computed over the non-null
# values only -- null clustering does not appear in it.
SQL_COLUMN_STATS = """
SELECT s.schemaname, s.tablename, s.attname, s.null_frac, s.avg_width, s.n_distinct,
       s.most_common_vals::text, s.most_common_freqs::text, s.histogram_bounds::text,
       s.correlation
FROM pg_catalog.pg_stats s
WHERE left(s.schemaname, 3) <> 'pg_' AND s.schemaname <> 'information_schema'
"""

# Multicolumn statistics, where the operator has already created them. The
# n-distinct estimate says how far the columns are from independent; the MCV list
# says which combinations are hot, which single-column statistics cannot express
# -- (state='CA', city='Fresno') is common and (state='NY', city='Fresno') is not,
# and neither column alone shows that.
#
# most_common_base_freqs is the frequency the planner would have assumed under
# independence. Published beside the real one because the ratio between them is
# the correlation the extended statistics object exists to record.
SQL_EXTENDED_STATS = """
SELECT e.schemaname, e.tablename, e.statistics_name, e.attnames::text,
       e.n_distinct::text, e.most_common_vals::text, e.most_common_freqs::text,
       e.most_common_base_freqs::text
FROM pg_catalog.pg_stats_ext e
WHERE left(e.schemaname, 3) <> 'pg_' AND e.schemaname <> 'information_schema'
"""

# One row per foreign-key column, ordered by position within the key. unnest
# pairs each child attnum with its parent attnum so composite keys keep their
# declared order; Python reassembles the rows into one record per constraint.
SQL_FOREIGN_KEYS = """
SELECT con.conname, cn.nspname, cc.relname, pn.nspname, pc.relname,
       ca.attname, pa.attname, k.ord, con.confupdtype, con.confdeltype
FROM pg_catalog.pg_constraint con
JOIN pg_catalog.pg_class cc ON cc.oid = con.conrelid
JOIN pg_catalog.pg_namespace cn ON cn.oid = cc.relnamespace
JOIN pg_catalog.pg_class pc ON pc.oid = con.confrelid
JOIN pg_catalog.pg_namespace pn ON pn.oid = pc.relnamespace
JOIN LATERAL unnest(con.conkey, con.confkey) WITH ORDINALITY AS k(child, parent, ord)
  ON true
JOIN pg_catalog.pg_attribute ca ON ca.attrelid = con.conrelid AND ca.attnum = k.child
JOIN pg_catalog.pg_attribute pa ON pa.attrelid = con.confrelid AND pa.attnum = k.parent
WHERE con.contype = 'f'
  AND left(cn.nspname, 3) <> 'pg_' AND cn.nspname <> 'information_schema'
ORDER BY con.conname, k.ord
"""

# Per-table activity counters: what the source actually does to each table, as
# opposed to what it holds.
SQL_TABLE_ACTIVITY = """
SELECT s.schemaname, s.relname, s.seq_scan, s.seq_tup_read, s.idx_scan,
       s.idx_tup_fetch, s.n_tup_ins, s.n_tup_upd, s.n_tup_del, s.n_tup_hot_upd,
       s.n_live_tup, s.n_dead_tup, s.n_mod_since_analyze,
       s.last_vacuum::text, s.last_autovacuum::text,
       s.last_analyze::text, s.last_autoanalyze::text,
       s.vacuum_count, s.autovacuum_count, s.analyze_count, s.autoanalyze_count
FROM pg_catalog.pg_stat_user_tables s
"""

SQL_INDEX_ACTIVITY = """
SELECT s.schemaname, s.relname, s.indexrelname, s.idx_scan, s.idx_tup_read,
       s.idx_tup_fetch, pg_catalog.pg_relation_size(s.indexrelid)
FROM pg_catalog.pg_stat_user_indexes s
"""

SQL_STATEMENTS_INSTALLED = """
SELECT e.extversion
FROM pg_catalog.pg_extension e
WHERE e.extname = 'pg_stat_statements'
"""

# pg_stat_statements and pg_stat_statements_info live in whatever schema the
# extension was installed into, so they are referenced unqualified and resolved
# through search_path. That is the one place this tool relies on search_path;
# if resolution fails the collector degrades to a warning rather than failing.
SQL_STATEMENTS_RESET = """
SELECT i.stats_reset::text
FROM pg_stat_statements_info i
"""

# Ranked in SQL, not fetched and sorted here: the view is backed by a
# shared-memory hash that can hold tens of thousands of entries, and pulling all
# of them across the wire to keep 400 would be the largest transfer this tool
# performs. Two rankings, because the slowest statements and the most frequent
# ones are different questions and a migration plan needs both.
SQL_STATEMENTS = """
SELECT t.queryid::text, t.query, t.calls, t.total_exec_time, t.mean_exec_time,
       t.stddev_exec_time, t.rows, t.shared_blks_hit, t.shared_blks_read,
       t.shared_blks_dirtied, t.shared_blks_written, t.temp_blks_read,
       t.temp_blks_written
FROM (
    SELECT s.*,
           row_number() OVER (ORDER BY s.total_exec_time DESC NULLS LAST) AS by_time,
           row_number() OVER (ORDER BY s.calls DESC NULLS LAST) AS by_calls
    FROM pg_stat_statements s
    WHERE s.dbid = (
        SELECT d.oid FROM pg_catalog.pg_database d
        WHERE d.datname = pg_catalog.current_database()
    )
) t
WHERE t.by_time <= 200 OR t.by_calls <= 200
ORDER BY t.by_time
"""

# Index inventory. The DDL is in schema.sql already; this is the machine-readable
# form, and it carries the facts a consumer would otherwise have to recover by
# parsing DDL: whether the index is partial, whether it is over an expression
# rather than plain columns, whether it is still being built, and whether the
# heap was ever clustered on it.
SQL_INDEXES = """
SELECT n.nspname, c.relname, ic.relname, i.indisunique, i.indisprimary,
       i.indisvalid, i.indisclustered, (i.indpred IS NOT NULL),
       (i.indexprs IS NOT NULL), i.indnkeyatts, i.indnatts
FROM pg_catalog.pg_index i
JOIN pg_catalog.pg_class c ON c.oid = i.indrelid
JOIN pg_catalog.pg_class ic ON ic.oid = i.indexrelid
JOIN pg_catalog.pg_namespace n ON n.oid = c.relnamespace
WHERE left(n.nspname, 3) <> 'pg_' AND n.nspname <> 'information_schema'
"""

# One row per index key position, in declared order. This is the ordering
# metadata: which columns form the key, in what sequence, ascending or
# descending, nulls first or last, under which operator class and collation.
# A composite index on (tenant_id, created_at DESC) clusters rows very
# differently from one on (created_at, tenant_id), and nothing in the counters
# distinguishes them.
#
# indkey holds indnatts entries while indoption, indclass and indcollation hold
# only indnkeyatts, so the subscripts go out of range on an INCLUDE column and
# PostgreSQL yields NULL -- which is the right answer: a payload column has no
# sort direction. The subscripts are 0-based, hence ord - 1. attnum is 0 for an
# expression key, which matches no pg_attribute row, so the join is LEFT and the
# position still appears with no name.
SQL_INDEX_COLUMNS = """
SELECT n.nspname, c.relname, ic.relname, k.ord, a.attname,
       i.indoption[k.ord - 1], oc.opcname, col.collname,
       (k.ord <= i.indnkeyatts)
FROM pg_catalog.pg_index i
JOIN pg_catalog.pg_class c ON c.oid = i.indrelid
JOIN pg_catalog.pg_class ic ON ic.oid = i.indexrelid
JOIN pg_catalog.pg_namespace n ON n.oid = c.relnamespace
JOIN LATERAL unnest(i.indkey) WITH ORDINALITY AS k(attnum, ord) ON true
LEFT JOIN pg_catalog.pg_attribute a
  ON a.attrelid = i.indrelid AND a.attnum = k.attnum AND NOT a.attisdropped
LEFT JOIN pg_catalog.pg_opclass oc ON oc.oid = i.indclass[k.ord - 1]
LEFT JOIN pg_catalog.pg_collation col ON col.oid = i.indcollation[k.ord - 1]
WHERE left(n.nspname, 3) <> 'pg_' AND n.nspname <> 'information_schema'
ORDER BY n.nspname, c.relname, ic.relname, k.ord
"""

# Sequence parameters. A sequence-backed key is the classic monotonically
# increasing index key, and start, increment and bounds are what let a consumer
# reproduce the same key stream -- and the same tail-of-the-index write pattern
# -- rather than a random one. The current value is deliberately not read: it
# lives in the sequence relation itself, not in the catalog, and reading it would
# put this tool outside the catalog boundary.
SQL_SEQUENCES = """
SELECT n.nspname, c.relname, s.seqstart, s.seqincrement, s.seqmin, s.seqmax,
       s.seqcache, s.seqcycle
FROM pg_catalog.pg_sequence s
JOIN pg_catalog.pg_class c ON c.oid = s.seqrelid
JOIN pg_catalog.pg_namespace n ON n.oid = c.relnamespace
WHERE left(n.nspname, 3) <> 'pg_' AND n.nspname <> 'information_schema'
"""


# ---------------------------------------------------------------------------
# Contract types
# ---------------------------------------------------------------------------
# The shape of profile.json and manifest.json. Frozen so a collector cannot
# mutate a record after another has read it, and tuple-valued so "frozen" means
# what it says. No dict or Any: an untyped mapping here is a hole in the
# contract, and contract drift is exactly what code review is meant to catch.


@dataclass(frozen=True)
class ProfileWarning:
    """A degradation that did not stop collection.

    Named ProfileWarning rather than Warning: the plan says Warning, but that
    shadows the builtin exception class, so an `except Warning:` anywhere in
    this file would silently become a TypeError.
    """

    code: str  # machine-readable, e.g. "pg_stat_statements_missing"
    message: str  # human-readable; never contains a credential
    relation: str = ""  # the object it concerns, when applicable


@dataclass(frozen=True)
class Source:
    """Identity of the profiled server."""

    kind: str  # "postgres"
    server_version_num: int  # e.g. 160002
    server_version: str  # e.g. "16.2"
    database: str
    collected_schemas: tuple[str, ...] = ()
    # The database default collation and ctype. Text ordering is meaningless
    # without them: histogram bounds are sorted under this collation and no other.
    collate: str = ""
    ctype: str = ""


@dataclass(frozen=True)
class Column:
    schema: str
    table: str
    name: str
    ordinal: int
    data_type: str  # PostgreSQL type name, as declared
    is_nullable: bool
    is_supported: bool  # type has a CockroachDB equivalent
    null_fraction: float | None = None
    avg_width_bytes: int | None = None
    # Absolute distinct-value estimate. PostgreSQL stores a negative n_distinct
    # to mean "fraction of rows"; normalization resolves that to a count here so
    # consumers never have to know the encoding.
    distinct_estimate: float | None = None
    # Literal source values. Ordered by descending frequency and positionally
    # paired with most_common_freqs.
    most_common_values: tuple[str, ...] = ()
    most_common_freqs: tuple[float, ...] = ()
    # Literal equi-depth bucket boundaries, ascending under `collation`. Adjacent
    # bounds delimit buckets holding roughly equal numbers of rows, so the
    # spacing between them is the distribution and not an artifact.
    histogram_bounds: tuple[str, ...] = ()
    # Physical-to-logical order correlation, -1 to 1, over non-null values only.
    correlation: float | None = None
    collation: str | None = None  # absent for a type that is not collatable
    default_expression: str | None = None
    identity: str | None = None  # "always" | "by default" -- GENERATED AS IDENTITY
    statistics_target: int | None = None  # None when the column uses the default
    provenance: str = ""  # PostgreSQL-native semantics behind the normalized values


@dataclass(frozen=True)
class IndexColumn:
    """One key position of an index, in declared order."""

    position: int  # 1-based
    name: str | None  # absent for an expression key; the expression is in schema.sql
    is_key: bool  # False for an INCLUDE payload column
    descending: bool = False
    nulls_first: bool = False
    operator_class: str | None = None
    collation: str | None = None


@dataclass(frozen=True)
class Index:
    schema: str
    table: str
    name: str
    is_unique: bool
    is_primary: bool
    is_valid: bool = True
    is_clustered: bool = False  # the heap was last CLUSTERed on this index
    is_partial: bool = False  # has a WHERE predicate; the predicate is in schema.sql
    has_expressions: bool = False  # at least one key is an expression
    columns: tuple[IndexColumn, ...] = ()
    provenance: str = ""


@dataclass(frozen=True)
class Sequence:
    schema: str
    name: str
    start: int
    increment: int
    minimum: int
    maximum: int
    cache: int
    cycles: bool


@dataclass(frozen=True)
class Table:
    schema: str
    name: str
    row_count_estimate: float  # pg_class.reltuples -- an estimate, never a COUNT(*)
    size_bytes: int
    page_count: int = 0  # pg_class.relpages -- main fork only, in 8 KiB pages
    has_toast: bool = False
    columns: tuple[Column, ...] = ()
    provenance: str = ""


@dataclass(frozen=True)
class FanOut:
    """Estimated children per parent across a foreign key."""

    status: str  # "estimated" | "insufficient_statistics"
    basis: str  # "single_column" | "extended_statistics" | "composite"
    mean: float | None = None
    p99: float | None = None
    # Referencing child rows over every parent row, childless parents included.
    # It needs no distinct count, so it is the floor under `mean`: n_distinct is
    # sampled and undercounts a skewed key, which pushes `mean` high.
    parent_mean: float | None = None


@dataclass(frozen=True)
class Relationship:
    constraint_name: str
    child_schema: str
    child_table: str
    child_columns: tuple[str, ...]  # ordered as declared
    parent_schema: str
    parent_table: str
    parent_columns: tuple[str, ...]
    on_update: str = ""
    on_delete: str = ""
    fan_out: FanOut | None = None


@dataclass(frozen=True)
class Observation:
    """One payload file in the bundle, with the hash recorded in the manifest."""

    path: str  # e.g. "observations/pg_class.csv"
    sha256: str  # over uncompressed payload bytes
    row_count: int


@dataclass(frozen=True)
class Profile:
    source: Source
    contract_version: str = CONTRACT_VERSION
    tables: tuple[Table, ...] = ()
    relationships: tuple[Relationship, ...] = ()
    indexes: tuple[Index, ...] = ()
    sequences: tuple[Sequence, ...] = ()
    warnings: tuple[ProfileWarning, ...] = ()


@dataclass(frozen=True)
class Manifest:
    tool: str
    tool_version: str
    contract_version: str
    created_at: str  # RFC 3339, UTC
    source: Source
    schema_fingerprint: str  # catalog fingerprint, matched before and after collection
    payloads: tuple[Observation, ...] = ()
    warnings: tuple[ProfileWarning, ...] = ()
    stats_reset: str | None = None  # pg_stat_statements_info, when available


# ---------------------------------------------------------------------------
# Connection configuration
# ---------------------------------------------------------------------------

POSTGRES_URL_SCHEMES = ("postgres", "postgresql")

# libpq connection parameters accepted as URL query parameters, mapped to the
# environment variable that carries each to a child process. Anything outside
# this map is rejected rather than dropped: silently discarding sslmode would
# downgrade a connection the customer asked to encrypt.
LIBPQ_QUERY_PARAMS = {
    "dbname": "PGDATABASE",
    "user": "PGUSER",
    "password": "PGPASSWORD",
    "host": "PGHOST",
    "port": "PGPORT",
    "sslmode": "PGSSLMODE",
    "sslrootcert": "PGSSLROOTCERT",
    "sslcert": "PGSSLCERT",
    "sslkey": "PGSSLKEY",
    "connect_timeout": "PGCONNECT_TIMEOUT",
    "application_name": "PGAPPNAME",
    "options": "PGOPTIONS",
}

# Environment keys whose values must never be rendered.
SECRET_ENV_MARKERS = ("PASSWORD", "PASSFILE", "KEY")

MIN_PORT = 1
MAX_PORT = 65535


def redact_env(env: dict[str, str]) -> dict[str, str]:
    """Return a copy of env with secret values masked, safe to print."""
    return {
        key: (REDACTED if any(marker in key.upper() for marker in SECRET_ENV_MARKERS) else value)
        for key, value in env.items()
    }


def parse_connection_url(url: str) -> dict[str, str]:
    """Parse a PostgreSQL connection URL into libpq environment variables.

    Credentials travel to child processes through the environment, never on a
    command line, where any user on the box could read them out of the process
    list. Absent components are omitted rather than defaulted, so libpq's own
    defaults and the customer's existing PG* settings still apply.

    Raises ConfigError. No error message quotes any part of the URL.
    """
    try:
        parts = urllib.parse.urlsplit(url)
    except ValueError:
        raise ConfigError("the connection URL could not be parsed") from None

    if parts.scheme not in POSTGRES_URL_SCHEMES:
        raise ConfigError(
            "the connection URL must begin with postgres:// or postgresql://"
        ) from None

    env = {}

    # Query parameters first, so explicit URL components win over them.
    for key, value in urllib.parse.parse_qsl(parts.query, keep_blank_values=True):
        if key not in LIBPQ_QUERY_PARAMS:
            raise ConfigError(
                f"the connection URL sets an unsupported parameter {key!r}; "
                f"supported: {', '.join(sorted(LIBPQ_QUERY_PARAMS))}"
            )
        env[LIBPQ_QUERY_PARAMS[key]] = value

    try:
        hostname = parts.hostname
        port = parts.port
    except ValueError:
        raise ConfigError("the connection URL has an invalid port") from None

    if hostname:
        env["PGHOST"] = hostname
    if port is not None:
        if not MIN_PORT <= port <= MAX_PORT:
            raise ConfigError(f"the connection URL port must be {MIN_PORT}-{MAX_PORT}") from None
        env["PGPORT"] = str(port)

    # urlsplit does not percent-decode userinfo; a password containing @ : or /
    # must be encoded in the URL and decoded here.
    if parts.username:
        env["PGUSER"] = urllib.parse.unquote(parts.username)
    if parts.password:
        env["PGPASSWORD"] = urllib.parse.unquote(parts.password)

    database = urllib.parse.unquote(parts.path.lstrip("/"))
    if database:
        env["PGDATABASE"] = database
    if not env.get("PGDATABASE"):
        raise ConfigError(
            "the connection URL must name a database, as a path or a dbname parameter"
        )

    return env


@dataclass(repr=False)
class PostgresConfig:
    """Everything a postgres run needs. Never printed without redaction."""

    env: dict[str, str]  # libpq environment for child processes; holds PGPASSWORD
    output: Path
    schema_include: tuple[str, ...] = ()
    schema_exclude: tuple[str, ...] = ()
    psql_path: str = "psql"
    pg_dump_path: str = "pg_dump"
    # collector: exclude-begin
    dbworkload_path: str = "dbworkload"
    # collector: exclude-end
    timeout: int = DEFAULT_TIMEOUT_SECONDS

    def __repr__(self) -> str:
        # Default dataclass repr would print PGPASSWORD. This class is likely to
        # end up in a log line or an exception someday; make that safe now.
        return (
            f"PostgresConfig(env={redact_env(self.env)!r}, output={str(self.output)!r}, "
            f"schema_include={self.schema_include!r}, schema_exclude={self.schema_exclude!r}, "
            f"psql_path={self.psql_path!r}, pg_dump_path={self.pg_dump_path!r}, "
            f"timeout={self.timeout!r})"
        )


def _dedupe(values) -> tuple[str, ...]:
    """Order-preserving deduplication."""
    return tuple(dict.fromkeys(values or ()))


# PostgreSQL reserves the pg_ prefix for system schemas, which covers pg_catalog,
# pg_toast, and the per-session pg_temp_N and pg_toast_temp_N.
RESERVED_SCHEMA_PREFIX = "pg_"
RESERVED_SCHEMAS = ("information_schema",)


def require_user_schema(name: str) -> None:
    """Reject a system schema given to --schema-include.

    Dumping one is never what the operator meant, and a pg_temp_N schema would
    make the bundle depend on a live session.
    """
    lowered = name.lower()
    if lowered.startswith(RESERVED_SCHEMA_PREFIX) or lowered in RESERVED_SCHEMAS:
        raise ConfigError(
            f"--schema-include {name}: system schemas cannot be profiled; PostgreSQL "
            f"reserves the {RESERVED_SCHEMA_PREFIX} prefix and information_schema"
        )


def schema_is_selected(name: str, config: PostgresConfig) -> bool:
    """Report whether a schema is in scope for this run."""
    if config.schema_include:
        return name in config.schema_include
    return name not in config.schema_exclude


def build_postgres_config(
    args: argparse.Namespace, env: dict[str, str] | None = None
) -> PostgresConfig:
    """Validate CLI arguments and the environment into a PostgresConfig."""
    env = os.environ if env is None else env

    url = args.url or env.get(URL_ENV_VAR)
    if not url:
        raise ConfigError(f"no connection URL: set {URL_ENV_VAR} or pass --url")

    output = Path(args.output).expanduser()
    if output.suffix != ".zip":
        raise ConfigError("--output must name a .zip file")
    # Resolve the directory, never the file. Path.resolve() on the whole path
    # follows a symlinked destination, which would hide it from the symlink
    # check at publication time -- publishing through a symlink is refused, not
    # quietly redirected.
    output = output.parent.resolve() / output.name

    schema_include = _dedupe(args.schema_include)
    schema_exclude = _dedupe(args.schema_exclude)
    for name in schema_include:
        require_user_schema(name)
    if schema_include and schema_exclude:
        raise ConfigError("--schema-include and --schema-exclude cannot be combined")

    if args.timeout <= 0:
        raise ConfigError("--timeout must be a positive number of seconds")

    return PostgresConfig(
        env=parse_connection_url(url),
        output=output,
        schema_include=schema_include,
        schema_exclude=schema_exclude,
        psql_path=args.psql_path,
        pg_dump_path=args.pg_dump_path,
        timeout=args.timeout,
    )


# ---------------------------------------------------------------------------
# Server version gate
# ---------------------------------------------------------------------------


def format_server_version(version_num: int) -> str:
    """Render a server_version_num as a human major.minor, e.g. 160002 -> 16.2."""
    return f"{version_num // 10000}.{version_num % 10000}"


def require_supported_version(version_num: int) -> None:
    """Raise unless the server is a PostgreSQL major this release supports."""
    if not MIN_SERVER_VERSION_NUM <= version_num < MAX_SERVER_VERSION_NUM:
        raise UnsupportedServerVersion(
            f"source server is PostgreSQL {format_server_version(version_num)}; "
            f"this release of {PROG} supports PostgreSQL {SUPPORTED_MAJOR} only"
        )


# ---------------------------------------------------------------------------
# Subprocess helpers
# ---------------------------------------------------------------------------
# Credentials reach psql and pg_dump through the environment only. Nothing here
# ever places one on a command line: argv is visible to every other user on the
# box, the environment of a running process is not.

# -X ignores ~/.psqlrc, so a customer's local settings cannot change our output
# format. -w never prompts for a password: without it psql blocks on a terminal
# read and we would fail by timeout instead of immediately. --csv gives quoting
# we can parse unambiguously; note that -A would override it, so it is absent
# deliberately. -t drops the header row. ON_ERROR_STOP turns a SQL error into a
# nonzero exit rather than a silent empty result.
PSQL_ARGS = ("-X", "-w", "--csv", "-t", "-v", "ON_ERROR_STOP=1")

# pg_dump has no --csv/-t equivalent; -w is the same no-prompt guarantee.
PG_DUMP_ARGS = ("-w",)

# Connection strings in any form, and password assignments in libpq or shell
# syntax. Applied to child-process stderr before it is shown or logged.
URL_IN_TEXT = re.compile(r"postgres(?:ql)?://[^\s'\"]+", re.IGNORECASE)
# The value stops at a delimiter rather than at whitespace, so a password quoted
# or parenthesised in the message does not swallow the punctuation around it. A
# password that itself contains a delimiter is still caught by the env-value pass
# below.
PASSWORD_ASSIGNMENT = re.compile(r"\b(?:pg)?password\s*=\s*[^\s'\"();,]+", re.IGNORECASE)

# Env values worth scrubbing out of an error message. PGPASSWORD always goes,
# however short. The rest are identifiers, not secrets, but they are still the
# customer's infrastructure, so they go too when they are long enough to be
# distinctive. Below that length a blind replace would shred unrelated words in
# the message and destroy the diagnostic. PGPORT is deliberately absent: a bare
# port number matches far too much text.
ALWAYS_REDACTED_ENV = ("PGPASSWORD",)
REDACTED_IF_DISTINCTIVE_ENV = (
    "PGUSER",
    "PGHOST",
    "PGDATABASE",
    "PGOPTIONS",
    "PGAPPNAME",
    "PGSSLCERT",
    "PGSSLKEY",
    "PGSSLROOTCERT",
)
MIN_DISTINCTIVE_LENGTH = 4


def safe_env(config: PostgresConfig) -> dict[str, str]:
    """Build the environment for a child process.

    Starts from our own environment so the customer's PGSSLMODE, PGSSLROOTCERT
    and friends keep working, drops every DBPROFILER_* variable so no child ever
    sees the raw URL, then lets the parsed connection settings win. LC_ALL is
    pinned so error text and number formatting do not depend on the operator's
    locale.
    """
    env = {key: value for key, value in os.environ.items() if not key.startswith("DBPROFILER_")}
    env.update(config.env)
    env["LC_ALL"] = "C"
    return env


def redact_error(text: str | None, env: dict[str, str] | None = None) -> str:
    """Scrub connection details out of child-process output."""
    if not text:
        return ""

    redacted = URL_IN_TEXT.sub(REDACTED, text)
    redacted = PASSWORD_ASSIGNMENT.sub(f"password={REDACTED}", redacted)

    env = env or {}
    secrets = [env[key] for key in ALWAYS_REDACTED_ENV if env.get(key)]
    secrets += [
        env[key]
        for key in REDACTED_IF_DISTINCTIVE_ENV
        if env.get(key) and len(env[key]) >= MIN_DISTINCTIVE_LENGTH
    ]
    # Longest first, so a value that contains another is not partly rewritten.
    for secret in sorted(secrets, key=len, reverse=True):
        redacted = redacted.replace(secret, REDACTED)

    return redacted.strip()


def run_command(argv: list[str], config: PostgresConfig, what: str, cwd=None) -> str:
    """Run one child process and return its stdout.

    The single subprocess call site in this file; audit_subprocess_usage()
    enforces that. Every failure path raises CommandError with redacted text.
    """
    env = safe_env(config)
    try:
        completed = subprocess.run(
            argv,
            env=env,
            cwd=cwd,
            stdin=subprocess.DEVNULL,
            capture_output=True,
            text=True,
            timeout=config.timeout,
            check=False,
        )
    except FileNotFoundError:
        raise CommandError(f"{what} not found on PATH: {argv[0]}") from None
    except subprocess.TimeoutExpired:
        raise CommandError(f"{what} timed out after {config.timeout}s") from None

    if completed.returncode != 0:
        detail = redact_error(completed.stderr, env)
        raise CommandError(f"{what} exited with status {completed.returncode}: {detail}")

    return completed.stdout


def run_psql(sql: str, config: PostgresConfig) -> list[list[str]]:
    """Run one SQL statement and return its rows, header excluded."""
    argv = [config.psql_path, *PSQL_ARGS, "-c", sql]
    output = run_command(argv, config, "psql")
    return list(csv.reader(io.StringIO(output)))


def run_psql_scalar(sql: str, config: PostgresConfig) -> str:
    """Run a statement expected to yield exactly one row of one column."""
    rows = run_psql(sql, config)
    if len(rows) != 1 or len(rows[0]) != 1:
        raise CommandError(
            f"expected a single value from psql, got {len(rows)} row(s) of an unexpected shape"
        )
    return rows[0][0].strip()


def run_pg_dump(extra_args, config: PostgresConfig) -> str:
    """Run pg_dump with the given arguments and return its stdout."""
    argv = [config.pg_dump_path, *PG_DUMP_ARGS, *extra_args]
    return run_command(argv, config, "pg_dump")


def probe_server_version(config: PostgresConfig) -> int:
    """Read server_version_num from the source and enforce the supported major."""
    raw = run_psql_scalar(SQL_SERVER_VERSION, config)
    try:
        version_num = int(raw)
    except ValueError:
        raise CommandError("the source server did not report a usable server_version_num") from None
    require_supported_version(version_num)
    return version_num


# The first run of digits in "pg_dump (PostgreSQL) 16.2" and its packaged
# variants. Only the major matters here.
PG_DUMP_VERSION = re.compile(r"(\d+)")


def probe_pg_dump_major(config: PostgresConfig) -> int:
    """Read the local pg_dump major version. Makes no connection.

    --version has to be argv[1], alone. pg_dump special-cases it by comparing
    argv[1] before getopt runs, and its long-option table has no entry for it,
    so putting anything ahead of it -- even PG_DUMP_ARGS' harmless -w -- makes
    it an unrecognized option and pg_dump exits 1. Nothing here connects, so
    there is no prompt for -w to suppress anyway.
    """
    output = run_command([config.pg_dump_path, "--version"], config, "pg_dump")
    match = PG_DUMP_VERSION.search(output)
    if not match:
        raise CommandError("pg_dump did not report a usable version")
    return int(match.group(1))


def require_compatible_pg_dump(pg_dump_major: int, server_version_num: int) -> None:
    """Raise unless the local pg_dump is at least as new as the source server.

    An older pg_dump does not refuse a newer server outright in every case; it
    can emit a dump that is quietly wrong. Checking first is cheaper than
    discovering that during a migration.
    """
    server_major = server_version_num // 10000
    if pg_dump_major < server_major:
        raise UnsupportedClientVersion(
            f"local pg_dump is version {pg_dump_major} but the source server is "
            f"PostgreSQL {server_major}; use a pg_dump of {server_major} or newer"
        )


# ---------------------------------------------------------------------------
# Collectors
# ---------------------------------------------------------------------------
# (tasks 5-6) collect_catalog(), collect_workload().

# --no-owner and --no-privileges drop role names and grants: they are the
# customer's access control, not schema shape a migration needs.
PG_DUMP_SCHEMA_ARGS = ("--schema-only", "--no-owner", "--no-privileges")

# Field and record separators for the fingerprint's canonical form. ASCII unit
# and record separators cannot occur in a PostgreSQL identifier, so no relation
# name can forge a boundary and collide with a different set of relations.
FIELD_SEPARATOR = "\x1f"
RECORD_SEPARATOR = "\x1e"


def build_pg_dump_args(config: PostgresConfig) -> list[str]:
    """Build the pg_dump arguments for this run. Never includes a credential."""
    args = list(PG_DUMP_SCHEMA_ARGS)
    for name in config.schema_include:
        args += ["-n", name]
    for name in config.schema_exclude:
        args += ["-N", name]
    return args


def schema_fingerprint(config: PostgresConfig) -> str:
    """Fingerprint the catalog objects in scope, for drift detection.

    Each psql invocation is its own transaction, so the collection as a whole is
    not isolated. Comparing this fingerprint before and after collection turns
    concurrent DDL into a detected, fatal condition rather than a bundle that
    silently mixes two versions of a schema.

    Scope filtering happens here rather than in SQL: the query stays a fixed
    module constant that --check-safety can audit, and a schema the operator
    excluded cannot abort the run by changing underneath it.
    """
    rows = [
        tuple(row)
        for row in run_psql(SQL_SCHEMA_FINGERPRINT, config)
        if len(row) == 3 and schema_is_selected(row[0], config)
    ]
    canonical = "".join(FIELD_SEPARATOR.join(row) + RECORD_SEPARATOR for row in sorted(rows))
    return hashlib.sha256(canonical.encode("utf-8")).hexdigest()


def collect_schema(config: PostgresConfig, server_version_num: int) -> tuple[str, str]:
    """Return (schema DDL, catalog fingerprint taken before the dump).

    The client check runs first so a too-old pg_dump fails before it produces
    anything. The fingerprint is taken before the dump so that the
    after-collection recheck also covers drift during the dump itself.
    """
    require_compatible_pg_dump(probe_pg_dump_major(config), server_version_num)
    digest = schema_fingerprint(config)
    schema_sql = run_pg_dump(build_pg_dump_args(config), config)
    return schema_sql, digest


# --- catalog value parsing -------------------------------------------------
# psql --csv renders NULL as an empty field, booleans as t/f, and arrays as
# their PostgreSQL text form. These turn that back into Python.


def pg_bool(text: str) -> bool:
    return text == "t"


def pg_int(text: str, default: int = 0) -> int:
    """Parse an integer field, tolerating the float form PostgreSQL renders some in.

    The exact parse comes first because it is the only one that survives a
    64-bit bound: bigint's maximum does not fit a float64, and routing it
    through one silently returns a number one larger than the value the
    sequence will actually stop at.
    """
    try:
        return int(text)
    except ValueError:
        pass
    try:
        return int(float(text))
    except ValueError:
        return default


def pg_float(text: str) -> float | None:
    try:
        return float(text)
    except ValueError:
        return None


def pg_text(text: str) -> str | None:
    """Parse a text field that may be NULL.

    ``--csv`` renders NULL as an empty field, so the two are indistinguishable
    on the wire. Every caller reads a catalog column -- a collation name, an
    operator class, a default expression, an identity kind -- that PostgreSQL
    cannot store as the empty string, so an empty field can only be NULL.
    """
    return text or None


def parse_pg_array(text: str) -> tuple[str, ...]:
    """Parse a PostgreSQL array literal into its elements.

    Elements containing a comma, brace, quote or backslash arrive quoted and
    escaped. Splitting on "," would corrupt exactly the values -- keys with
    embedded commas, text with punctuation -- that matter most for join shape.
    """
    if not text.startswith("{") or not text.endswith("}"):
        return ()
    body = text[1:-1]
    if not body:
        return ()

    items: list[str] = []
    current: list[str] = []
    quoted = False
    escaped = False
    for char in body:
        if escaped:
            current.append(char)
            escaped = False
        elif char == "\\":
            escaped = True
        elif char == '"':
            quoted = not quoted
        elif char == "," and not quoted:
            items.append("".join(current))
            current = []
        else:
            current.append(char)
    items.append("".join(current))
    return tuple(items)


def parse_pg_float_array(text: str) -> tuple[float, ...]:
    parsed = (pg_float(item) for item in parse_pg_array(text))
    return tuple(value for value in parsed if value is not None)


# --- type support ----------------------------------------------------------

# PostgreSQL base types with a direct CockroachDB equivalent. Anything absent is
# reported unsupported: for a migration plan a false negative costs an
# investigation, while a false positive costs a failed cutover.
SUPPORTED_TYPE_NAMES = frozenset(
    {
        "bit",
        "bool",
        "bpchar",
        "bytea",
        "char",
        "date",
        "float4",
        "float8",
        "inet",
        "int2",
        "int4",
        "int8",
        "interval",
        "json",
        "jsonb",
        "name",
        "numeric",
        "oid",
        "text",
        "time",
        "timestamp",
        "timestamptz",
        "timetz",
        "uuid",
        "varbit",
        "varchar",
    }
)

# pg_type.typtype values with no CockroachDB equivalent: composite, domain,
# range, multirange. Enums ('e') are supported and handled separately.
UNSUPPORTED_TYPE_KINDS = frozenset({"c", "d", "r", "m"})

ENUM_TYPE_KIND = "e"
ARRAY_TYPE_CATEGORY = "A"


def is_supported_type(type_name: str, type_kind: str, type_category: str) -> bool:
    """Report whether a column type has a CockroachDB equivalent."""
    if type_kind == ENUM_TYPE_KIND:
        return True
    if type_kind in UNSUPPORTED_TYPE_KINDS:
        return False
    if type_category == ARRAY_TYPE_CATEGORY:
        # An array's element type is its own type name with a leading underscore.
        return type_name.lstrip("_") in SUPPORTED_TYPE_NAMES
    return type_name in SUPPORTED_TYPE_NAMES


# --- collected records -----------------------------------------------------
# Raw catalog rows, one dataclass per query. Deliberately separate from the
# contract types above: these hold PostgreSQL's own encodings, including raw
# statistic values, and nothing here is serialized directly.


@dataclass(frozen=True)
class CatalogTable:
    schema: str
    name: str
    relkind: str
    reltuples: float
    size_bytes: int
    relpages: int = 0
    has_toast: bool = False


@dataclass(frozen=True)
class CatalogColumn:
    schema: str
    table: str
    name: str
    ordinal: int
    data_type: str
    type_name: str
    is_nullable: bool
    is_supported: bool
    collation: str | None = None
    default_expression: str | None = None
    identity: str | None = None  # pg_attribute.attidentity, spelled out
    stats_target: int = -1  # -1 is "use the system default"


@dataclass(frozen=True)
class ColumnStatistics:
    """One pg_stats row, holding the source's own values."""

    schema: str
    table: str
    column: str
    null_frac: float
    avg_width: int
    n_distinct: float  # negative means "fraction of rows"; resolved in normalization
    most_common_vals: tuple[str, ...]
    most_common_freqs: tuple[float, ...]
    histogram_bounds: tuple[str, ...]
    correlation: float | None = None


@dataclass(frozen=True)
class ExtendedStatistics:
    schema: str
    table: str
    name: str
    columns: tuple[str, ...]
    # Column-set -> distinct estimate. A mapping rather than a tuple because
    # composite fan-out looks up an exact column set; this is a collection
    # record, not part of the serialized contract.
    n_distinct: dict
    # Each element is one combination of values across `columns`, rendered by
    # PostgreSQL as a nested array literal.
    most_common_vals: tuple[str, ...] = ()
    most_common_freqs: tuple[float, ...] = ()
    most_common_base_freqs: tuple[float, ...] = ()


@dataclass(frozen=True)
class CatalogForeignKey:
    constraint_name: str
    child_schema: str
    child_table: str
    child_columns: tuple[str, ...]
    parent_schema: str
    parent_table: str
    parent_columns: tuple[str, ...]
    on_update: str
    on_delete: str


@dataclass(frozen=True)
class CatalogIndex:
    schema: str
    table: str
    name: str
    is_unique: bool
    is_primary: bool
    is_valid: bool = True
    is_clustered: bool = False
    is_partial: bool = False
    has_expressions: bool = False
    key_attribute_count: int = 0  # indnkeyatts
    attribute_count: int = 0  # indnatts, key columns plus INCLUDE payload


@dataclass(frozen=True)
class CatalogIndexColumn:
    schema: str
    table: str
    index: str
    position: int  # 1-based, as declared
    name: str | None  # None for an expression key
    option_bits: int | None  # pg_index.indoption; None for an INCLUDE column
    operator_class: str | None
    collation: str | None
    is_key: bool


@dataclass(frozen=True)
class CatalogSequence:
    schema: str
    name: str
    start: int
    increment: int
    minimum: int
    maximum: int
    cache: int
    cycles: bool


@dataclass(frozen=True)
class CatalogObservations:
    tables: tuple[CatalogTable, ...] = ()
    columns: tuple[CatalogColumn, ...] = ()
    column_stats: tuple[ColumnStatistics, ...] = ()
    extended_stats: tuple[ExtendedStatistics, ...] = ()
    foreign_keys: tuple[CatalogForeignKey, ...] = ()
    indexes: tuple[CatalogIndex, ...] = ()
    index_columns: tuple[CatalogIndexColumn, ...] = ()
    sequences: tuple[CatalogSequence, ...] = ()
    collate: str = ""
    ctype: str = ""


# pg_constraint stores referential actions as single characters.
REFERENTIAL_ACTIONS = {
    "a": "NO ACTION",
    "r": "RESTRICT",
    "c": "CASCADE",
    "n": "SET NULL",
    "d": "SET DEFAULT",
}

# Relation kinds this release cannot model. Partitioning and inheritance change
# row-count and fan-out arithmetic -- a parent's reltuples is not the sum of its
# children, and a fan-out computed as though it were would be silently wrong.
UNSUPPORTED_RELKINDS = {"p": "partitioned table", "I": "partitioned index"}

# pg_index.indoption flag bits, per position.
INDOPTION_DESC = 0x0001
INDOPTION_NULLS_FIRST = 0x0002

# pg_attribute.attidentity. Empty means the column is not an identity column.
IDENTITY_KINDS = {"a": "always", "d": "by default"}

# pg_attribute.attstattarget when the column uses whatever default_statistics_target
# happens to be set to. Reported as absent rather than as -1.
DEFAULT_STATS_TARGET = -1


def collect_catalog(config: PostgresConfig) -> CatalogObservations:
    """Read the catalog and statistics views. Reads no user table.

    Ordering is deliberate: tables and inheritance come first so an unsupported
    layout aborts before five more queries run against a database that cannot
    produce a usable profile anyway.
    """
    def in_scope(schema: str) -> bool:
        return schema_is_selected(schema, config)

    tables = tuple(
        CatalogTable(
            schema=row[0],
            name=row[1],
            relkind=row[2],
            reltuples=pg_float(row[3]) or 0.0,
            size_bytes=pg_int(row[4]),
            relpages=pg_int(row[5]),
            has_toast=pg_bool(row[6]),
        )
        for row in run_psql(SQL_TABLES, config)
        if len(row) == 7 and in_scope(row[0])
    )
    inherited = tuple(
        (row[0], row[1]) for row in run_psql(SQL_INHERITED, config) if row and in_scope(row[0])
    )
    require_supported_layout(tables, inherited)

    columns = tuple(
        CatalogColumn(
            schema=row[0],
            table=row[1],
            name=row[2],
            ordinal=pg_int(row[3]),
            data_type=row[4],
            type_name=row[5],
            is_nullable=not pg_bool(row[8]),
            is_supported=is_supported_type(row[5], row[6], row[7]),
            collation=pg_text(row[9]),
            default_expression=pg_text(row[10]),
            identity=IDENTITY_KINDS.get(row[11]),
            stats_target=pg_int(row[12], DEFAULT_STATS_TARGET),
        )
        for row in run_psql(SQL_COLUMNS, config)
        if len(row) == 13 and in_scope(row[0])
    )

    column_stats = tuple(
        ColumnStatistics(
            schema=row[0],
            table=row[1],
            column=row[2],
            null_frac=pg_float(row[3]) or 0.0,
            avg_width=pg_int(row[4]),
            n_distinct=pg_float(row[5]) or 0.0,
            most_common_vals=parse_pg_array(row[6]),
            most_common_freqs=parse_pg_float_array(row[7]),
            histogram_bounds=parse_pg_array(row[8]),
            correlation=pg_float(row[9]),
        )
        for row in run_psql(SQL_COLUMN_STATS, config)
        if len(row) == 10 and in_scope(row[0])
    )

    attnums = {(c.schema, c.table, c.ordinal): c.name for c in columns}
    extended_stats = tuple(
        ExtendedStatistics(
            schema=row[0],
            table=row[1],
            name=row[2],
            columns=parse_pg_array(row[3]),
            n_distinct=parse_extended_n_distinct(row[4], row[0], row[1], attnums),
            most_common_vals=parse_pg_array(row[5]),
            most_common_freqs=parse_pg_float_array(row[6]),
            most_common_base_freqs=parse_pg_float_array(row[7]),
        )
        for row in run_psql(SQL_EXTENDED_STATS, config)
        if len(row) == 8 and in_scope(row[0])
    )

    foreign_keys = assemble_foreign_keys(
        [row for row in run_psql(SQL_FOREIGN_KEYS, config) if len(row) == 10 and in_scope(row[1])]
    )

    indexes = tuple(
        CatalogIndex(
            schema=row[0],
            table=row[1],
            name=row[2],
            is_unique=pg_bool(row[3]),
            is_primary=pg_bool(row[4]),
            is_valid=pg_bool(row[5]),
            is_clustered=pg_bool(row[6]),
            is_partial=pg_bool(row[7]),
            has_expressions=pg_bool(row[8]),
            key_attribute_count=pg_int(row[9]),
            attribute_count=pg_int(row[10]),
        )
        for row in run_psql(SQL_INDEXES, config)
        if len(row) == 11 and in_scope(row[0])
    )

    index_columns = tuple(
        CatalogIndexColumn(
            schema=row[0],
            table=row[1],
            index=row[2],
            position=pg_int(row[3]),
            # An expression key has attnum 0, which joins to no pg_attribute row.
            name=pg_text(row[4]),
            # An INCLUDE column has no entry in indoption, so the subscript ran
            # off the end and psql rendered NULL. That is absent, not zero.
            option_bits=None if row[5] == "" else pg_int(row[5]),
            operator_class=pg_text(row[6]),
            collation=pg_text(row[7]),
            is_key=pg_bool(row[8]),
        )
        for row in run_psql(SQL_INDEX_COLUMNS, config)
        if len(row) == 9 and in_scope(row[0])
    )

    sequences = tuple(
        CatalogSequence(
            schema=row[0],
            name=row[1],
            start=pg_int(row[2]),
            increment=pg_int(row[3]),
            minimum=pg_int(row[4]),
            maximum=pg_int(row[5]),
            cache=pg_int(row[6]),
            cycles=pg_bool(row[7]),
        )
        for row in run_psql(SQL_SEQUENCES, config)
        if len(row) == 8 and in_scope(row[0])
    )

    collate, ctype = collect_database_collation(config)

    return CatalogObservations(
        tables=tuple(t for t in tables if t.relkind not in UNSUPPORTED_RELKINDS),
        columns=columns,
        column_stats=column_stats,
        extended_stats=extended_stats,
        foreign_keys=foreign_keys,
        indexes=indexes,
        index_columns=index_columns,
        sequences=sequences,
        collate=collate,
        ctype=ctype,
    )


def collect_database_collation(config: PostgresConfig) -> tuple[str, str]:
    """Return (datcollate, datctype) for the database being profiled."""
    for row in run_psql(SQL_DATABASE_COLLATION, config):
        if len(row) == 2:
            return row[0], row[1]
    return "", ""


def require_supported_layout(tables, inherited) -> None:
    """Reject partitioned and inherited tables before anything else is read."""
    for table in tables:
        if table.relkind in UNSUPPORTED_RELKINDS:
            raise UnsupportedObject(
                f"{table.schema}.{table.name} is a {UNSUPPORTED_RELKINDS[table.relkind]}; "
                f"this release of {PROG} does not model partitioning, and a row-count or "
                "fan-out estimate derived from a partitioned parent would be wrong"
            )
    if inherited:
        schema, name = inherited[0]
        raise UnsupportedObject(
            f"{schema}.{name} inherits from another table; this release of {PROG} does not "
            "model inheritance, and estimates derived from it would be wrong"
        )


def parse_extended_n_distinct(text: str, schema: str, table: str, attnums: dict) -> dict:
    """Resolve pg_ndistinct's attnum-keyed JSON into column-name keys.

    PostgreSQL renders it as {"2, 3": 4200}, where the key is a comma-separated
    list of attribute numbers. Consumers should not have to know that.
    """
    if not text:
        return {}
    try:
        raw = json.loads(text)
    except ValueError:
        return {}

    resolved = {}
    for key, value in raw.items():
        names = tuple(attnums.get((schema, table, pg_int(part))) for part in key.split(","))
        if all(names):
            resolved[names] = float(value)
    return resolved


def assemble_foreign_keys(rows) -> tuple[CatalogForeignKey, ...]:
    """Group one-row-per-column output into one record per constraint."""
    grouped: dict = {}
    for row in rows:
        key = (row[0], row[1], row[2])
        grouped.setdefault(key, []).append(row)

    keys = []
    for (name, child_schema, child_table), members in grouped.items():
        members.sort(key=lambda row: pg_int(row[7]))
        first = members[0]
        keys.append(
            CatalogForeignKey(
                constraint_name=name,
                child_schema=child_schema,
                child_table=child_table,
                child_columns=tuple(row[5] for row in members),
                parent_schema=first[3],
                parent_table=first[4],
                parent_columns=tuple(row[6] for row in members),
                on_update=REFERENTIAL_ACTIONS.get(first[8], ""),
                on_delete=REFERENTIAL_ACTIONS.get(first[9], ""),
            )
        )
    return tuple(sorted(keys, key=lambda fk: (fk.child_schema, fk.child_table, fk.constraint_name)))


# --- workload telemetry ----------------------------------------------------
# Tier 1: what the source actually does, as opposed to what it contains. All of
# it is best-effort. A role with catalog access but no statistics access still
# gets a bundle -- an omitted section with a warning beside it is more useful
# than a failed run, and the operator is often not the person who can grant the
# missing privilege.


@dataclass(frozen=True)
class TableActivity:
    schema: str
    table: str
    seq_scan: int
    seq_tup_read: int
    idx_scan: int
    idx_tup_fetch: int
    n_tup_ins: int
    n_tup_upd: int
    n_tup_del: int
    n_tup_hot_upd: int
    n_live_tup: int
    n_dead_tup: int
    n_mod_since_analyze: int
    # Timestamps stay as the server rendered them. Empty means never.
    last_vacuum: str
    last_autovacuum: str
    last_analyze: str
    last_autoanalyze: str
    vacuum_count: int
    autovacuum_count: int
    analyze_count: int
    autoanalyze_count: int


@dataclass(frozen=True)
class IndexActivity:
    schema: str
    table: str
    index: str
    idx_scan: int
    idx_tup_read: int
    idx_tup_fetch: int
    size_bytes: int


@dataclass(frozen=True)
class StatementActivity:
    """One pg_stat_statements entry, with the statement text as the view holds it."""

    queryid: str
    query_text: str
    calls: int
    total_exec_time: float
    mean_exec_time: float
    stddev_exec_time: float
    rows: int
    shared_blks_hit: int
    shared_blks_read: int
    shared_blks_dirtied: int
    shared_blks_written: int
    temp_blks_read: int
    temp_blks_written: int


@dataclass(frozen=True)
class WorkloadObservations:
    table_activity: tuple[TableActivity, ...] = ()
    index_activity: tuple[IndexActivity, ...] = ()
    statements: tuple[StatementActivity, ...] = ()
    stats_reset: str | None = None
    warnings: tuple[ProfileWarning, ...] = ()


def collect_workload(config: PostgresConfig) -> WorkloadObservations:
    """Read the statistics views. Reads no user table.

    Every source is independently optional: one unreadable view costs its own
    section and nothing else.
    """
    warnings: list[ProfileWarning] = []

    table_activity = tuple(
        TableActivity(
            schema=row[0],
            table=row[1],
            seq_scan=pg_int(row[2]),
            seq_tup_read=pg_int(row[3]),
            idx_scan=pg_int(row[4]),
            idx_tup_fetch=pg_int(row[5]),
            n_tup_ins=pg_int(row[6]),
            n_tup_upd=pg_int(row[7]),
            n_tup_del=pg_int(row[8]),
            n_tup_hot_upd=pg_int(row[9]),
            n_live_tup=pg_int(row[10]),
            n_dead_tup=pg_int(row[11]),
            n_mod_since_analyze=pg_int(row[12]),
            last_vacuum=row[13],
            last_autovacuum=row[14],
            last_analyze=row[15],
            last_autoanalyze=row[16],
            vacuum_count=pg_int(row[17]),
            autovacuum_count=pg_int(row[18]),
            analyze_count=pg_int(row[19]),
            autoanalyze_count=pg_int(row[20]),
        )
        for row in optional_rows(
            SQL_TABLE_ACTIVITY, config, "pg_stat_user_tables", warnings, width=21
        )
        if schema_is_selected(row[0], config)
    )

    index_activity = tuple(
        IndexActivity(
            schema=row[0],
            table=row[1],
            index=row[2],
            idx_scan=pg_int(row[3]),
            idx_tup_read=pg_int(row[4]),
            idx_tup_fetch=pg_int(row[5]),
            size_bytes=pg_int(row[6]),
        )
        for row in optional_rows(
            SQL_INDEX_ACTIVITY, config, "pg_stat_user_indexes", warnings, width=7
        )
        if schema_is_selected(row[0], config)
    )

    statements, stats_reset = collect_statements(config, warnings)

    return WorkloadObservations(
        table_activity=table_activity,
        index_activity=index_activity,
        statements=statements,
        stats_reset=stats_reset,
        warnings=tuple(warnings),
    )


def optional_rows(sql, config, relation, warnings, width):
    """Run one statistics query, degrading a failure to a warning.

    The CommandError message is already redacted by run_command, so it is safe
    to carry into a warning that ends up in the manifest.
    """
    try:
        rows = run_psql(sql, config)
    except CommandError as error:
        warnings.append(
            ProfileWarning(
                code=f"{relation}_unavailable",
                message=f"{relation} could not be read, so its section is omitted: {error}",
                relation=relation,
            )
        )
        return []
    return [row for row in rows if len(row) == width]


def collect_statements(config, warnings):
    """Return (statements, stats_reset), warning instead of failing.

    The extension probe comes first: on a database without pg_stat_statements
    -- the common case, since it is not installed by default -- this costs one
    query rather than two failures.
    """
    try:
        installed = run_psql(SQL_STATEMENTS_INSTALLED, config)
    except CommandError as error:
        warnings.append(
            ProfileWarning(
                code="pg_stat_statements_unavailable",
                message=f"could not determine whether pg_stat_statements is installed: {error}",
                relation="pg_stat_statements",
            )
        )
        return (), None

    if not any(row and row[0].strip() for row in installed):
        warnings.append(
            ProfileWarning(
                code="pg_stat_statements_missing",
                message=(
                    "pg_stat_statements is not installed, so no workload telemetry was "
                    "collected; the profile describes the schema but not how it is used"
                ),
                relation="pg_stat_statements",
            )
        )
        return (), None

    stats_reset = None
    try:
        raw = run_psql_scalar(SQL_STATEMENTS_RESET, config)
        stats_reset = raw or None
    except CommandError as error:
        warnings.append(
            ProfileWarning(
                code="pg_stat_statements_info_unavailable",
                message=(
                    "pg_stat_statements_info could not be read, so the age of the "
                    f"statement counters is unknown: {error}"
                ),
                relation="pg_stat_statements_info",
            )
        )

    rows = optional_rows(SQL_STATEMENTS, config, "pg_stat_statements", warnings, width=13)
    return dedupe_statements(rows), stats_reset


def dedupe_statements(rows) -> tuple[StatementActivity, ...]:
    """One record per queryid, keeping the first occurrence.

    pg_stat_statements holds a separate entry per (userid, dbid, queryid), so
    the same statement appears once per role that ran it. The query arrives
    ordered by total execution time, so "first" is the most expensive
    occurrence -- the one a migration plan should be sized against.
    """
    seen = set()
    statements = []
    for row in rows:
        queryid = row[0]
        if queryid in seen:
            continue
        seen.add(queryid)
        statements.append(
            StatementActivity(
                queryid=queryid,
                query_text=row[1],
                calls=pg_int(row[2]),
                total_exec_time=pg_float(row[3]) or 0.0,
                mean_exec_time=pg_float(row[4]) or 0.0,
                stddev_exec_time=pg_float(row[5]) or 0.0,
                rows=pg_int(row[6]),
                shared_blks_hit=pg_int(row[7]),
                shared_blks_read=pg_int(row[8]),
                shared_blks_dirtied=pg_int(row[9]),
                shared_blks_written=pg_int(row[10]),
                temp_blks_read=pg_int(row[11]),
                temp_blks_written=pg_int(row[12]),
            )
        )
    return tuple(statements)


# ---------------------------------------------------------------------------
# Normalization
# ---------------------------------------------------------------------------
# Turns collected catalog rows into the contract. Two rules govern this section.
#
# PostgreSQL-native names stay out of the contract and live in `provenance`
# instead. A consumer reading profile.json should not have to know that
# reltuples is an estimate, or that n_distinct is negative when it means a
# fraction. The native encodings are recorded rather than discarded, because a
# number without its derivation is not auditable.
#
# Nothing is invented. Where PostgreSQL has no estimate, the contract carries
# None and a fan-out says insufficient_statistics. A plausible number is worse
# than a gap: a gap gets investigated.

# pg_stats.most_common_freqs are fractions of all rows in the table, nulls
# included -- not fractions of the non-null rows, and not of the distinct values.
FREQ_BASIS = "all rows, nulls included"

HISTOGRAM_BASIS = (
    "pg_stats.histogram_bounds are equi-depth bucket boundaries, ascending under the "
    "column collation and excluding the most-common values and nulls"
)

CORRELATION_BASIS = (
    "pg_stats.correlation is physical-to-logical order correlation over the non-null "
    "values only, so it does not describe where the nulls sit"
)

# PostgreSQL's block size, and the unit pg_class.relpages counts in. Configurable
# at compile time; 8 KiB is the default and what every packaged build ships.
PAGE_SIZE_BYTES = 8192

FAN_OUT_ESTIMATED = "estimated"
FAN_OUT_INSUFFICIENT = "insufficient_statistics"
BASIS_SINGLE_COLUMN = "single_column"
BASIS_EXTENDED_STATISTICS = "extended_statistics"
BASIS_COMPOSITE = "composite"

# The percentile reported alongside the mean. The mean alone hides skew, and
# skew is the thing that breaks a migration: a table whose average parent has
# ten children can still have one parent with half a million.
FAN_OUT_PERCENTILE = 0.99


def resolve_distinct(n_distinct: float, row_count: float) -> float | None:
    """Resolve pg_stats.n_distinct into an absolute count.

    PostgreSQL stores a positive value as a count and a negative one as a
    fraction of the table's rows -- the second form is how it expresses "this
    column stays unique as the table grows". Zero means it has no estimate.
    """
    if n_distinct == 0:
        return None
    if n_distinct < 0:
        return abs(n_distinct) * row_count
    return n_distinct


def describe_distinct(n_distinct: float, row_count: float) -> str:
    """Record the native encoding behind a resolved distinct estimate."""
    if n_distinct == 0:
        return "pg_stats.n_distinct=0: PostgreSQL has no distinct estimate for this column"
    if n_distinct < 0:
        return (
            f"pg_stats.n_distinct={format_number(n_distinct)} is a fraction of rows, "
            f"resolved against pg_class.reltuples={format_number(row_count)}"
        )
    return f"pg_stats.n_distinct={format_number(n_distinct)} is an absolute count"


def format_number(value: float) -> str:
    """Render a float without a trailing .0, so provenance reads like the catalog."""
    return str(int(value)) if float(value).is_integer() else str(value)


def normalize_columns(catalog: CatalogObservations) -> dict:
    """Return (schema, table) -> ordered tuple of contract Columns."""
    row_counts = {(t.schema, t.name): t.reltuples for t in catalog.tables}
    stats = {(s.schema, s.table, s.column): s for s in catalog.column_stats}

    by_table: dict = {}
    for column in sorted(catalog.columns, key=lambda c: (c.schema, c.table, c.ordinal)):
        key = (column.schema, column.table, column.name)
        by_table.setdefault((column.schema, column.table), []).append(
            normalize_column(
                column,
                stats.get(key),
                row_counts.get((column.schema, column.table), 0.0),
            )
        )
    return {table: tuple(columns) for table, columns in by_table.items()}


def normalize_column(column, statistic, row_count) -> Column:
    """Build one contract Column from its catalog row and its pg_stats row."""
    declared = dict(
        schema=column.schema,
        table=column.table,
        name=column.name,
        ordinal=column.ordinal,
        data_type=column.data_type,
        is_nullable=column.is_nullable,
        is_supported=column.is_supported,
        collation=column.collation,
        default_expression=column.default_expression,
        identity=column.identity,
        statistics_target=(
            None if column.stats_target == DEFAULT_STATS_TARGET else column.stats_target
        ),
    )

    if statistic is None:
        return Column(
            **declared,
            provenance=(
                "no pg_stats row: the column has never been analyzed, so PostgreSQL "
                "has no distribution for it"
            ),
        )

    return Column(
        **declared,
        null_fraction=statistic.null_frac,
        avg_width_bytes=statistic.avg_width,
        distinct_estimate=resolve_distinct(statistic.n_distinct, row_count),
        most_common_values=statistic.most_common_vals,
        most_common_freqs=statistic.most_common_freqs,
        histogram_bounds=statistic.histogram_bounds,
        correlation=statistic.correlation,
        provenance=(
            f"{describe_distinct(statistic.n_distinct, row_count)}; "
            f"pg_stats.most_common_freqs are fractions of {FREQ_BASIS}; "
            f"{HISTOGRAM_BASIS}; {CORRELATION_BASIS}"
        ),
    )


def normalize_tables(catalog: CatalogObservations) -> tuple[Table, ...]:
    """Return the contract Tables, sorted, each with its columns in ordinal order."""
    columns = normalize_columns(catalog)
    return tuple(
        Table(
            schema=table.schema,
            name=table.name,
            row_count_estimate=table.reltuples,
            size_bytes=table.size_bytes,
            page_count=table.relpages,
            has_toast=table.has_toast,
            columns=columns.get((table.schema, table.name), ()),
            provenance=(
                "row_count_estimate is pg_class.reltuples, an estimate maintained by "
                "the autovacuum daemon and never a row count; size_bytes is "
                "pg_total_relation_size, including indexes and TOAST, while page_count "
                f"is pg_class.relpages over the main fork alone, in {PAGE_SIZE_BYTES}-byte pages"
            ),
        )
        for table in sorted(catalog.tables, key=lambda t: (t.schema, t.name))
    )


def normalize_indexes(catalog: CatalogObservations) -> tuple[Index, ...]:
    """Return the contract Indexes, each with its key columns in declared order."""
    by_index: dict = {}
    for entry in catalog.index_columns:
        by_index.setdefault((entry.schema, entry.table, entry.index), []).append(entry)

    return tuple(
        Index(
            schema=index.schema,
            table=index.table,
            name=index.name,
            is_unique=index.is_unique,
            is_primary=index.is_primary,
            is_valid=index.is_valid,
            is_clustered=index.is_clustered,
            is_partial=index.is_partial,
            has_expressions=index.has_expressions,
            columns=tuple(
                normalize_index_column(entry)
                for entry in sorted(
                    by_index.get((index.schema, index.table, index.name), ()),
                    key=lambda entry: entry.position,
                )
            ),
            provenance=(
                "key order, direction and null placement are pg_index.indkey and "
                "indoption; a partial index's WHERE predicate and an expression key's "
                "expression are in schema.sql, not here"
            ),
        )
        for index in sorted(catalog.indexes, key=lambda i: (i.schema, i.table, i.name))
    )


def normalize_index_column(entry: CatalogIndexColumn) -> IndexColumn:
    """Decode one key position's indoption bits into named flags."""
    bits = entry.option_bits or 0
    return IndexColumn(
        position=entry.position,
        name=entry.name,
        is_key=entry.is_key,
        descending=bool(bits & INDOPTION_DESC),
        nulls_first=bool(bits & INDOPTION_NULLS_FIRST),
        operator_class=entry.operator_class,
        collation=entry.collation,
    )


def normalize_sequences(catalog: CatalogObservations) -> tuple[Sequence, ...]:
    return tuple(
        Sequence(
            schema=sequence.schema,
            name=sequence.name,
            start=sequence.start,
            increment=sequence.increment,
            minimum=sequence.minimum,
            maximum=sequence.maximum,
            cache=sequence.cache,
            cycles=sequence.cycles,
        )
        for sequence in sorted(catalog.sequences, key=lambda s: (s.schema, s.name))
    )


def normalize_relationships(catalog: CatalogObservations) -> tuple[Relationship, ...]:
    """Return the contract Relationships, each with a fan-out estimate."""
    row_counts = {(t.schema, t.name): t.reltuples for t in catalog.tables}
    stats = {(s.schema, s.table, s.column): s for s in catalog.column_stats}
    extended: dict = {}
    for entry in catalog.extended_stats:
        for columns, value in entry.n_distinct.items():
            extended[(entry.schema, entry.table, frozenset(columns))] = value

    return tuple(
        Relationship(
            constraint_name=fk.constraint_name,
            child_schema=fk.child_schema,
            child_table=fk.child_table,
            child_columns=fk.child_columns,
            parent_schema=fk.parent_schema,
            parent_table=fk.parent_table,
            parent_columns=fk.parent_columns,
            on_update=fk.on_update,
            on_delete=fk.on_delete,
            fan_out=estimate_fan_out(fk, row_counts, stats, extended),
        )
        for fk in sorted(
            catalog.foreign_keys,
            key=lambda fk: (fk.child_schema, fk.child_table, fk.constraint_name),
        )
    )


def estimate_fan_out(fk, row_counts, stats, extended) -> FanOut:
    """Estimate children per parent across one foreign key.

    Children per parent is the number of child rows that actually reference a
    parent, divided by how many distinct parents they reference.
    """
    child_rows = row_counts.get((fk.child_schema, fk.child_table), 0.0)
    if len(fk.child_columns) > 1:
        fan_out = composite_fan_out(fk, child_rows, stats, extended)
    else:
        fan_out = single_column_fan_out(fk, child_rows, stats)
    parent_rows = row_counts.get((fk.parent_schema, fk.parent_table), 0.0)
    if fan_out.status != FAN_OUT_ESTIMATED or not parent_rows or fan_out.mean is None:
        return fan_out
    # mean is referencing rows over distinct referenced values, so the
    # referencing count is recoverable from it without a second null rule.
    distinct = resolve_distinct_for(fk, child_rows, stats, extended)
    if not distinct:
        return fan_out
    return dataclasses.replace(fan_out, parent_mean=fan_out.mean * distinct / parent_rows)


def resolve_distinct_for(fk, child_rows, stats, extended) -> float | None:
    """The distinct count estimate_fan_out divided by, for this key."""
    if len(fk.child_columns) > 1:
        key = (fk.child_schema, fk.child_table, frozenset(fk.child_columns))
        return resolve_distinct(extended[key], child_rows) if key in extended else None
    statistic = stats.get((fk.child_schema, fk.child_table, fk.child_columns[0]))
    return resolve_distinct(statistic.n_distinct, child_rows) if statistic else None


def single_column_fan_out(fk, child_rows, stats) -> FanOut:
    statistic = stats.get((fk.child_schema, fk.child_table, fk.child_columns[0]))
    if statistic is None:
        return FanOut(status=FAN_OUT_INSUFFICIENT, basis=BASIS_SINGLE_COLUMN)

    distinct = resolve_distinct(statistic.n_distinct, child_rows)
    if not distinct:
        return FanOut(status=FAN_OUT_INSUFFICIENT, basis=BASIS_SINGLE_COLUMN)

    # A null foreign key references no parent, so those rows are not children to
    # distribute. Counting them would inflate every estimate on a nullable key.
    referencing = child_rows * (1.0 - statistic.null_frac)
    return FanOut(
        status=FAN_OUT_ESTIMATED,
        basis=BASIS_SINGLE_COLUMN,
        mean=referencing / distinct,
        p99=estimate_p99(statistic.most_common_freqs, child_rows, distinct),
    )


def composite_fan_out(fk, child_rows, stats, extended) -> FanOut:
    """Estimate a multi-column key, or decline to.

    The distinct count of a column pair is not the product of the columns'
    distinct counts unless the columns are independent, and foreign-key columns
    almost never are. Multiplying would understate fan-out by orders of
    magnitude and size a migration against a workload that does not exist, so
    this reports insufficient_statistics unless PostgreSQL has extended
    statistics covering exactly this column set. The remedy is in the operator's
    hands -- declare extended statistics on the source, re-analyze, re-run -- and
    is theirs to take, because this tool does not write to the source.
    """
    key = (fk.child_schema, fk.child_table, frozenset(fk.child_columns))
    if key not in extended:
        return FanOut(status=FAN_OUT_INSUFFICIENT, basis=BASIS_COMPOSITE)

    distinct = resolve_distinct(extended[key], child_rows)
    if not distinct:
        return FanOut(status=FAN_OUT_INSUFFICIENT, basis=BASIS_COMPOSITE)

    # A composite key references a parent only when every column is non-null, and
    # PostgreSQL has no joint null fraction. The most-null column is the tightest
    # bound available, so the estimate errs high rather than low.
    null_fracs = [
        stats[(fk.child_schema, fk.child_table, name)].null_frac
        for name in fk.child_columns
        if (fk.child_schema, fk.child_table, name) in stats
    ]
    referencing = child_rows * (1.0 - max(null_fracs, default=0.0))
    return FanOut(
        status=FAN_OUT_ESTIMATED,
        basis=BASIS_EXTENDED_STATISTICS,
        mean=referencing / distinct,
    )


def estimate_p99(most_common_freqs, child_rows, distinct) -> float | None:
    """Estimate children per parent at the 99th percentile of parents.

    Only the most common values are known individually, so this ranks those and
    reads off the percentile. When the MCV list is shorter than the percentile's
    rank -- the usual case, since PostgreSQL keeps at most a few hundred -- every
    parent past the list has no more children than the last MCV, so the last
    MCV's count is returned as an upper bound. Erring high is the right
    direction: an under-reported hot parent is discovered during the migration.
    """
    if not most_common_freqs or not distinct:
        return None
    counts = sorted((freq * child_rows for freq in most_common_freqs), reverse=True)
    rank = max(1, math.ceil((1.0 - FAN_OUT_PERCENTILE) * distinct))
    return counts[rank - 1] if rank <= len(counts) else counts[-1]


def build_profile(
    source: Source,
    catalog: CatalogObservations,
    workload: WorkloadObservations,
) -> Profile:
    """Assemble the normalized contract from everything collected."""
    return Profile(
        source=source,
        tables=normalize_tables(catalog),
        relationships=normalize_relationships(catalog),
        indexes=normalize_indexes(catalog),
        sequences=normalize_sequences(catalog),
        warnings=workload.warnings,
    )


# ---------------------------------------------------------------------------
# Bundle publication
# ---------------------------------------------------------------------------
# The only code in this file that writes to disk. Two properties matter, and
# both are enforced here rather than trusted:
#
#   Only the contract is serialized. Serialization is by allowlist -- a
#   dataclass becomes JSON only if it is named in CONTRACT_TYPES, and every CSV
#   is shaped field by field. The collector records are dataclasses too, so a
#   structural serializer would have written PostgreSQL's own encodings into
#   the bundle; to_jsonable() refuses them by name.
#
#   Publication is all-or-nothing. The archive is built in a temporary file
#   beside the destination, fsynced, and moved into place with os.replace().
#   A crash or an error leaves either the previous bundle or nothing at all --
#   never a truncated archive that looks complete.

BUNDLE_MANIFEST = "manifest.json"
BUNDLE_SCHEMA = "schema.sql"
BUNDLE_SCHEMA_BY_TABLE = "schema_by_table.sql"
BUNDLE_PROFILE = "profile.json"

OBSERVATION_TABLES = "observations/pg_class.csv"
OBSERVATION_COLUMNS = "observations/pg_stats.csv"
OBSERVATION_EXTENDED = "observations/pg_stats_ext.csv"
OBSERVATION_FOREIGN_KEYS = "observations/foreign_keys.csv"
OBSERVATION_INDEXES = "observations/pg_index.csv"
OBSERVATION_SEQUENCES = "observations/pg_sequence.csv"
OBSERVATION_INDEX_ACTIVITY = "observations/pg_stat_indexes.csv"
OBSERVATION_TABLE_ACTIVITY = "observations/pg_stat_tables.csv"
OBSERVATION_STATEMENTS = "observations/pg_stat_statements.csv"

# Every path the bundle may contain, besides the manifest. An entry outside
# this set is rejected rather than written: the bundle's contents are part of
# the contract, and a reviewer should be able to read the whole list here.
BUNDLE_PAYLOAD_PATHS = (
    BUNDLE_PROFILE,
    BUNDLE_SCHEMA,
    BUNDLE_SCHEMA_BY_TABLE,
    OBSERVATION_FOREIGN_KEYS,
    OBSERVATION_TABLES,
    OBSERVATION_COLUMNS,
    OBSERVATION_EXTENDED,
    OBSERVATION_INDEXES,
    OBSERVATION_SEQUENCES,
    OBSERVATION_INDEX_ACTIVITY,
    OBSERVATION_TABLE_ACTIVITY,
    OBSERVATION_STATEMENTS,
)

BUNDLE_ALLOWED_PATHS = frozenset(BUNDLE_PAYLOAD_PATHS)

# The entries that make a bundle worth publishing. The statistics sections are
# allowed to degrade to a warning; these are not -- a bundle missing one of
# them looks complete and is not.
REQUIRED_BUNDLE_PATHS = frozenset(
    {
        BUNDLE_PROFILE,
        BUNDLE_SCHEMA,
        BUNDLE_SCHEMA_BY_TABLE,
        OBSERVATION_TABLES,
        OBSERVATION_COLUMNS,
        OBSERVATION_FOREIGN_KEYS,
        OBSERVATION_INDEXES,
    }
)

# A section is omitted when the collector that feeds it degraded, and the
# manifest warning says why. Omission is keyed off the warning rather than off
# an empty record set so that "the role could not read this view" stays
# distinguishable from "this database has no user tables".
OMITTED_BY_WARNING = {
    OBSERVATION_TABLE_ACTIVITY: ("pg_stat_user_tables_unavailable",),
    OBSERVATION_INDEX_ACTIVITY: ("pg_stat_user_indexes_unavailable",),
    OBSERVATION_STATEMENTS: (
        "pg_stat_statements_missing",
        "pg_stat_statements_unavailable",
    ),
}

# Lowercase, slash-separated, each segment starting with a letter or digit.
# This rejects, by construction: absolute paths, `..` and `.` segments, empty
# segments, backslashes, drive letters, whitespace, control characters, and
# anything non-ASCII. A ZIP extractor honours what the entry name says, so the
# entry name is not allowed to say anything but "a file under here".
SAFE_ENTRY_PATH = re.compile(r"[a-z0-9][a-z0-9_.-]*(?:/[a-z0-9][a-z0-9_.-]*)*\Z")

# Fixed so two runs over the same input produce byte-identical archives, which
# makes a bundle diffable and a hash reproducible. 1980-01-01 is the earliest
# timestamp the ZIP format can represent.
BUNDLE_TIMESTAMP = (1980, 1, 1, 0, 0, 0)

# S_IFREG | 0644, set on every entry. Left to zipfile's default the mode is
# zero, and some extractors then fall back to the umask; set explicitly, no
# entry can carry a symlink, setuid, or executable bit for an extractor to act
# on.
BUNDLE_FILE_MODE = 0o100644
BUNDLE_CREATE_SYSTEM = 3  # Unix, so the mode above is read as a unix mode.

TEMP_SUFFIX = ".zip.tmp"

# Separates the repeated values inside one CSV cell. A statistic value can
# contain anything, including a pipe, so the cell is escaped on the way out and
# a consumer has to unescape before splitting -- see escaped() below.
CELL_SEPARATOR = "|"
CELL_ESCAPE = "\\"

# The dataclasses that may be serialized. Everything else -- including every
# collector record, which carries PostgreSQL's own encodings -- is refused. See
# the section note above.
CONTRACT_TYPES = (
    Column,
    FanOut,
    Index,
    IndexColumn,
    Manifest,
    Observation,
    Profile,
    ProfileWarning,
    Relationship,
    Sequence,
    Source,
    Table,
)


@dataclass(frozen=True)
class BundleEntry:
    """One payload file, fully serialized, before it is written."""

    path: str
    data: bytes
    row_count: int = 0


def require_safe_entry_path(path: str) -> None:
    """Reject any entry name an extractor could resolve outside its target."""
    if not SAFE_ENTRY_PATH.match(path):
        raise BundleError(f"unsafe bundle entry path: {path!r}")


# --- schema regrouping -----------------------------------------------------
# pg_dump writes DDL in phase order: every CREATE TABLE, then every column
# default, then every constraint, then every index, and so on. One table's
# definition therefore lands in six or more places, often hundreds of lines
# apart. schema_by_table.sql is the same dump regrouped so that a table reads
# as one block: a preamble of the objects that are not table-scoped, one
# section per table in foreign-key dependency order, and a trailing section for
# the objects that span tables.
#
# Three properties are deliberate:
#
#   No SQL is rewritten. Every statement is carried across byte for byte, so
#   the regrouped file is a rearrangement of schema.sql and not a second
#   rendering that could quietly disagree with it. schema.sql stays in the
#   bundle unchanged and remains the authority.
#
#   No new reads. This is a pure function of the dump the collector already
#   holds: no query, no catalog relation, no child process.
#
#   Table sections are emitted in foreign-key dependency order, referenced
#   table first, alphabetical tie-break. That is what makes it legal to inline
#   a table's own FK constraints into its section -- the referenced table has
#   already been created at that point -- so the regrouped file still replays.
#   An FK that closes a genuine cycle, or that points at a table outside the
#   dump, cannot be inlined and stays in the trailing section.

SCHEMA_BANNER = re.compile(
    r"^-- Name: (?P<name>.*); Type: (?P<type>[^;]*); "
    r"Schema: (?P<schema>[^;]*); Owner: (?P<owner>.*)$"
)

# The last line pg_dump writes before its own trailer. Everything from the
# comment block around it onwards is copied through untouched.
SCHEMA_DUMP_COMPLETE = "-- PostgreSQL database dump complete"

# pg_dump drops bare session settings between objects. They belong to the file,
# not to the object they happen to follow, so they are pulled off the tail of a
# block and re-emitted once, after the preamble.
SCHEMA_SESSION_SET = re.compile(r"^SET (?:default_tablespace|default_table_access_method) = .*;$")

# An index that backs a replica identity arrives in the same block as the ALTER
# that installs it, and the ALTER is only valid once the index exists. Ranking
# the pair last inside a section keeps them adjacent and keeps the ALTER after
# its index.
SCHEMA_REPLICA_IDENTITY = re.compile(
    r"^ALTER TABLE ONLY .* REPLICA IDENTITY USING INDEX ", re.MULTILINE
)

SCHEMA_FK_REFERENCE = re.compile(
    r"ADD CONSTRAINT [\w\"]+ FOREIGN KEY \([^)]*\) REFERENCES ([\w\"]+)\.([\w\"]+)"
)
SCHEMA_SEQUENCE_OWNED_BY = re.compile(r"ALTER SEQUENCE ([\w.\"]+) OWNED BY ([\w.\"]+)\.[\w\"]+;")
SCHEMA_INDEX_TARGET = re.compile(r"\bON (?:ONLY )?([\w\"]+)\.([\w\"]+)")
SCHEMA_PUBLICATION_TARGET = re.compile(r"ADD TABLE (?:ONLY )?([\w\"]+)\.([\w\"]+)")

# Object types that are never table-scoped.
SCHEMA_PREAMBLE_TYPES = frozenset(
    {
        "SCHEMA",
        "EXTENSION",
        "TYPE",
        "DOMAIN",
        "FUNCTION",
        "PROCEDURE",
        "AGGREGATE",
        "PUBLICATION",
    }
)

# Object types that have to wait until every table exists. FK CONSTRAINT is
# deliberately absent: FKs are inlined into the section of the table that owns
# them, which the dependency order makes safe.
SCHEMA_TRAILING_TYPES = frozenset({"TRIGGER", "VIEW", "MATERIALIZED VIEW", "EVENT TRIGGER"})

# Order of object types inside one table's section. Lower emits first.
SCHEMA_TABLE_ORDER = {
    "TABLE": 0,
    "SEQUENCE": 1,
    "SEQUENCE OWNED BY": 2,
    "DEFAULT": 3,
    "CONSTRAINT": 4,
    "INDEX": 5,
    "FK CONSTRAINT": 6,
    "COMMENT": 7,
}
SCHEMA_REPLICA_IDENTITY_RANK = 8
SCHEMA_OTHER_RANK = 9

SCHEMA_SECTION_RULE = "=" * 20


@dataclass(frozen=True)
class SchemaBlock:
    """One pg_dump object block: its `-- Name:` banner and the SQL beneath it."""

    name: str
    type: str
    schema: str
    lines: tuple[str, ...]
    index: int

    @property
    def body(self) -> str:
        return "\n".join(self.lines)


@dataclass(frozen=True)
class SchemaDump:
    """A parsed pg_dump file, still holding every original line."""

    preamble: tuple[str, ...]
    blocks: tuple[SchemaBlock, ...]
    session_sets: tuple[str, ...]
    footer: tuple[str, ...]


def qualified(schema: str, name: str) -> str:
    return f"{schema}.{name}"


def split_session_sets(lines: tuple[str, ...]) -> tuple[tuple[str, ...], tuple[str, ...]]:
    """Split the bare session settings off the tail of a block."""
    end = len(lines)
    position = end - 1
    while position >= 0:
        stripped = lines[position].strip()
        if stripped == "":
            position -= 1
            continue
        if SCHEMA_SESSION_SET.match(stripped):
            end = position
            position -= 1
            continue
        break
    pulled = tuple(line for line in lines[end:] if line.strip())
    return lines[:end], pulled


def parse_schema_dump(text: str) -> SchemaDump | None:
    """Split a pg_dump file into preamble, object blocks, and trailer.

    Returns None when the text carries no `-- Name:` banners at all -- an empty
    dump, or output from something that is not pg_dump. There is nothing to
    regroup in that case and inventing a structure would be worse than saying
    so; the caller passes the text through unchanged.
    """
    lines = text.split("\n")

    starts = [
        position
        for position in range(len(lines) - 2)
        if lines[position] == "--"
        and lines[position + 2] == "--"
        and SCHEMA_BANNER.match(lines[position + 1])
    ]
    if not starts:
        return None

    footer_start = len(lines)
    for position in range(len(lines) - 1, -1, -1):
        if lines[position] == SCHEMA_DUMP_COMPLETE:
            footer_start = position - 1  # the "--" that opens the trailer
            break

    blocks = []
    session_sets: list[str] = []
    bounds = starts + [footer_start]
    for ordinal, start in enumerate(starts):
        match = SCHEMA_BANNER.match(lines[start + 1])
        if match is None:  # unreachable: the same pattern selected this start
            continue
        body, pulled = split_session_sets(tuple(lines[start : bounds[ordinal + 1]]))
        session_sets.extend(pulled)
        blocks.append(
            SchemaBlock(
                name=match.group("name"),
                type=match.group("type"),
                schema=match.group("schema"),
                lines=body,
                index=ordinal,
            )
        )

    return SchemaDump(
        preamble=tuple(lines[: starts[0]]),
        blocks=tuple(blocks),
        session_sets=tuple(session_sets),
        footer=tuple(lines[footer_start:]),
    )


def sequence_owners(blocks) -> dict[str, str]:
    """Map a sequence's qualified name to the table that owns it."""
    owners = {}
    for block in blocks:
        if block.type != "SEQUENCE OWNED BY":
            continue
        match = SCHEMA_SEQUENCE_OWNED_BY.search(block.body)
        if match:
            owners[match.group(1)] = match.group(2)
    return owners


def block_target(block: SchemaBlock, owners: dict[str, str]) -> str | None:
    """The qualified table a block belongs to, or None if it is not table-scoped."""
    kind = block.type
    if kind == "TABLE":
        return qualified(block.schema, block.name)
    if kind == "COMMENT":
        obj = block.name.split(" ", 1)[1]
        if block.name.startswith("COLUMN "):
            obj = obj.rsplit(".", 1)[0]
        return qualified(block.schema, obj)
    if kind in ("SEQUENCE", "SEQUENCE OWNED BY"):
        return owners.get(qualified(block.schema, block.name))
    if kind in ("DEFAULT", "CONSTRAINT", "FK CONSTRAINT", "ACL"):
        return qualified(block.schema, block.name.split(" ")[0])
    if kind == "INDEX":
        match = SCHEMA_INDEX_TARGET.search(block.body)
        return qualified(match.group(1), match.group(2)) if match else None
    if kind == "PUBLICATION TABLE":
        match = SCHEMA_PUBLICATION_TARGET.search(block.body)
        return qualified(match.group(1), match.group(2)) if match else None
    return None


def attribute_schema_blocks(blocks):
    """Sort every block into the preamble, a table, or the trailing section.

    A block whose owning table cannot be identified goes to the trailing
    section rather than to a guess. The trailing section replays after every
    table exists, so an unattributed block is still in a position where it can
    run; a wrong attribution would not be.
    """
    owners = sequence_owners(blocks)
    known = {qualified(block.schema, block.name) for block in blocks if block.type == "TABLE"}

    preamble: list[SchemaBlock] = []
    tables: dict[str, list[SchemaBlock]] = {name: [] for name in known}
    trailing: list[SchemaBlock] = []

    for block in blocks:
        if block.type in SCHEMA_PREAMBLE_TYPES:
            preamble.append(block)
            continue
        if block.type == "COMMENT" and not block.name.startswith(("TABLE ", "COLUMN ")):
            preamble.append(block)  # COMMENT ON EXTENSION, SCHEMA, FUNCTION, ...
            continue
        if block.type in SCHEMA_TRAILING_TYPES:
            trailing.append(block)
            continue

        target = block_target(block, owners)
        if target is None or target not in known:
            trailing.append(block)
        else:
            tables[target].append(block)

    return preamble, tables, trailing


def foreign_key_edges(tables):
    """Return (edges, unresolved) over the FK blocks inlined into each table.

    A self-reference is not an edge: the table exists by the time its own FK
    runs. A reference to a table outside the dump cannot be ordered against, so
    it is reported unresolved and its block is evicted to the trailing section.
    """
    edges: dict[str, list[tuple[str, SchemaBlock]]] = {}
    unresolved = []
    for owner, blocks in tables.items():
        for block in blocks:
            if block.type != "FK CONSTRAINT":
                continue
            match = SCHEMA_FK_REFERENCE.search(block.body)
            if not match:
                unresolved.append(block)
                continue
            referenced = qualified(match.group(1), match.group(2))
            if referenced == owner:
                continue
            if referenced not in tables:
                unresolved.append(block)
                continue
            edges.setdefault(owner, []).append((referenced, block))
    return edges, unresolved


def topological_order(names, edges):
    """Kahn's algorithm over the FK edges, alphabetical tie-break.

    Returns (order, cut) where `cut` holds the FK blocks whose edge had to be
    broken to get past a genuine cycle. Those cannot be inlined.

    One table is emitted per round rather than a whole ready layer, so the
    alphabetical tie-break orders the file as a whole and not just within a
    layer. That is what makes the output stable across runs.
    """
    dependencies = {name: set() for name in names}
    for owner, references in edges.items():
        for referenced, _block in references:
            dependencies[owner].add(referenced)

    order = []
    cut = []
    emitted: set[str] = set()
    remaining = set(names)
    while remaining:
        ready = sorted(name for name in remaining if dependencies[name] <= emitted)
        if not ready:
            # A genuine cycle. Cut the unsatisfied edges of the alphabetically
            # first table still waiting, so the resolution is deterministic.
            victim = sorted(remaining)[0]
            cut.extend(
                block for referenced, block in edges.get(victim, []) if referenced not in emitted
            )
            dependencies[victim] &= emitted
            ready = [victim]
        chosen = ready[0]
        order.append(chosen)
        emitted.add(chosen)
        remaining.discard(chosen)
    return order, cut


def table_block_order(block: SchemaBlock) -> tuple[int, int]:
    """Sort key inside one table's section: rank first, dump order within a rank."""
    if block.type == "INDEX" and SCHEMA_REPLICA_IDENTITY.search(block.body):
        rank = SCHEMA_REPLICA_IDENTITY_RANK
    else:
        rank = SCHEMA_TABLE_ORDER.get(block.type, SCHEMA_OTHER_RANK)
    return (rank, block.index)


def section_banner(title: str) -> list[str]:
    return ["--", f"-- {SCHEMA_SECTION_RULE} {title} {SCHEMA_SECTION_RULE}", "--", ""]


def render_schema_by_table(schema_sql: str) -> str:
    """Regroup a pg_dump file so each table reads as one contiguous section.

    Pure: no query, no child process, no SQL rewritten. See the section note
    above for the three properties this guarantees.
    """
    dump = parse_schema_dump(schema_sql)
    if dump is None:
        return schema_sql

    preamble, tables, trailing = attribute_schema_blocks(dump.blocks)
    edges, unresolved = foreign_key_edges(tables)
    order, cut = topological_order(set(tables), edges)

    evicted = {id(block) for block in unresolved} | {id(block) for block in cut}
    if evicted:
        for name, blocks in tables.items():
            tables[name] = [block for block in blocks if id(block) not in evicted]
            trailing.extend(block for block in blocks if id(block) in evicted)
    trailing.sort(key=lambda block: block.index)

    out: list[str] = []

    def emit(lines) -> None:
        kept = list(lines)
        while kept and not kept[-1].strip():
            kept.pop()
        out.extend(kept)
        out.extend(("", ""))

    emit(dump.preamble)

    out.extend(section_banner("SECTION: PREAMBLE (non-table-scoped objects)"))
    for block in preamble:
        emit(block.lines)
    if dump.session_sets:
        emit(dump.session_sets)

    for name in order:
        out.extend(section_banner(f"TABLE: {name}"))
        for block in sorted(tables[name], key=table_block_order):
            emit(block.lines)

    if trailing:
        out.extend(section_banner("SECTION: CROSS-TABLE OBJECTS (FKs, triggers, views, other)"))
        for block in trailing:
            emit(block.lines)

    while out and not out[-1].strip():
        out.pop()
    out.append("")
    out.extend(dump.footer)
    return "\n".join(out)


# --- serialization ---------------------------------------------------------


def to_jsonable(value):
    """Convert a contract record to JSON-native types, refusing anything else.

    Deliberately not dataclasses.asdict(): that walks any dataclass, and the
    records holding raw values are dataclasses. Membership in CONTRACT_TYPES is
    the check, so adding a serializable record is a visible edit here.
    """
    if value is None or isinstance(value, (bool, int, float, str)):
        return value
    if isinstance(value, CONTRACT_TYPES):
        return {field.name: to_jsonable(getattr(value, field.name)) for field in fields(value)}
    if isinstance(value, (tuple, list)):
        return [to_jsonable(item) for item in value]
    raise BundleError(
        f"refusing to serialize {type(value).__name__}: "
        "only the contract types are written to the bundle"
    )


def json_bytes(record) -> bytes:
    """Serialize a contract record. allow_nan is off: NaN is not JSON."""
    text = json.dumps(to_jsonable(record), indent=2, ensure_ascii=False, allow_nan=False)
    return (text + "\n").encode("utf-8")


def cell(value) -> str:
    """Render one CSV field. None is an absent measurement, not the string None."""
    if value is None:
        return ""
    if isinstance(value, bool):
        return "true" if value else "false"
    return str(value)


def escaped(value) -> str:
    """Escape one repeated value so a reader can split the cell back apart.

    Statistic values are published as the source holds them, so a value may
    contain the separator, or the escape character itself. Both are
    backslash-escaped, which keeps the join reversible; without it a single
    value containing a pipe would silently read back as two values and shift
    every frequency in the parallel list by one.
    """
    text = cell(value)
    return text.replace(CELL_ESCAPE, CELL_ESCAPE * 2).replace(
        CELL_SEPARATOR, CELL_ESCAPE + CELL_SEPARATOR
    )


def joined(values) -> str:
    return CELL_SEPARATOR.join(escaped(value) for value in values)


def csv_entry(path: str, header, rows) -> BundleEntry:
    """Shape one observation CSV. row_count excludes the header."""
    buffer = io.StringIO()
    writer = csv.writer(buffer, lineterminator="\n")
    writer.writerow(header)
    count = 0
    for row in rows:
        writer.writerow([cell(value) for value in row])
        count += 1
    return BundleEntry(path=path, data=buffer.getvalue().encode("utf-8"), row_count=count)


# --- observation shaping ---------------------------------------------------


def observation_tables(profile: Profile) -> BundleEntry:
    return csv_entry(
        OBSERVATION_TABLES,
        ("schema", "table", "row_count_estimate", "size_bytes", "page_count", "has_toast",
         "column_count", "provenance"),
        (
            (table.schema, table.name, table.row_count_estimate, table.size_bytes,
             table.page_count, table.has_toast, len(table.columns), table.provenance)
            for table in profile.tables
        ),
    )


def observation_columns(profile: Profile) -> BundleEntry:
    return csv_entry(
        OBSERVATION_COLUMNS,
        ("schema", "table", "column", "ordinal", "data_type", "is_nullable", "is_supported",
         "null_fraction", "avg_width_bytes", "distinct_estimate", "most_common_values",
         "most_common_freqs", "histogram_bounds", "correlation", "collation",
         "default_expression", "identity", "statistics_target", "provenance"),
        (
            (column.schema, column.table, column.name, column.ordinal, column.data_type,
             column.is_nullable, column.is_supported, column.null_fraction,
             column.avg_width_bytes, column.distinct_estimate,
             joined(column.most_common_values), joined(column.most_common_freqs),
             joined(column.histogram_bounds), column.correlation, column.collation,
             column.default_expression, column.identity, column.statistics_target,
             column.provenance)
            for table in profile.tables
            for column in table.columns
        ),
    )


def observation_extended_stats(catalog: CatalogObservations) -> BundleEntry:
    """One row per column combination the source has a distinct estimate for.

    The most-common combinations are attached to every row of a statistics
    object rather than to one of them: they describe the object as a whole, over
    all its declared columns, not the particular column subset an n-distinct
    estimate covers.
    """
    return csv_entry(
        OBSERVATION_EXTENDED,
        ("schema", "table", "statistics_name", "declared_columns", "combination",
         "distinct_estimate", "most_common_values", "most_common_freqs",
         "most_common_base_freqs"),
        (
            (statistic.schema, statistic.table, statistic.name, joined(statistic.columns),
             joined(combination), estimate, joined(statistic.most_common_vals),
             joined(statistic.most_common_freqs), joined(statistic.most_common_base_freqs))
            for statistic in catalog.extended_stats
            for combination, estimate in sorted(statistic.n_distinct.items())
        ),
    )


def observation_indexes(profile: Profile) -> BundleEntry:
    """One row per index key position, in declared order.

    Flattened rather than one row per index: the ordering is the payload, and a
    pipe-joined column list would have to be unpacked in parallel with three
    more joined lists to be read at all.
    """
    return csv_entry(
        OBSERVATION_INDEXES,
        ("schema", "table", "index", "position", "column", "is_key", "descending",
         "nulls_first", "operator_class", "collation", "is_unique", "is_primary",
         "is_valid", "is_clustered", "is_partial", "has_expressions"),
        (
            (index.schema, index.table, index.name, key.position, key.name, key.is_key,
             key.descending, key.nulls_first, key.operator_class, key.collation,
             index.is_unique, index.is_primary, index.is_valid, index.is_clustered,
             index.is_partial, index.has_expressions)
            for index in profile.indexes
            for key in index.columns
        ),
    )


def observation_sequences(profile: Profile) -> BundleEntry:
    return csv_entry(
        OBSERVATION_SEQUENCES,
        ("schema", "sequence", "start", "increment", "minimum", "maximum", "cache", "cycles"),
        (
            (sequence.schema, sequence.name, sequence.start, sequence.increment,
             sequence.minimum, sequence.maximum, sequence.cache, sequence.cycles)
            for sequence in profile.sequences
        ),
    )


def observation_foreign_keys(profile: Profile) -> BundleEntry:
    return csv_entry(
        OBSERVATION_FOREIGN_KEYS,
        ("constraint_name", "child_schema", "child_table", "child_columns", "parent_schema",
         "parent_table", "parent_columns", "on_update", "on_delete", "fan_out_status",
         "fan_out_basis", "fan_out_mean", "fan_out_p99"),
        (
            (rel.constraint_name, rel.child_schema, rel.child_table, joined(rel.child_columns),
             rel.parent_schema, rel.parent_table, joined(rel.parent_columns),
             rel.on_update, rel.on_delete,
             rel.fan_out.status if rel.fan_out else None,
             rel.fan_out.basis if rel.fan_out else None,
             rel.fan_out.mean if rel.fan_out else None,
             rel.fan_out.p99 if rel.fan_out else None)
            for rel in profile.relationships
        ),
    )


def observation_table_activity(workload: WorkloadObservations) -> BundleEntry:
    return csv_entry(
        OBSERVATION_TABLE_ACTIVITY,
        tuple(field.name for field in fields(TableActivity)),
        (
            tuple(getattr(activity, field.name) for field in fields(TableActivity))
            for activity in workload.table_activity
        ),
    )


def observation_index_activity(
    workload: WorkloadObservations, catalog: CatalogObservations
) -> BundleEntry:
    """Index usage, joined with the catalog for uniqueness.

    idx_scan == 0 marks an index as a drop candidate, but whether it can be
    dropped depends on whether it backs a constraint, and only the catalog
    knows that. Both facts are already collected; separating them across two
    files would make every reader join them again.
    """
    described = {(index.schema, index.table, index.name): index for index in catalog.indexes}
    rows = []
    for activity in workload.index_activity:
        index = described.get((activity.schema, activity.table, activity.index))
        rows.append(
            (activity.schema, activity.table, activity.index, activity.idx_scan,
             activity.idx_tup_read, activity.idx_tup_fetch, activity.size_bytes,
             index.is_unique if index else None,
             index.is_primary if index else None)
        )
    return csv_entry(
        OBSERVATION_INDEX_ACTIVITY,
        ("schema", "table", "index", "idx_scan", "idx_tup_read", "idx_tup_fetch", "size_bytes",
         "is_unique", "is_primary"),
        rows,
    )


def observation_statements(workload: WorkloadObservations) -> BundleEntry:
    """Statement counters, with the statement text as pg_stat_statements holds it.

    pg_stat_statements normalizes literals to $1 placeholders for ordinary DML,
    so most of this text is already parameterized. It is not universal: utility
    statements are stored verbatim, constants the parser folded are gone before
    normalization sees them, and text longer than track_activity_query_size is
    truncated. Assume a literal can appear here.
    """
    return csv_entry(
        OBSERVATION_STATEMENTS,
        ("queryid", "query_text", "calls", "rows", "total_exec_time", "mean_exec_time",
         "stddev_exec_time", "shared_blks_hit", "shared_blks_read", "shared_blks_dirtied",
         "shared_blks_written", "temp_blks_read", "temp_blks_written"),
        (
            (statement.queryid, statement.query_text,
             statement.calls, statement.rows, statement.total_exec_time,
             statement.mean_exec_time, statement.stddev_exec_time, statement.shared_blks_hit,
             statement.shared_blks_read, statement.shared_blks_dirtied,
             statement.shared_blks_written, statement.temp_blks_read,
             statement.temp_blks_written)
            for statement in workload.statements
        ),
    )


def build_payloads(
    profile: Profile,
    catalog: CatalogObservations,
    workload: WorkloadObservations,
    schema_sql: str,
) -> tuple[BundleEntry, ...]:
    """Serialize everything collected, dropping the sections that degraded."""
    by_table = render_schema_by_table(schema_sql)
    entries = [
        BundleEntry(BUNDLE_SCHEMA, schema_sql.encode("utf-8"), schema_sql.count("\n")),
        BundleEntry(BUNDLE_SCHEMA_BY_TABLE, by_table.encode("utf-8"), by_table.count("\n")),
        BundleEntry(BUNDLE_PROFILE, json_bytes(profile), len(profile.tables)),
        observation_tables(profile),
        observation_columns(profile),
        observation_extended_stats(catalog),
        observation_foreign_keys(profile),
        observation_indexes(profile),
        observation_sequences(profile),
        observation_table_activity(workload),
        observation_index_activity(workload, catalog),
        observation_statements(workload),
    ]
    reported = {warning.code for warning in workload.warnings}
    kept = [
        entry
        for entry in entries
        if not reported.intersection(OMITTED_BY_WARNING.get(entry.path, ()))
    ]
    return tuple(sorted(kept, key=lambda entry: entry.path))


# --- manifest --------------------------------------------------------------


def utc_now() -> str:
    """Now, as RFC 3339 in UTC. Whole seconds: nothing here needs finer."""
    stamp = datetime.datetime.now(datetime.timezone.utc).replace(microsecond=0)
    return stamp.isoformat().replace("+00:00", "Z")


def describe_payloads(payloads) -> tuple[Observation, ...]:
    """Hash the uncompressed payload bytes -- what a reader gets after extraction."""
    return tuple(
        Observation(
            path=entry.path,
            sha256=hashlib.sha256(entry.data).hexdigest(),
            row_count=entry.row_count,
        )
        for entry in sorted(payloads, key=lambda entry: entry.path)
    )


def build_manifest(
    source: Source,
    schema_fingerprint: str,
    payloads,
    warnings=(),
    stats_reset: str | None = None,
    created_at: str | None = None,
) -> Manifest:
    return Manifest(
        tool=PROG,
        tool_version=VERSION,
        contract_version=CONTRACT_VERSION,
        created_at=created_at or utc_now(),
        source=source,
        schema_fingerprint=schema_fingerprint,
        payloads=describe_payloads(payloads),
        warnings=tuple(warnings),
        stats_reset=stats_reset,
    )


# --- publication -----------------------------------------------------------


def validate_payloads(payloads, manifest: Manifest) -> tuple[BundleEntry, ...]:
    """Check every rule the archive must satisfy before a byte is written."""
    entries = tuple(sorted(payloads, key=lambda entry: entry.path))
    seen: set[str] = set()
    for entry in entries:
        require_safe_entry_path(entry.path)
        if entry.path == BUNDLE_MANIFEST:
            raise BundleError(
                "manifest.json is written by write_bundle, not supplied as a payload"
            )
        if entry.path not in BUNDLE_ALLOWED_PATHS:
            raise BundleError(f"unexpected bundle entry: {entry.path!r}")
        if entry.path in seen:
            raise BundleError(f"duplicate bundle entry: {entry.path!r}")
        seen.add(entry.path)

    described = {observation.path: observation for observation in manifest.payloads}
    if set(described) != seen:
        raise BundleError("the manifest does not describe exactly the payloads being written")
    for entry in entries:
        if described[entry.path].sha256 != hashlib.sha256(entry.data).hexdigest():
            raise BundleError(f"manifest hash does not match payload {entry.path!r}")
    return entries


def require_publishable_destination(destination: Path) -> None:
    """Refuse to publish anywhere os.replace would surprise the operator."""
    if destination.is_symlink():
        raise BundleError(f"refusing to publish through a symlink: {destination}")
    if destination.exists() and not destination.is_file():
        raise BundleError(f"destination exists and is not a regular file: {destination}")


def write_entry(archive: zipfile.ZipFile, path: str, data: bytes) -> None:
    info = zipfile.ZipInfo(filename=path, date_time=BUNDLE_TIMESTAMP)
    info.compress_type = zipfile.ZIP_DEFLATED
    info.create_system = BUNDLE_CREATE_SYSTEM
    info.external_attr = BUNDLE_FILE_MODE << 16
    archive.writestr(info, data)


def sync_directory(path: Path) -> None:
    """Flush the rename itself, so a crash cannot lose a bundle we reported.

    Best effort: not every platform or filesystem allows opening a directory,
    and failing to publish because the durability flush failed would be worse
    than the durability gap.
    """
    try:
        handle = os.open(str(path), os.O_RDONLY)
    except OSError:
        return
    try:
        os.fsync(handle)
    except OSError:
        pass
    finally:
        os.close(handle)


def write_bundle(destination, payloads, manifest: Manifest) -> Path:
    """Publish the bundle atomically. Returns the destination.

    The manifest is serialized and stored last, after the payloads it hashes.
    Nothing appears at the destination until the whole archive is on disk and
    fsynced; any failure removes the temporary file and leaves whatever was
    there before untouched.
    """
    entries = validate_payloads(payloads, manifest)
    destination = Path(destination)
    require_publishable_destination(destination)

    parent = destination.parent if str(destination.parent) else Path(".")
    parent.mkdir(parents=True, exist_ok=True)
    # delete=False because the file is closed before os.replace moves it; the
    # except below is what removes it if anything goes wrong. A unique name
    # rather than a fixed one so two concurrent runs cannot clobber each other.
    handle = tempfile.NamedTemporaryFile(
        dir=str(parent), prefix=destination.name + ".", suffix=TEMP_SUFFIX, delete=False
    )
    temporary = Path(handle.name)
    try:
        with handle:
            with zipfile.ZipFile(handle, "w", zipfile.ZIP_DEFLATED) as archive:
                for entry in entries:
                    write_entry(archive, entry.path, entry.data)
                write_entry(archive, BUNDLE_MANIFEST, json_bytes(manifest))
            handle.flush()
            os.fsync(handle.fileno())
        os.replace(str(temporary), str(destination))
    except BaseException:
        # Including KeyboardInterrupt: a half-written archive beside the
        # destination is litter that looks like a bundle.
        try:
            temporary.unlink()
        except OSError:
            pass
        raise

    sync_directory(parent)
    return destination


# collector: exclude-begin
# ---------------------------------------------------------------------------
# Kit generation
# ---------------------------------------------------------------------------
# Turns a published bundle into a dbworkload generation kit. This is an offline
# transform -- bundle in, files out -- and three properties keep it that way:
#
#   It opens no connection and starts no child process. The collector owns the
#   single subprocess call site that audit_subprocess_usage() permits, and this
#   section must not spend a second one. A kit is built from profile.json and
#   nothing else.
#
#   It carries no knowledge of any particular source. Every schema, table and
#   column name in an emitted kit is read out of the bundle at run time. A name
#   belonging to one database hard-coded here would be a bug in this section.
#
#   What it cannot derive, it marks. Column-at-a-time shape follows from the
#   statistics; keys that have to agree across tables, which most-common values
#   are a closed vocabulary rather than identifiers, and what the workload does
#   do not. Those are emitted as stubs that say so, never as a plausible guess.
#
# The EMIT_* constants below are the files a kit is made of. They are artifacts
# this tool *writes*, not statements it *issues*: the forbidden-token rule
# governs SQL_* constants, and a target-side script legitimately refreshes the
# planner statistics of the reproduction database it just loaded. They are still
# audited for credentials -- see check_safety().

KIT_YAML = "{schema}.yaml"
KIT_GEN_YAML = "gen_yaml.py"
KIT_KEYS = "keys.py"
KIT_DISTRIBUTIONS = "distributions.py"
KIT_WORKLOAD = "workload.py"
KIT_GEN_IMPORT = "gen_import.py"
KIT_REPRODUCE = "reproduce.sh"
KIT_SCHEMA_SQL = "schema.crdb.sql"
KIT_MANIFEST = "kit.json"
KIT_README = "README.md"

# The two files a kit cannot derive. Everything else is output and is refreshed
# on every run; these hold the work that statistics cannot supply.
KIT_STUBS = (KIT_KEYS, KIT_WORKLOAD)

# Default generation processes. dbworkload derives one sub-seed per process
# from the yaml seed, so this number is part of the data definition and not a
# performance knob: the same yaml generated with a different -x is different
# data, and any key design that correlates tables is keyed on it.
DEFAULT_PROCS = 8

# Widths for a string column whose type carries no declared length.
DEFAULT_STRING_MAX = 64

# Elements to put in a generated array. Nothing in the statistics records how
# long a source array was -- pg_stats describes the array value as a whole, not
# its contents -- so this is a stated assumption rather than a derivation, and
# the kit README flags every array column for review.
DEFAULT_ARRAY_ELEMENTS = 3

# Generators that accept an `array` argument. Json does not, so an array of
# json has no faithful generator and falls back to a flagged placeholder.
ARRAY_CAPABLE = frozenset(
    {"string", "integer", "float", "choice", "timestamp", "date", "uuid", "bool", "bytes"}
)

# A placeholder marker that is substituted into the EMIT_* templates. Chosen so
# it cannot collide with shell, Python or YAML syntax in the templates.
_SLOT = re.compile(r"@@([A-Z_]+)@@")


def _fill(template: str, **values: str) -> str:
    """Substitute @@NAME@@ slots. Unknown slots are an error, not a silent gap."""

    def replace(match: re.Match[str]) -> str:
        name = match.group(1)
        if name not in values:
            raise BundleError(f"kit template references unknown slot {name}")
        return values[name]

    return _SLOT.sub(replace, template)


# ----------------------------------------------------------------- reading ---


# The macOS compressor stores resource forks in a parallel tree beside the real
# entries. It is not part of the bundle and must not be read as one.
ZIP_RESOURCE_FORK_PREFIX = "__MACOSX/"


def _zip_root(archive: zipfile.ZipFile) -> str:
    """Return the prefix the bundle's payloads sit under inside an archive.

    A bundle this tool publishes stores its payloads at the archive root. A
    bundle that has been extracted and re-zipped usually carries the directory
    name as a prefix instead -- both `zip -r b.zip bundle/` and the macOS Finder
    produce that layout, and a bundle emailed between two people has very often
    made that round trip. Reading only the root would reject those with a
    complaint about a missing manifest, which points at the wrong problem
    entirely.

    A single candidate is used. Two are refused rather than guessed between: an
    archive holding two bundles is a question about which one was meant, and
    picking the alphabetically first would answer it silently.
    """
    names = [n for n in archive.namelist() if not n.startswith(ZIP_RESOURCE_FORK_PREFIX)]
    if BUNDLE_MANIFEST in names:
        return ""

    suffix = "/" + BUNDLE_MANIFEST
    roots = sorted({n[: -len(BUNDLE_MANIFEST)] for n in names if n.endswith(suffix)})
    if len(roots) == 1:
        return roots[0]
    if len(roots) > 1:
        raise BundleError(
            "archive holds more than one bundle ("
            + ", ".join(r.rstrip("/") for r in roots)
            + "); extract the one you want and point --bundle at it"
        )
    # No manifest anywhere. Reported by the caller against the root, so the
    # message names the file rather than the layout.
    return ""


def _bundle_entry(path: Path, name: str) -> bytes:
    """Read one payload from a bundle that is either a directory or a .zip."""
    if path.is_dir():
        entry = path / name
        if not entry.is_file():
            raise BundleError(f"bundle is missing {name}")
        return entry.read_bytes()

    if not path.is_file():
        raise BundleError(f"no bundle at {path}")
    try:
        with zipfile.ZipFile(path) as archive:
            return archive.read(_zip_root(archive) + name)
    except KeyError:
        raise BundleError(f"bundle is missing {name}") from None
    except zipfile.BadZipFile as error:
        raise BundleError(f"{path} is not a readable bundle: {error}") from None


def read_bundle_profile(path: Path) -> dict:
    """Return profile.json from a bundle, after verifying it against the manifest.

    The manifest records a SHA-256 of every payload precisely so a recipient can
    check a bundle without trusting the transport, and a kit built from a
    corrupted profile would be wrong in ways that only surface as a failed load
    hours later. Checking here costs one hash of one file.

    Only profile.json is read. It is the versioned contract; observations/*.csv
    is the raw material it was normalized from, and reading both would mean two
    sources of truth for the same numbers.
    """
    manifest = json.loads(_bundle_entry(path, BUNDLE_MANIFEST))
    raw = _bundle_entry(path, BUNDLE_PROFILE)

    for entry in manifest.get("payloads", ()):
        if entry.get("path") == BUNDLE_PROFILE:
            actual = hashlib.sha256(raw).hexdigest()
            if actual != entry.get("sha256"):
                raise BundleError(
                    f"{BUNDLE_PROFILE} does not match its manifest checksum; "
                    "the bundle is corrupt or was modified after publication"
                )
            break

    profile = json.loads(raw)
    found = str(profile.get("contract_version", ""))
    if found.split(".")[0] != CONTRACT_VERSION.split(".")[0]:
        raise BundleError(
            f"bundle declares profile contract {found}, and this release reads "
            f"{CONTRACT_VERSION}; field names and semantics differ between majors, "
            "so generating from it would produce confidently wrong output"
        )
    return profile


def read_bundle_statements(path: Path) -> list:
    """Return the statement counters a bundle carries, or [] if it has none.

    The one place generate reads past profile.json. The statement text exists
    only in observations/pg_stat_statements.csv -- the contract normalizes the
    catalog, not the workload -- and the draft workload has nothing else to be
    transcribed from. It is verified against the manifest exactly as the profile
    is, and a bundle collected without pg_stat_statements simply has no entry.
    """
    manifest = json.loads(_bundle_entry(path, BUNDLE_MANIFEST))
    listed = [
        entry for entry in manifest.get("payloads", ())
        if entry.get("path") == OBSERVATION_STATEMENTS
    ]
    if not listed:
        return []
    raw = _bundle_entry(path, OBSERVATION_STATEMENTS)
    if hashlib.sha256(raw).hexdigest() != listed[0].get("sha256"):
        raise BundleError(
            f"{OBSERVATION_STATEMENTS} does not match its manifest checksum; "
            "the bundle is corrupt or was modified after publication"
        )
    rows = []
    for row in csv.DictReader(io.StringIO(raw.decode("utf-8"))):
        try:
            calls = int(float(row.get("calls") or 0))
            total = float(row.get("total_exec_time") or 0.0)
        except ValueError:
            continue
        rows.append({"query_text": row.get("query_text") or "", "calls": calls,
                     "total_exec_time": total})
    return rows


def target_dsn(url: str) -> tuple[str, bool]:
    """Validate a target URL and strip anything secret from it.

    Returns (url safe to write down, whether credentials were removed).

    The source URL is parsed into libpq environment variables and never touches
    a command line. A target URL has a different hazard: it is written into
    reproduce.sh, and a kit gets copied, archived and handed to other people. So
    the userinfo comes off here rather than being trusted not to matter, and the
    identity is supplied at run time by PGUSER and PGPASSWORD -- which is the
    pattern the generated driver already documents.

    Raises ConfigError. No message quotes any part of the URL.
    """
    try:
        parts = urllib.parse.urlsplit(url)
    except ValueError:
        raise ConfigError("the target URL could not be parsed") from None

    if parts.scheme not in POSTGRES_URL_SCHEMES:
        raise ConfigError(
            "the target URL must begin with postgres:// or postgresql://"
        ) from None

    try:
        host, port = parts.hostname, parts.port
    except ValueError:
        raise ConfigError("the target URL has an invalid port") from None
    if not host:
        raise ConfigError("the target URL names no host") from None

    had_credentials = bool(parts.username or parts.password)
    netloc = f"[{host}]" if ":" in host else host
    if port:
        netloc = f"{netloc}:{port}"
    return urllib.parse.urlunsplit((parts.scheme, netloc, parts.path, parts.query, "")), (
        had_credentials
    )


# -------------------------------------------------------------- derivation ---

_VARCHAR_LENGTH = re.compile(r"\((\d+)(?:\s*,\s*(\d+))?\)")
_DATE_PREFIX = re.compile(r"\d{4}-\d{2}-\d{2}")


def _stable_seed(column: dict) -> int:
    """A seed that is a pure function of the column's identity.

    Deterministic so two runs over one bundle agree, and derived from the name
    rather than a running counter so inserting a column upstream does not
    renumber every column after it.
    """
    key = "{}.{}.{}".format(column.get("schema", ""), column.get("table", ""), column["name"])
    return int.from_bytes(hashlib.blake2b(key.encode(), digest_size=4).digest(), "big") % (2**31)


def _declared_size(data_type: str) -> tuple[int | None, int | None]:
    match = _VARCHAR_LENGTH.search(data_type)
    if not match:
        return None, None
    first = int(match.group(1))
    second = int(match.group(2)) if match.group(2) else None
    return first, second


def _span(column: dict) -> tuple[str, str] | None:
    bounds = column.get("histogram_bounds") or ()
    if len(bounds) < 2:
        return None
    return str(bounds[0]), str(bounds[-1])


def _as_date(value: str) -> str | None:
    match = _DATE_PREFIX.search(value)
    return match.group(0) if match else None


def choice_weights(freqs, population_size: int, null_pct: float = 0.0) -> list[float]:
    """Turn most_common_freqs into Choice weights over population_size values.

    Two corrections are needed and neither is obvious.

    most_common_freqs are fractions of *all* rows, nulls included, but the
    generator applies null_pct independently -- it decides null first, then
    picks from the population. Feeding the raw frequencies in would therefore
    apply the null fraction twice. They are renormalized over the non-null rows
    first.

    Values past the end of the MCV list are real but unlisted, so they share
    whatever frequency is left over. When the MCVs already account for
    everything, the leftover is zero; rather than drop those values, they are
    made rarer than the rarest listed value, which is what being absent from
    the MCV list actually means.
    """
    freqs = [float(f) for f in freqs]
    non_null = 1.0 - float(null_pct)
    weights = [f / non_null for f in freqs] if non_null > 0 else list(freqs)

    tail = population_size - len(weights)
    if tail > 0:
        residue = 1.0 - sum(weights)
        if residue > 1e-12:
            weights.extend([residue / tail] * tail)
        else:
            rarest = min(weights) if weights else 1.0
            weights.extend([rarest / (tail + 1)] * tail)

    total = sum(weights)
    if total <= 0:
        return [1.0 / population_size] * population_size
    return [w / total for w in weights]


def _readable_weight(weight: float) -> float:
    """Round a weight for legibility without rounding a real value out of existence.

    The most-common list routinely reaches frequencies below 1e-8, and a value
    PostgreSQL bothered to record is a value the source really holds. Rounding it
    to a flat zero would drop it from the distribution entirely, so a positive
    weight is floored at the smallest value this rounding can represent.
    """
    rounded = round(float(weight), 8)
    if rounded == 0.0 and weight > 0:
        return 1e-8
    return rounded


_PG_TIMESTAMP = re.compile(
    r"^(\d{4})-(\d{2})-(\d{2})[ T](\d{2}):(\d{2}):(\d{2})(?:\.(\d{1,6}))?"
    r"(?:([+-])(\d{2})(?::?(\d{2}))?(?::?(\d{2}))?)?$"
)
_EPOCH = datetime.datetime(1970, 1, 1, tzinfo=datetime.timezone.utc)


def _pg_timestamp_micros(text: str) -> int | None:
    """Microseconds since the epoch for a PostgreSQL timestamp literal, or None."""
    match = _PG_TIMESTAMP.match(str(text).strip())
    if not match:
        return None
    year, month, day, hour, minute, second, fraction, sign, oh, om, osec = match.groups()
    try:
        moment = datetime.datetime(
            int(year), int(month), int(day), int(hour), int(minute), int(second),
            int((fraction or "0").ljust(6, "0")), tzinfo=datetime.timezone.utc,
        )
    except ValueError:
        return None
    if sign:
        offset = datetime.timedelta(hours=int(oh), minutes=int(om or 0), seconds=int(osec or 0))
        moment -= offset if sign == "+" else -offset
    return (moment - _EPOCH) // datetime.timedelta(microseconds=1)


def _distribution_kind(data_type: str, has_values: bool) -> str | None:
    if data_type.endswith("[]"):
        return None
    if data_type in _INTEGER_BITS or data_type.startswith("int"):
        return "int"
    if data_type.startswith(("numeric", "decimal", "real", "double")):
        return "float"
    if data_type.startswith("timestamp"):
        return "timestamptz" if "with time zone" in data_type or data_type == "timestamptz" \
            else "timestamp"
    if data_type == "date":
        return "date"
    # A text histogram is a list of literal values. Drawing from it is right
    # for the tail of an enumerable column, wrong for free text with no
    # most-common values at all, which keeps the width-shaped string generator.
    if has_values and data_type.startswith(_TEXT_TYPES):
        return "text"
    return None


def _distribution_bounds(kind: str, bounds) -> list | None:
    parsed = []
    try:
        for bound in bounds:
            if kind == "int":
                text = str(bound)
                parsed.append(int(text) if text.lstrip("-").isdigit() else int(float(text)))
            elif kind == "float":
                parsed.append(float(bound))
            elif kind in ("timestamp", "timestamptz"):
                micros = _pg_timestamp_micros(bound)
                if micros is None:
                    return None
                parsed.append(micros)
            elif kind == "date":
                parsed.append(datetime.date.fromisoformat(str(bound)[:10]).toordinal())
            else:
                parsed.append(str(bound))
    except (TypeError, ValueError):
        return None  # infinity, BC dates and the like: fall back to the window
    return parsed


def _distribution_args(column: dict, data_type: str, values, freqs) -> dict | None:
    """Arguments for distributions.py, or None when the column has no histogram."""
    bounds = list(column.get("histogram_bounds") or ())
    kind = _distribution_kind(data_type, bool(values))
    if kind is None or len(bounds) < 2:
        return None
    parsed = _distribution_bounds(kind, bounds)
    if parsed is None:
        return None
    args: dict = {"path": KIT_DISTRIBUTIONS, "kind": kind}
    share = 0.0
    if values:
        total = sum(float(f) for f in freqs) or 1.0
        args["mcv"] = [str(v) for v in values]
        args["mcv_weights"] = [_readable_weight(float(f) / total) for f in freqs]
        non_null = 1.0 - float(column.get("null_fraction") or 0.0)
        share = min(1.0, sum(float(f) for f in freqs) / non_null) if non_null > 0 else 1.0
    args["mcv_share"] = round(share, 8)
    args["bounds"] = parsed
    if kind == "float":
        _, scale = _declared_size(data_type)
        if scale is not None:
            args["round"] = scale
    return args


def column_generator(column: dict) -> tuple[str, dict]:
    """Map one profiled column to a dbworkload generator and its arguments.

    Returns (type, args). The mapping is deliberately shallow: it reproduces the
    column's own shape -- width, range, null fraction, value frequencies -- and
    makes no attempt to relate one column to another. Anything that has to agree
    across columns or across tables is the kit's keys.py, not this.
    """
    data_type = str(column["data_type"]).strip().lower()
    args: dict = {"seed": _stable_seed(column)}

    null_fraction = column.get("null_fraction")
    if null_fraction:
        args["null_pct"] = round(float(null_fraction), 8)

    values = list(column.get("most_common_values") or ())
    freqs = list(column.get("most_common_freqs") or ())

    # A histogram describes the values the most-common list leaves out, so a
    # column with one is drawn from both: the listed values at their own
    # frequencies, everything else from the equi-depth buckets.
    distribution = _distribution_args(column, data_type, values, freqs)
    if distribution:
        args.update(distribution)
        return "custom", args

    # A column PostgreSQL could enumerate is reproduced by enumeration, whatever
    # its declared type: the frequencies are the most specific thing known about
    # it. `constant` is never used, even for a single value -- SimpleFaker's
    # dispatcher drops `seed` for that generator, so it reseeds from OS entropy
    # and a run would not be reproducible.
    if values:
        population = [str(v) for v in values]
        args["population"] = population
        args["weights"] = [
            _readable_weight(w)
            for w in choice_weights(freqs, len(population), float(null_fraction or 0.0))
        ]
        return "choice", args

    if data_type.endswith("[]"):
        # Generate the element type and ask for an array of it. Reached only
        # when the column has no most-common values: when it does, those are
        # already whole array literals and the branch above keeps them verbatim
        # rather than wrapping them a second time.
        element_kind, element_args = column_generator(dict(column, data_type=data_type[:-2]))
        if element_kind in ARRAY_CAPABLE:
            element_args["array"] = DEFAULT_ARRAY_ELEMENTS
            return element_kind, element_args
        # No array-capable generator for this element type. An empty array
        # literal loads cleanly and is honest about being a placeholder.
        args["population"] = ["{}"]
        args["weights"] = [1.0]
        return "choice", args

    if data_type.startswith("timestamp") or data_type.startswith("time "):
        span = _span(column)
        start = _as_date(span[0]) if span else None
        end = _as_date(span[1]) if span else None
        args["start"] = start or "2020-01-01"
        args["end"] = end or "2030-01-01"
        return "timestamp", args

    if data_type == "date":
        span = _span(column)
        args["start"] = (_as_date(span[0]) if span else None) or "2020-01-01"
        args["end"] = (_as_date(span[1]) if span else None) or "2030-01-01"
        return "date", args

    if data_type in ("smallint", "integer", "bigint") or data_type.startswith("int"):
        span = _span(column)
        lo = hi = None
        if span:
            try:
                lo, hi = int(float(span[0])), int(float(span[1]))
            except ValueError:
                lo = hi = None
        if lo is None:
            distinct = int(column.get("distinct_estimate") or 0) or 1000
            lo, hi = 1, max(distinct, 2)
        args["min"], args["max"] = lo, max(hi, lo + 1)
        return "integer", args

    if data_type.startswith(("numeric", "decimal", "real", "double")):
        precision, scale = _declared_size(data_type)
        span = _span(column)
        lo = hi = None
        if span:
            try:
                lo, hi = float(span[0]), float(span[1])
            except ValueError:
                lo = hi = None
        args["min"] = lo if lo is not None else 0
        args["max"] = hi if hi is not None else 10_000
        if scale is not None:
            args["round"] = scale
        return "float", args

    if data_type == "uuid":
        return "uuid", args

    if data_type == "boolean":
        return "bool", args

    if data_type.startswith("json"):
        width = int(column.get("avg_width_bytes") or 64)
        args["min"], args["max"] = max(width // 2, 8), max(width, 16)
        return "json", args

    if data_type == "bytea":
        args["size"] = max(int(column.get("avg_width_bytes") or 16), 1)
        return "bytes", args

    # Everything remaining is text-shaped. A declared length is an upper bound
    # the target will enforce, so it wins over the observed average width.
    declared, _ = _declared_size(data_type)
    observed = int(column.get("avg_width_bytes") or 0)
    maximum = declared or (observed if observed > 0 else DEFAULT_STRING_MAX)
    args["min"] = max(min(observed or 1, maximum), 1)
    args["max"] = max(maximum, args["min"])
    return "string", args


def scaled_row_count(row_count_estimate, scale: int, procs: int) -> int:
    """Row count for one table, divided down and made divisible by procs.

    dbworkload splits a count across processes and hands the remainder of an
    uneven split to the last one, which runs that process past the end of the
    key space it was given. Flooring to a multiple of procs keeps every process
    the same size. A table never scales to nothing: a reproduction with an empty
    parent table exercises none of the joins it was built for.
    """
    count = int(float(row_count_estimate or 0)) // max(int(scale), 1)
    count = (count // procs) * procs
    return max(count, procs)


def table_load_order(tables, relationships) -> list[str]:
    """Table names ordered so every parent precedes its children.

    Foreign keys are the constraint the load has to respect, and getting it
    wrong is not a visible failure on every target: IMPORT INTO does not enforce
    them. A cycle is reported rather than broken at an arbitrary edge, because
    which edge to break is a decision about the data, not about the sort.
    """
    names = [t["name"] for t in tables]
    present = set(names)
    children: dict = {name: set() for name in names}
    parents: dict = {name: set() for name in names}

    for relationship in relationships or ():
        parent = relationship.get("parent_table")
        child = relationship.get("child_table")
        if parent not in present or child not in present or parent == child:
            # A self-reference orders a table against itself, which no sequence
            # can satisfy and which a single-table load does not need.
            continue
        if child not in children[parent]:
            children[parent].add(child)
            parents[child].add(parent)

    ready = sorted(name for name in names if not parents[name])
    order = []
    while ready:
        name = ready.pop(0)
        order.append(name)
        for child in sorted(children[name]):
            parents[child].discard(name)
            if not parents[child]:
                ready.append(child)
        ready.sort()

    if len(order) != len(names):
        stuck = sorted(set(names) - set(order))
        raise BundleError(
            "foreign keys form a cycle among: "
            + ", ".join(stuck)
            + "; load order cannot be derived without deciding which key to defer"
        )
    return order


# ------------------------------------------------------------------ render ---


def _yaml_float(value: float) -> str:
    """Render a float so a YAML 1.1 parser reads it back as a float.

    repr() is not safe here. It renders small magnitudes in exponent form --
    repr(5e-05) is "5e-05" -- and YAML 1.1 requires both a decimal point in the
    mantissa and a sign on the exponent before it will call that a number. PyYAML
    therefore loads "5e-05" as the *string* "5e-05", which survives every schema
    check and then fails deep inside the generator as an unsupported operand. A
    rare value's weight is exactly where this bites, so it has to be handled at
    the point the text is written.
    """
    text = repr(float(value))
    if "e" in text or "E" in text:
        mantissa, _, exponent = text.lower().partition("e")
        if "." not in mantissa:
            mantissa += ".0"
        if not exponent.startswith(("+", "-")):
            exponent = "+" + exponent
        text = mantissa + "e" + exponent
    return text


def _yaml_scalar(value) -> str:
    if isinstance(value, bool):
        return "true" if value else "false"
    if isinstance(value, float):
        return _yaml_float(value)
    if isinstance(value, int):
        return repr(value)
    text = str(value)
    return '"' + text.replace("\\", "\\\\").replace('"', '\\"') + '"'


def _yaml_list(values) -> str:
    return "[" + ", ".join(_yaml_scalar(v) for v in values) + "]"


def _key_kind(column: dict) -> str | None:
    data_type = str(column.get("data_type", "")).strip().lower()
    if data_type in _INTEGER_BITS or data_type in ("smallint", "integer", "bigint"):
        return "int"
    if data_type == "uuid":
        return "uuid"
    if data_type.startswith(_TEXT_TYPES):
        return "text"
    return None


def key_plan(tables, indexes, relationships, scale: int, procs: int) -> tuple[dict, list]:
    """Which columns keys.py generates, and how. Returns (plan, unsupported).

    plan maps (table, column) to the custom-generator arguments for keys.py:
    single-column primary keys and unique columns become keys, and single-column
    foreign keys onto one of those become references. unsupported names, in
    words, every key this leaves to independent generation -- composite keys,
    unsupported types, references to a column that is not itself generated --
    so the gap is stated rather than discovered as a failed load.
    """
    by_table = {t["name"]: t for t in tables}
    rows = {name: scaled_row_count(t.get("row_count_estimate"), scale, procs)
            for name, t in by_table.items()}

    def column(table, name):
        for candidate in (by_table.get(table) or {}).get("columns", ()):
            if candidate["name"] == name:
                return candidate
        return None

    def base(table, name, col, kind, role):
        seed = _stable_seed(col)
        args = {"path": KIT_KEYS, "seed": seed, "key_seed": seed, "role": role,
                "table": table, "kind": kind, "rows": rows[table], "procs": procs}
        if kind == "text":
            declared, _ = _declared_size(str(col.get("data_type", "")).lower())
            args["width"] = int(col.get("avg_width_bytes") or 0)
            args["max_len"] = int(declared or 0)
        return args

    unique, unsupported = set(), []
    for index in indexes:
        if not (index.get("is_primary") or index.get("is_unique")) or index.get("table") not in rows:
            continue
        if index.get("is_partial") or index.get("has_expressions"):
            continue  # schema.crdb.sql leaves these out, so they constrain nothing
        names = [c["name"] for c in index.get("columns", ()) if c.get("is_key", True)]
        if len(names) == 1 and names[0]:
            unique.add((index["table"], names[0]))
        elif index.get("is_primary"):
            unsupported.append(
                f"`{index['table']}` has a composite primary key ({', '.join(names)})")

    plan: dict = {}
    for table, name in sorted(unique):
        col = column(table, name)
        kind = _key_kind(col) if col else None
        if kind is None:
            if col:
                unsupported.append(f"`{table}.{name}` is a unique key of type {col['data_type']}")
            continue
        plan[(table, name)] = base(table, name, col, kind, "key")

    for rel in relationships:
        child, parent = rel.get("child_table"), rel.get("parent_table")
        child_cols, parent_cols = rel.get("child_columns") or (), rel.get("parent_columns") or ()
        label = f"`{child}.{','.join(child_cols)}` -> `{parent}.{','.join(parent_cols)}`"
        if len(child_cols) != 1:
            unsupported.append(f"{label} is a composite foreign key")
            continue
        parent_key = plan.get((parent, parent_cols[0]))
        col = column(child, child_cols[0])
        if not parent_key or parent_key["role"] != "key" or col is None or child not in rows:
            unsupported.append(f"{label} references a column keys.py does not generate")
            continue
        role = "ref_unique" if (child, child_cols[0]) in unique else "ref"
        args = base(child, child_cols[0], col, parent_key["kind"], role)
        args.pop("width", None)
        args.pop("max_len", None)
        args["parent_table"], args["parent_rows"] = parent, rows[parent]
        for key in ("width", "max_len"):
            if key in parent_key:
                args[key] = parent_key[key]
        null_fraction = float(col.get("null_fraction") or 0.0)
        if null_fraction:
            args["null_pct"] = round(null_fraction, 8)
        freqs = [float(f) for f in (col.get("most_common_freqs") or ())][: rows[parent]]
        if role == "ref" and freqs:
            total = sum(freqs)
            args["mcv_weights"] = [_readable_weight(f / total) for f in freqs]
            non_null = 1.0 - null_fraction
            args["mcv_share"] = round(min(1.0, total / non_null) if non_null > 0 else 1.0, 8)
        plan[(child, child_cols[0])] = args
    return plan, unsupported


def render_kit_yaml(schema: str, tables, order, scale: int, procs: int, plan=None) -> str:
    """Render the dbworkload generation definition."""
    by_name = {t["name"]: t for t in tables}
    lines = [
        "# dbworkload generation definition, derived from a dbprofiler bundle.",
        "#",
        "# Regenerate rather than hand-edit: see gen_yaml.py. Every number below",
        "# comes from the bundle's profile.json -- row counts from the planner's",
        "# estimates, windows from histogram bounds, weights from most-common",
        "# frequencies, null_pct from null fractions.",
        "#",
        f"# Generated for -x {procs}. That is part of the data definition, not a",
        "# performance knob: dbworkload derives one sub-seed per process from it,",
        "# so the same file generated with a different -x is different data.",
        "",
    ]
    for name in order:
        table = by_name[name]
        count = scaled_row_count(table.get("row_count_estimate"), scale, procs)
        source = int(float(table.get("row_count_estimate") or 0))
        lines.append(f"# source estimate {source:,} rows, scaled by {scale}")
        lines.append(f"{schema}.{name}:")
        lines.append(f"  - count: {count}")
        lines.append("    columns:")
        for column in sorted(table.get("columns", ()), key=lambda c: c.get("ordinal", 0)):
            if plan and (name, column["name"]) in plan:
                kind, args = "custom", plan[(name, column["name"])]
            else:
                kind, args = column_generator(column)
            lines.append(f"        {column['name']}:")
            lines.append(f"          type: {kind}")
            lines.append("          args:")
            for key, value in args.items():
                rendered = _yaml_list(value) if isinstance(value, list) else _yaml_scalar(value)
                lines.append(f"            {key}: {rendered}")
        lines.append("")
    return "\n".join(lines)


# --------------------------------------------------------------- templates ---
# Files a kit is made of. Slots are @@NAME@@; see _fill().

EMIT_GEN_IMPORT = '''\
"""Emit one IMPORT INTO per table, in foreign-key order, for a URI prefix.

    python3 gen_import.py 's3://bucket/prefix' 'AUTH=implicit' > import.sql

The second argument is optional and is appended to every URI as a query string,
for a prefix that needs credentials. Files are grouped per table and sorted, so
one statement covers a table however many chunks it was generated as.

IMPORT INTO does not enforce foreign keys, and it leaves them marked valid
afterwards -- a file missed here is silent corruption rather than an error.
Follow the load with ALTER TABLE ... VALIDATE CONSTRAINT on every foreign key.
It also appends rather than replaces, so TRUNCATE before retrying a load that
failed partway.
"""

import os
import sys

SCHEMA = "@@SCHEMA@@"

# Foreign-key order: a parent is always loaded before its children.
TABLES = [
@@TABLE_LIST@@
]

CSV_DIR = os.environ.get("CSV_DIR", "csv")


def main() -> int:
    if len(sys.argv) < 2:
        print(__doc__, file=sys.stderr)
        return 2
    prefix = sys.argv[1].rstrip("/")
    query = sys.argv[2] if len(sys.argv) > 2 else ""
    if query:
        query = "?" + query.lstrip("?")

    for table in TABLES:
        stem = "%s.%s." % (SCHEMA, table)
        files = sorted(
            f for f in os.listdir(CSV_DIR) if f.startswith(stem) and f.endswith(".tsv")
        )
        if not files:
            print("no TSV files for %s in %s" % (table, CSV_DIR), file=sys.stderr)
            return 1
        uris = ",\\n  ".join("'%s/%s%s'" % (prefix, f, query) for f in files)
        print(
            "IMPORT INTO %s.%s CSV DATA (\\n  %s\\n) WITH delimiter = e'\\\\t', nullif = '';\\n"
            % (SCHEMA, table, uris)
        )
    return 0


if __name__ == "__main__":
    sys.exit(main())
'''


EMIT_DISTRIBUTIONS = '''\
"""Draw a column's values the way the source's statistics describe them.

Generated by dbprofiler; regenerate rather than edit. The generation definition
points `type: custom` entries here, and dbworkload resolves the path against
the directory it runs in -- reproduce.sh runs it from the kit directory.

PostgreSQL describes a column in two parts. The most-common values, each with
its frequency, and an equi-depth histogram over everything else: every bucket
between two adjacent bounds holds the same share of those remaining rows, so a
narrow bucket is a dense one. This draws from both -- a listed value with
probability mcv_share, otherwise a bucket chosen uniformly and a value uniform
within it -- which keeps skew, range and the long tail a single min/max window
would flatten.

Arguments, all from the generation definition:
    kind         int | float | date | timestamp | timestamptz | text
    bounds       histogram bounds, ascending; dates as ordinals, timestamps as
                 microseconds since the epoch
    mcv          most-common values, verbatim
    mcv_weights  their relative frequencies
    mcv_share    the fraction of non-null rows that hold one of them
    null_pct     the fraction of rows that are null, emitted as ""
    round        decimal places for float
"""

from __future__ import annotations

import datetime
import itertools
import random

_round = round
_EPOCH = datetime.datetime(1970, 1, 1, tzinfo=datetime.timezone.utc)


class Distributions:
    def __init__(self, seed=0, kind="int", bounds=(), mcv=(), mcv_weights=(),
                 mcv_share=0.0, null_pct=0.0, round=None, array=0):
        self.rng = random.Random(seed)
        self.kind = kind
        self.bounds = list(bounds)
        self.mcv = list(mcv)
        weights = list(mcv_weights) or [1.0] * len(self.mcv)
        self.cum = list(itertools.accumulate(weights))
        # Without a histogram there is nothing but the listed values to draw.
        self.mcv_share = float(mcv_share) if len(self.bounds) >= 2 else 1.0
        self.null_pct = float(null_pct)
        self.digits = round

    def __iter__(self):
        return self

    def __next__(self):
        rng = self.rng
        if self.null_pct and rng.random() < self.null_pct:
            return ""
        if self.mcv and rng.random() < self.mcv_share:
            return rng.choices(self.mcv, cum_weights=self.cum)[0]
        bucket = rng.randrange(len(self.bounds) - 1)
        low, high = self.bounds[bucket], self.bounds[bucket + 1]
        if self.kind == "text":
            return low if rng.random() < 0.5 else high
        if self.kind == "float":
            value = rng.uniform(low, high)
            return _round(value, self.digits) if self.digits is not None else value
        value = rng.randint(low, high)
        if self.kind == "date":
            return datetime.date.fromordinal(value).isoformat()
        if self.kind in ("timestamp", "timestamptz"):
            moment = _EPOCH + datetime.timedelta(microseconds=value)
            text = moment.strftime("%Y-%m-%d %H:%M:%S.%f")
            return text + "+00:00" if self.kind == "timestamptz" else text
        return value
'''


EMIT_KEYS = '''\
\"\"\"Keys that have to agree across tables: primary keys, unique columns, and
the foreign keys that point at them.

Generated by dbprofiler; regenerate rather than edit. If you do edit it,
generate keeps your version and says so.

How it works
------------
dbworkload expands each yaml `seed` into one sub-seed per generation process,
and hands each process an equal share of a table's rows. This class recovers
which process it is from its sub-seed (key_seed and procs are the yaml seed and
-x), so the row it is producing has a global ordinal. Every key is a pure
function of (table, ordinal):

    int    ordinal + 1
    uuid   a 128-bit hash of the table name and ordinal
    text   the table name and ordinal, padded to the source's width

so a parent's keys are unique without coordination, and a child can name any
parent row by choosing a parent ordinal and applying the same function. A
child chooses its parent from the most-common values of its own foreign-key
column -- the hottest parents keep their share, mapped to the first parent
ordinals -- and uniformly otherwise. A foreign key that is itself unique (one
row per parent) takes parent ordinals in order instead.

-x is part of the data definition: a different process count is different
data, and the yaml, this file and the row counts all assume @@PROCS@@.

Foreign keys in this bundle, with the fan-out each one has to reproduce:

@@FAN_OUT@@

Spreading children uniformly over every parent reproduces the per-parent-row
figure; the most-common values add the hot parents on top.

Not derived here -- generated independently, so check them before loading:

@@KEYS_UNSUPPORTED@@
\"\"\"

from __future__ import annotations

import hashlib
import itertools
import random
import uuid


def key_value(kind, table, ordinal, width=0, max_len=0):
    if kind == "int":
        return ordinal + 1
    digest = hashlib.blake2b(("%s:%d" % (table, ordinal)).encode(), digest_size=16).digest()
    if kind == "uuid":
        return str(uuid.UUID(bytes=digest))
    text = "%s-%d" % (table, ordinal)
    if max_len and len(text) > max_len:
        text = str(ordinal)
    if len(text) + 1 < width:
        text = (text + "-" + digest.hex() * 4)[:width]
    return text[:max_len] if max_len else text


class Keys:
    def __init__(self, seed=0, role="key", table="", kind="int", rows=0, procs=1,
                 key_seed=0, parent_table="", parent_rows=0, mcv_weights=(),
                 mcv_share=0.0, null_pct=0.0, width=0, max_len=0):
        sub_seeds = random.Random(key_seed)
        seeds = [sub_seeds.random() for _ in range(procs)]
        if seed not in seeds:
            raise ValueError(
                "keys.py was generated for -x %d; generate the data with that value" % procs)
        self.ordinal = seeds.index(seed) * (rows // procs)
        self.rng = random.Random(seed)
        self.role, self.table, self.kind = role, table, kind
        self.parent_table, self.parent_rows = parent_table, max(int(parent_rows), 1)
        self.cum = list(itertools.accumulate(mcv_weights))
        self.mcv_share = float(mcv_share)
        self.null_pct = float(null_pct)
        self.width, self.max_len = int(width), int(max_len)

    def __iter__(self):
        return self

    def __next__(self):
        ordinal = self.ordinal
        self.ordinal += 1
        if self.role == "key":
            return key_value(self.kind, self.table, ordinal, self.width, self.max_len)
        rng = self.rng
        if self.null_pct and rng.random() < self.null_pct:
            return ""
        if self.role == "ref_unique":
            parent = ordinal % self.parent_rows
        elif self.cum and rng.random() < self.mcv_share:
            parent = rng.choices(range(len(self.cum)), cum_weights=self.cum)[0]
        else:
            parent = rng.randrange(self.parent_rows)
        return key_value(self.kind, self.parent_table, parent, self.width, self.max_len)
'''


EMIT_WORKLOAD = '''\
"""Workload for the reproduction database, plus its bootstrap and finalize steps.

    @@STATUS_DOC@@

    python3 workload.py bootstrap <dsn>    # reference rows the load depends on
    python3 workload.py finalize <dsn>     # derived rows and fixups
    dbworkload run -w workload.py --uri <dsn> --driver postgres -c 32

What goes here
--------------
1. BOOTSTRAP -- rows that must exist before the bulk load, because the loaded
   tables' foreign keys point at them. Make it re-runnable: a second bootstrap
   should conflict rather than insert duplicates.

2. FINALIZE -- anything the bulk load cannot produce. Derived or aggregate
   tables, sequence values set past the loaded maximum, and fixups for values
   the CSV path cannot express. Loading with `nullif = ''` means a column whose
   real value is an empty string arrives as NULL; if the schema distinguishes
   the two, correct it here. Keep each statement's transaction small.

3. The workload itself -- SHAPES below, one entry per transaction shape,
   weighted by the call counts in the bundle's
   observations/pg_stat_statements.csv. generate drafts every shape whose
   placeholders it can tie to a column and lists the rest in NOT_MODELED with
   the reason. Review both: keep the shapes that matter, transcribe the ones it
   could not bind, and note which ones you chose not to model and why.

Addressing the generated rows
-----------------------------
A drafted shape binds each placeholder to a sample of the rows already in the
target, so reads find rows. If keys.py gives the data a key space that is a
pure function of (sub-seed, row ordinal), reuse it instead so a read can name a
row without sampling. PROCS must match the -x the data was generated with.
"""

from __future__ import annotations

import argparse
import datetime
import os
import random
import sys
import uuid

SCHEMA = "@@SCHEMA@@"

# Must equal the -x the data was generated with.
PROCS = @@PROCS@@

# reproduce.sh and `dbprofiler reproduce` refuse to run the workload while this
# is True. Set it to False once loop() does real work.
WORKLOAD_IS_STUB = @@IS_STUB@@

# Rows each worker samples per bound column when it starts.
SAMPLE_ROWS = @@SAMPLE_ROWS@@

# One entry per transaction shape: (name, weight, sql, params[, then]). weight
# is the source's call count, sql uses %(pN)s placeholders, and each param is
# (placeholder, kind, detail):
#   sample  (table, column)  a value drawn from rows already in the target
#   row     (table, column, n)  that column of one row drawn per execution for
#                            VALUES row n, so an INSERT's own columns keep the
#                            combinations the target's rows (and its CHECKs) hold
#   const   value            a fixed value, for LIMIT and OFFSET
#   now     kind             the current time, for a date or timestamp written
#   uuid / int / text        a fresh value, for a key an INSERT must not repeat
#                            (detail is the bit width for int)
# then, when present, holds further (sql, params) run after sql in the same
# transaction. generate infers those groups from identical call counts, since
# pg_stat_statements records no transaction boundaries; split or reorder one
# that is wrong.
#
# These statements are the source application's own, transcribed verbatim. An
# aggregate here reproduces what the source ran; it is not a check this kit
# invented, and nothing else in the kit may carry one.
SHAPES: tuple = @@SHAPES@@

# NOT MODELED -- statements the source ran that SHAPES leaves out, busiest
# first, as (statement, reason).
NOT_MODELED: tuple = @@NOT_MODELED@@


def _quote(name):
    return '"' + name.replace('"', '""') + '"'


class Workload:
    def __init__(self, args: dict):
        self.args = args

    def setup(self, conn, id: int, total_thread_count: int):
        # dbworkload calls this once per thread. A connection it reopens after
        # an error is NOT passed through here again, so anything set on the
        # session -- search_path above all -- belongs in the connection URI as a
        # server-side default, not in a SET issued here.
        self.id = id
        # dbworkload numbers threads within each process, so ids repeat across
        # processes; without the pid, workers would mint identical keys.
        self.rng = random.Random((os.getpid() << 16) ^ id)
        self.pools = {}
        self.rows = {}
        bound = [
            (kind, tuple(detail))
            for shape in SHAPES
            for params in [shape[3]] + [p for _, p in (shape[4:5] or [()])[0]]
            for _, kind, detail in params
            if kind in ("sample", "row")
        ]
        wanted = sorted({detail for kind, detail in bound if kind == "sample"})
        row_columns = {}
        for kind, detail in bound:
            if kind == "row":
                row_columns.setdefault(detail[0], set()).add(detail[1])
        with conn.cursor() as cur:
            for table, column in wanted:
                cur.execute(
                    "SELECT %s FROM %s.%s WHERE %s IS NOT NULL LIMIT %d"
                    % (_quote(column), _quote(SCHEMA), _quote(table), _quote(column),
                       SAMPLE_ROWS)
                )
                self.pools[(table, column)] = [row[0] for row in cur.fetchall()]
            for table, columns in sorted(row_columns.items()):
                columns = sorted(columns)
                # NULLs included: a NULL that rides along with a value is part
                # of the combination being preserved.
                cur.execute(
                    "SELECT %s FROM %s.%s LIMIT %d"
                    % (", ".join(_quote(c) for c in columns), _quote(SCHEMA),
                       _quote(table), SAMPLE_ROWS)
                )
                self.rows[table] = [dict(zip(columns, row)) for row in cur.fetchall()]
        self.transactions = [self._transaction(*shape) for shape in SHAPES]
        self.weights = [shape[1] for shape in SHAPES]

    def loop(self):
        # dbworkload calls this every cycle, so one weighted pick per cycle
        # reproduces the call-count mix exactly over a run.
        if not self.transactions:
            return [self.todo_transaction]
        return self.rng.choices(self.transactions, weights=self.weights)

    def todo_transaction(self, conn):
        """TODO: replace with a transcribed transaction shape."""
        raise NotImplementedError("workload.py is a stub; implement loop()")

    def _value(self, kind, detail):
        if kind == "sample":
            pool = self.pools.get(tuple(detail))
            return self.rng.choice(pool) if pool else None
        if kind == "const":
            return detail
        if kind == "now":
            now = datetime.datetime.now(datetime.timezone.utc)
            return now.date() if detail == "date" else (
                now if detail == "timestamptz" else now.replace(tzinfo=None))
        if kind == "uuid":
            return uuid.UUID(int=self.rng.getrandbits(128), version=4)
        if kind == "int":
            return self.rng.randrange(1 << (detail - 1), 1 << detail)
        if kind == "text":
            return uuid.UUID(int=self.rng.getrandbits(128), version=4).hex
        raise ValueError("unknown parameter kind %r" % kind)

    def _transaction(self, name, weight, sql, params, then=()):
        statements = ((sql, params),) + tuple(then)

        def run(conn):
            picked = {}

            def value(kind, detail):
                if kind != "row":
                    return self._value(kind, detail)
                table, column, number = detail
                if (table, number) not in picked:
                    rows = self.rows.get(table)
                    picked[(table, number)] = self.rng.choice(rows) if rows else {}
                return picked[(table, number)].get(column)

            with conn.cursor() as cur:
                for text, bound in statements:
                    values = {p: value(kind, detail) for p, kind, detail in bound}
                    cur.execute(text, values)
                    if getattr(cur, "description", None):
                        cur.fetchall()

        def transaction(conn):
            if len(statements) == 1:
                run(conn)
                return
            # dbworkload connects in autocommit mode; group these explicitly.
            with conn.transaction():
                run(conn)

        transaction.__name__ = name
        return transaction


# TODO: reference rows the load's foreign keys depend on. (label, statement, rows)
BOOTSTRAP: tuple = ()

# TODO: derived rows and fixups. (label, statement) runs once; a third element
# marks a statement that handles one batch and should run until it stops
# finding rows.
FINALIZE: tuple = ()


def _connect(dsn: str):
    try:
        import psycopg
    except ImportError:
        raise SystemExit("workload.py needs psycopg; use the interpreter dbworkload runs on")
    return psycopg.connect(dsn)


def bootstrap(dsn: str) -> None:
    if not BOOTSTRAP:
        print("  nothing to bootstrap (stub)")
        return
    with _connect(dsn) as conn:
        with conn.cursor() as cur:
            cur.execute("SET search_path TO %s, public" % SCHEMA)
            for label, statement, rows in BOOTSTRAP:
                cur.executemany(statement, rows)
                print("  %s: %d row(s)" % (label, len(rows)))
        conn.commit()


def finalize(dsn: str) -> None:
    if not FINALIZE:
        print("  nothing to finalize (stub)")
        return
    with _connect(dsn) as conn:
        with conn.cursor() as cur:
            cur.execute("SET search_path TO %s, public" % SCHEMA)
            for label, statement, *batched in FINALIZE:
                if not batched:
                    cur.execute(statement)
                    print("  %s: done" % label)
                    continue
                done = 0
                while True:
                    cur.execute(statement)
                    if not cur.rowcount:
                        break
                    done += cur.rowcount
                    conn.commit()
                print("  %s: %d rows" % (label, done))
        conn.commit()


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    parser.add_argument("step", choices=["bootstrap", "finalize"])
    parser.add_argument("dsn", help="libpq connection string for the target")
    ns = parser.parse_args()
    {"bootstrap": bootstrap, "finalize": finalize}[ns.step](ns.dsn)
    sys.exit(0)
'''


EMIT_GEN_YAML = '''\
#!/usr/bin/env python3
"""Rebuild this kit's generation definition from the bundle it came from.

Kept alongside the yaml so the derivation stays auditable: the yaml is output,
not source, and every number in it is a function of the bundle plus the two
arguments recorded here.

    python3 gen_yaml.py [--bundle PATH] [--output DIR]

Hand edits to the yaml are lost the next time this runs. To change what is
generated, change the bundle, the scale, or the generator -- not the output.
"""

import argparse
import subprocess
import sys

BUNDLE = "@@BUNDLE@@"
OUTPUT = "@@OUTPUT@@"
SCALE = @@SCALE@@
PROCS = @@PROCS@@
DBPROFILER = "@@DBPROFILER@@"

parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
parser.add_argument("--bundle", default=BUNDLE)
parser.add_argument("--output", default=OUTPUT)
parser.add_argument("--dbprofiler", default=DBPROFILER)
ns = parser.parse_args()

sys.exit(
    subprocess.call(
        [
            sys.executable,
            ns.dbprofiler,
            "generate",
            "--bundle", ns.bundle,
            "--output", ns.output,
            "--scale", str(SCALE),
            "--procs", str(PROCS),
        ]
    )
)
'''


EMIT_REPRODUCE = '''\
#!/usr/bin/env bash
#
# Build a reproduction database from this kit and run the workload against it.
#
# Generated by dbprofiler @@TOOL_VERSION@@. Every name below came from the
# bundle; nothing here is specific to this script.
#
# Layout. Run it from the kit directory, or point --kit at it:
#
#   <kit>/
#     @@SCHEMA_SQL@@   CockroachDB schema, applied unless --schema-file is given
#     @@YAML@@            generation definition
#     workload.py         workload + bootstrap/finalize
#     keys.py             custom generators, if the yaml references them
#     gen_import.py       IMPORT INTO emitter, for a target that prefers it
#   <schema.sql>          from the bundle; pass with --schema-file
#
# Credentials:
#   DSN         libpq URI for the target; or set @@TARGET_ENV@@. One of the two
#               is required unless this kit was generated with --target-url.
#               Keep the password OUT of it
#               and put it in PGPASSWORD: dbworkload echoes its --uri in the run
#               summary, and a URI on a command line is in the process table.
#   PGPASSWORD  optional. Read automatically by psql, psycopg and dbworkload.
#   PYTHON      optional. Interpreter for workload.py. Defaults to the one in
#               dbworkload's shebang, which is the one that has psycopg.
#
# Example:
#   export DSN='postgresql://host:26257/reproduction?sslmode=verify-full'
#   export PGUSER=someone
#   read -rs PGPASSWORD && export PGPASSWORD
#   ./reproduce.sh --schema-file ../schema.sql

set -Eeuo pipefail

SCRIPT_DIR="$(cd -- "$(dirname -- "${BASH_SOURCE[0]}")" && pwd)"

KIT="$SCRIPT_DIR"
CSV_DIR=""
SCHEMA_FILE=""
ADMIN_DB="defaultdb"
SCHEMA_NAME="@@SCHEMA@@"
YAML="@@YAML@@"

CONCURRENCY=32
DURATION=300
DELAY_STATS=30
RAMP=0
# application_name per phase, so the target's statement statistics separate
# building the database (everything up to refresh) from verifying it (run).
DATAGEN_APP_NAME="@@DATAGEN_APP_NAME@@"
APP_NAME="@@VERIFY_APP_NAME@@"
WORKLOAD_ARGS='{}'

START_AT=""
STOP_AFTER=""
RECREATE=0
ASSUME_YES=0
LENIENT_SCHEMA=0
REGENERATE=0
ALLOW_DIRTY=0

# The generation process count. The row counts in the yaml were computed
# against this split and any custom key generator is keyed on it, so changing
# it changes the data rather than the speed. Not configurable here on purpose.
GEN_PROCS=@@PROCS@@

# Foreign-key order: a parent is always loaded before its children.
TABLES=(
@@TABLES_BASH@@
)

STEPS=(preflight database schema bootstrap generate load finalize validate refresh run)

usage() {
  cat <<EOF
Usage: ${0##*/} [options]

  --kit DIR             Kit directory (default: this script's directory)
  --csv-dir DIR         Where generated TSVs live (default: <kit>/csv)
  --schema-file FILE    schema.sql from the bundle, applied before loading
  --admin-db NAME       Database to connect to for CREATE DATABASE (default: $ADMIN_DB)

  --concurrency N       dbworkload workers (default: $CONCURRENCY)
  --duration N          Run duration in seconds (default: $DURATION)
  --delay-stats N       Seconds of warmup excluded from stats (default: $DELAY_STATS)
  --ramp N              Ramp-up seconds (default: $RAMP)
  --datagen-app-name NAME  application_name while building (default: $DATAGEN_APP_NAME)
  --app-name NAME       application_name for the run step (default: $APP_NAME)
  --workload-args JSON  --args payload for dbworkload

  --start-at STEP       Begin at STEP instead of the first
  --stop-after STEP     Stop after STEP
  --recreate-database   DROP and recreate the target database first (destructive)
  --yes                 Skip the confirmation prompt for --recreate-database
  --lenient-schema      Do not stop on the first error while applying the schema
  --regenerate          Rebuild the TSVs even if the CSV directory is populated
  --allow-dirty         Do not refuse to load into a database that already has rows

Steps: ${STEPS[*]}
EOF
}

while [[ $# -gt 0 ]]; do
  case "$1" in
    --kit)               KIT="$2"; shift 2 ;;
    --csv-dir)           CSV_DIR="$2"; shift 2 ;;
    --schema-file)       SCHEMA_FILE="$2"; shift 2 ;;
    --admin-db)          ADMIN_DB="$2"; shift 2 ;;
    --concurrency|-c)    CONCURRENCY="$2"; shift 2 ;;
    --duration|-d)       DURATION="$2"; shift 2 ;;
    --delay-stats)       DELAY_STATS="$2"; shift 2 ;;
    --ramp|-r)           RAMP="$2"; shift 2 ;;
    --app-name|-a)       APP_NAME="$2"; shift 2 ;;
    --datagen-app-name)  DATAGEN_APP_NAME="$2"; shift 2 ;;
    --workload-args)     WORKLOAD_ARGS="$2"; shift 2 ;;
    --start-at)          START_AT="$2"; shift 2 ;;
    --stop-after)        STOP_AFTER="$2"; shift 2 ;;
    --recreate-database) RECREATE=1; shift ;;
    --yes)               ASSUME_YES=1; shift ;;
    --lenient-schema)    LENIENT_SCHEMA=1; shift ;;
    --regenerate)        REGENERATE=1; shift ;;
    --allow-dirty)       ALLOW_DIRTY=1; shift ;;
    -h|--help)           usage; exit 0 ;;
    *) echo "unknown option: $1" >&2; usage >&2; exit 2 ;;
  esac
done

KIT="$(cd -- "$KIT" && pwd)"
# Every psql below, and workload.py's bootstrap and finalize, connect as the
# datagen application; the run step names itself with -a.
export PGAPPNAME="$DATAGEN_APP_NAME"
[[ -n "$CSV_DIR" ]] || CSV_DIR="$KIT/csv"
# dbworkload runs from the kit directory, so a relative --csv-dir is anchored here.
case "$CSV_DIR" in /*) ;; *) CSV_DIR="$PWD/$CSV_DIR" ;; esac
# The generated CockroachDB schema, unless one was named. Pass the bundle's own
# schema.sql with --schema-file to apply that instead.
[[ -n "$SCHEMA_FILE" || ! -f "$KIT/@@SCHEMA_SQL@@" ]] || SCHEMA_FILE="$KIT/@@SCHEMA_SQL@@"

# A target recorded when this kit was generated, without its userinfo. DSN or
# @@TARGET_ENV@@ in the environment overrides it, and PGUSER/PGPASSWORD supply
# the identity -- no credential is ever written into this file.
DEFAULT_DSN="@@DEFAULT_DSN@@"
DSN="${DSN:-${@@TARGET_ENV@@:-$DEFAULT_DSN}}"

say()  { printf "\\n\\033[1m==> %s\\033[0m\\n" "$*"; }
info() { printf "    %s\\n" "$*"; }

step_index() {
  local want="$1" i
  for i in "${!STEPS[@]}"; do
    [[ "${STEPS[$i]}" == "$want" ]] && { echo "$i"; return 0; }
  done
  echo "unknown step: $want" >&2
  return 1
}

FIRST=0; LAST=$(( ${#STEPS[@]} - 1 ))
[[ -n "$START_AT"   ]] && FIRST="$(step_index "$START_AT")"
[[ -n "$STOP_AFTER" ]] && LAST="$(step_index "$STOP_AFTER")"

should_run() {
  local i; i="$(step_index "$1")"
  (( i >= FIRST && i <= LAST ))
}

CURRENT_STEP=startup
trap 'rc=$?; printf "\\n\\033[31mFAILED\\033[0m at step: %s (exit %d)\\n" \\
  "$CURRENT_STEP" "$rc" >&2; exit $rc' ERR

psql_do()  { psql "$DSN" -v ON_ERROR_STOP=1 -q "$@"; }
psql_val() { psql "$DSN" -v ON_ERROR_STOP=1 -At -c "$1"; }

###############################################################################

step_preflight() {
  say "Preflight"

  [[ -n "${DSN:-}" ]] || { echo "DSN is not set. See the header of this script." >&2; exit 2; }

  local missing=0 t
  for t in psql dbworkload python3; do
    if ! command -v "$t" >/dev/null 2>&1; then echo "missing required tool: $t" >&2; missing=1; fi
  done
  (( missing == 0 )) || exit 2

  # workload.py needs psycopg, and "python3" on PATH is often not the
  # interpreter that has it. Take it out of dbworkload's shebang: dbworkload's
  # postgres driver depends on psycopg, so that environment is guaranteed.
  if [[ -z "${PYTHON:-}" ]]; then
    local dbw shebang
    dbw="$(pyenv which dbworkload 2>/dev/null || command -v dbworkload)"
    shebang="$(head -1 "$dbw" 2>/dev/null || true)"
    if [[ "$shebang" == '#!'/* ]]; then
      PYTHON="${shebang#\\#!}"
    else
      PYTHON="$(command -v python3)"
    fi
  fi
  if ! "$PYTHON" -c "import psycopg" >/dev/null 2>&1; then
    echo "$PYTHON cannot import psycopg, which workload.py requires." >&2
    echo "Set PYTHON to an interpreter that has it." >&2
    exit 2
  fi

  [[ -f "$KIT/$YAML" ]] || { echo "missing $KIT/$YAML" >&2; exit 2; }

  # Pull the database out of the DSN and build an admin DSN pointed elsewhere
  # so CREATE DATABASE has somewhere to run. search_path goes into the URI as a
  # connection default: dbworkload calls a workload's setup() once per thread,
  # so a connection reopened after an error never gets a SET again and every
  # later statement fails with a misleading "relation does not exist".
  eval "$(DSN="$DSN" ADMIN_DB="$ADMIN_DB" SCHEMA_NAME="$SCHEMA_NAME" "$PYTHON" - <<'PY'
import os, shlex, urllib.parse as u

dsn = os.environ["DSN"]
p = u.urlparse(dsn)
db = p.path.lstrip("/")
if not db:
    raise SystemExit("DSN has no database in its path")

q = u.parse_qs(p.query, keep_blank_values=True)
if "options" not in q:
    # No space between -c and the setting. dbworkload rebuilds this URI with
    # parse_qs + urlencode when it stamps application_name, which turns a space
    # into "+", and libpq decodes %XX but not "+". "-csearch_path=x" survives
    # that round trip; "-c search_path=x" does not.
    q["options"] = ["-csearch_path=%s" % os.environ["SCHEMA_NAME"]]
query = u.urlencode(q, doseq=True, quote_via=u.quote, safe="/")

print("TARGET_DB=%s" % shlex.quote(db))
print("DSN=%s" % shlex.quote(u.urlunparse(p._replace(query=query))))
print("ADMIN_DSN=%s" % shlex.quote(
    u.urlunparse(p._replace(path="/" + os.environ["ADMIN_DB"], query=query))))
PY
)"
  export DSN

  info "kit         $KIT"
  info "csv dir     $CSV_DIR"
  info "database    $TARGET_DB"
  info "schema      $SCHEMA_NAME"
  info "python      $PYTHON"
  info "steps       ${STEPS[*]:$FIRST:$((LAST-FIRST+1))}"
  [[ -n "${PGPASSWORD:-}" ]] \\
    || info "note        PGPASSWORD is unset; the DSN must carry its own credentials"
}

step_database() {
  say "Database"
  if (( RECREATE )); then
    if (( ! ASSUME_YES )); then
      printf "    This DROPS database %s and everything in it.\\n" "$TARGET_DB"
      read -r -p "    Type the database name to confirm: " confirm
      [[ "$confirm" == "$TARGET_DB" ]] || { echo "aborted" >&2; exit 1; }
    fi
    info "dropping $TARGET_DB"
    psql "$ADMIN_DSN" -v ON_ERROR_STOP=1 -q -c "DROP DATABASE IF EXISTS \\"$TARGET_DB\\" CASCADE"
  fi
  info "ensuring $TARGET_DB exists"
  psql "$ADMIN_DSN" -v ON_ERROR_STOP=1 -q -c "CREATE DATABASE IF NOT EXISTS \\"$TARGET_DB\\""
}

step_schema() {
  say "Schema"
  if [[ -z "$SCHEMA_FILE" ]]; then
    info "no --schema-file given, skipping (the schema must already exist)"
  elif (( LENIENT_SCHEMA )); then
    psql "$DSN" -q -f "$SCHEMA_FILE" || info "continuing past schema errors (--lenient-schema)"
  else
    psql_do -f "$SCHEMA_FILE"
  fi

  info "verifying the tables this kit loads"
  local want missing
  want="$(printf "'%s'," "${TABLES[@]}")"
  missing="$(psql_val "
    SELECT string_agg(t, ', ')
      FROM unnest(ARRAY[${want%,}]) AS t
     WHERE NOT EXISTS (
       SELECT 1 FROM information_schema.tables
        WHERE table_schema = '$SCHEMA_NAME' AND table_name = t)")"
  [[ -z "$missing" ]] || { echo "missing tables: $missing" >&2; exit 1; }
  info "all ${#TABLES[@]} tables present"
}

step_bootstrap() {
  say "Bootstrap"
  if (( ! ALLOW_DIRTY )); then
    local populated
    populated="$(psql_val "SELECT 1 FROM $SCHEMA_NAME.${TABLES[0]} LIMIT 1")"
    if [[ -n "$populated" ]]; then
      echo "$SCHEMA_NAME.${TABLES[0]} already has rows." >&2
      echo "Loading again would append. Use --recreate-database for a clean build," >&2
      echo "--start-at to resume, or --allow-dirty to proceed anyway." >&2
      exit 1
    fi
  fi
  "$PYTHON" "$KIT/workload.py" bootstrap "$DSN"
}

step_generate() {
  say "Generate"
  local existing=0
  [[ -d "$CSV_DIR" ]] && existing="$(find "$CSV_DIR" -name '*.tsv' -type f | wc -l | tr -d ' ')"
  if (( existing > 0 && ! REGENERATE )); then
    info "$existing TSV files already in $CSV_DIR, skipping (use --regenerate)"
    return 0
  fi
  info "generating TSVs with -x $GEN_PROCS"
  # From the kit directory: the yaml's `type: custom` paths are relative to it.
  (cd -- "$KIT" && dbworkload util csv -i "$KIT/$YAML" -x "$GEN_PROCS" -o "$CSV_DIR")
  info "$(find "$CSV_DIR" -name '*.tsv' -type f | wc -l | tr -d ' ') files written"
}

step_load() {
  say "Load"
  local t files
  for t in "${TABLES[@]}"; do
    # shellcheck disable=SC2206
    files=( "$CSV_DIR/$SCHEMA_NAME.$t."*.tsv )
    [[ -e "${files[0]}" ]] || { echo "no TSV files for $t in $CSV_DIR" >&2; exit 1; }
    info "$t (${#files[@]} files)"
    cat -- "${files[@]}" | psql "$DSN" -v ON_ERROR_STOP=1 -q \\
      -c "\\copy $SCHEMA_NAME.$t FROM STDIN WITH (FORMAT csv, DELIMITER E'\\t', NULL '')"
  done
}

step_finalize() {
  say "Finalize"
  "$PYTHON" "$KIT/workload.py" finalize "$DSN"
}

step_validate() {
  say "Validate"
  # A bulk path may not enforce foreign keys while it loads, and may leave them
  # marked valid afterwards, so a file missed during the load is silent
  # corruption. Re-validating turns that into an error.
  local constraints
  constraints="$(psql_val "
    SELECT string_agg(format('%I.%I|%I', n.nspname, c.relname, k.conname), E'\\n')
      FROM pg_constraint k
      JOIN pg_class c ON c.oid = k.conrelid
      JOIN pg_namespace n ON n.oid = c.relnamespace
     WHERE k.contype = 'f' AND n.nspname = '$SCHEMA_NAME'")"
  if [[ -z "$constraints" ]]; then
    info "no foreign keys in $SCHEMA_NAME"
    return 0
  fi
  local line table constraint
  while IFS='|' read -r table constraint; do
    [[ -n "$table" ]] || continue
    info "$table $constraint"
    psql_do -c "ALTER TABLE $table VALIDATE CONSTRAINT \\"$constraint\\"" \\
      || { echo "foreign key $constraint did not validate; the load is incomplete" >&2; exit 1; }
  done <<< "$constraints"
}

step_refresh() {
  say "Refresh statistics"
  # The reproduction database was just bulk loaded, so the planner has nothing
  # to work with until its statistics are built.
  info "refreshing planner statistics on $TARGET_DB"
  psql_do -c "ANALYZE"
}

step_run() {
  say "Run"
  # A stub workload raises on every transaction, and dbworkload carries on: it
  # logs the error, sleeps, retries, and exits 0 having done nothing. So the
  # stub is refused here, and a run that completes nothing is a failure.
  if grep -Eq '^WORKLOAD_IS_STUB[[:space:]]*=[[:space:]]*True' "$KIT/workload.py" ||
     { ! grep -Eq '^WORKLOAD_IS_STUB' "$KIT/workload.py" &&
       grep -q 'THIS FILE IS A STUB' "$KIT/workload.py"; }; then
    echo "$KIT/workload.py is still a stub (WORKLOAD_IS_STUB = True)," >&2
    echo "so a run would do nothing." >&2
    echo "Implement loop() and set the flag to False, or regenerate the kit from a bundle" >&2
    echo "that carries pg_stat_statements to get a drafted workload." >&2
    exit 1
  fi

  # Stats from a run shorter than its warmup would be empty, and an empty
  # report reads as a run that did nothing.
  local delay="$DELAY_STATS"
  (( delay < DURATION )) || delay=0

  info "$CONCURRENCY workers, ${DURATION}s, ${delay}s excluded from stats"
  local log
  log="$(mktemp)"
  dbworkload run \\
    -w "$KIT/workload.py" \\
    --uri "$DSN" \\
    --driver postgres \\
    -c "$CONCURRENCY" \\
    -d "$DURATION" \\
    -r "$RAMP" \\
    --delay-stats "$delay" \\
    -a "$APP_NAME" \\
    -s \\
    --args "$WORKLOAD_ARGS" 2>&1 | tee "$log"

  # tot_ops is the second number after the label on the last __cycle__ row. A
  # worker whose every transaction fails never finishes a cycle, so there is no
  # such row at all.
  local total
  total="$(awk '/__cycle__/ {
      sub(/.*__cycle__/, ""); n = 0
      while (match($0, /[0-9][0-9,]*/)) {
        n++; v = substr($0, RSTART, RLENGTH); $0 = substr($0, RSTART + RLENGTH)
        if (n == 2) { gsub(/,/, "", v); t = v }
      }
    } END { print t + 0 }' "$log")"
  rm -f "$log"
  if (( total == 0 )); then
    echo "the workload ran but completed no transaction; every one failed" >&2
    echo "(see the errors above)" >&2
    exit 1
  fi
  info "$total transactions completed"
}

###############################################################################

CURRENT_STEP=preflight
step_preflight

for s in "${STEPS[@]}"; do
  [[ "$s" == preflight ]] && continue
  should_run "$s" || continue
  CURRENT_STEP="$s"
  "step_$s"
done

printf "\\n\\033[32mDone.\\033[0m\\n"
'''


EMIT_README = '''\
# Generation kit for `@@SCHEMA@@`

Generated by dbprofiler @@TOOL_VERSION@@ from a profile bundle. Every name here
was read out of that bundle.

| File | What it is |
| --- | --- |
| `@@SCHEMA_SQL@@` | CockroachDB schema, one section per table, with index recommendations |
| `@@YAML@@` | the generation definition. Output, not source -- see `gen_yaml.py` |
| `gen_yaml.py` | rebuilds the definition from the bundle |
| `keys.py` | derived. Generators for keys that span tables |
| `distributions.py` | draws columns from most-common values and histograms |
| `workload.py` | @@WORKLOAD_STATUS@@ Workload, plus bootstrap and finalize |
| `gen_import.py` | emits `IMPORT INTO`, in foreign-key order |
| `reproduce.sh` | driver: schema, bootstrap, generate, load, finalize, validate, refresh, run |

## Quick start

```bash
export DSN='postgresql://host:26257/reproduction'
export PGUSER=someone
read -rs PGPASSWORD && export PGPASSWORD

./reproduce.sh --stop-after load        # build the dataset
./reproduce.sh --start-at run           # then run the workload against it
```

`--start-at` and `--stop-after` make each step independently re-runnable. The
run step refuses a `workload.py` whose `WORKLOAD_IS_STUB` is still `True`, and
fails a run that completes no transaction.

## What was derived

@@DERIVED@@

Column shape is derived one column at a time, which is all per-column
statistics support:

- **Type** from the declared type.
- **Shape** for numbers, dates, timestamps and enumerable text from the
  histogram, through `distributions.py`: a most-common value at its recorded
  share of the non-null rows, otherwise a value from an equi-depth bucket chosen
  uniformly -- so skew and the tail past the most-common list survive.
- **Value frequencies** from the most-common value list. Those frequencies count
  nulls, but the generator applies `null_pct` separately, so they are
  renormalized over the non-null rows first. A column with no histogram keeps
  the plain generators, its range taken from whatever bounds there are.
- **Null fraction** straight from the statistics.
- **Width** from the declared length where the type has one, otherwise from the
  observed average.
- **Row counts** from the planner's estimate, divided by the scale factor and
  floored to a multiple of the process count.

Each column's seed is a hash of its schema, table and name, so two runs over
one bundle produce the same definition and adding a column does not renumber
the others.

## What still needs judgment -- TODO

The three things below cannot be derived from per-column statistics. They are
emitted as stubs rather than guesses, because a plausible-looking wrong answer
here is worse than an obvious gap.

@@KEYS_TODO@@

2. **TODO: which most-common values are a vocabulary** (`@@YAML@@`). Values are
   reproduced verbatim. That is right for a closed vocabulary -- statuses,
   types, enumerations the schema's constraints and the workload's predicates
   are written against. It is wrong for identifiers, hostnames, account numbers
   and anything else that is really data: those should be replaced with
   synthetic values of the same shape, width and cardinality, and the bundle's
   own documentation warns that these values came from the source.

@@WORKLOAD_TODO@@

@@FLAGGED@@

## Things that will bite

- **`-x` is part of the data definition.** This kit was generated for
  `-x @@PROCS@@`. dbworkload derives one sub-seed per generation process from
  it, so the same definition generated with a different `-x` is different data,
  and any key design in `keys.py` is keyed on it. `reproduce.sh` hard-codes the
  matching value.
- **A bulk import may not enforce foreign keys**, and may leave them marked
  valid afterwards -- so a file missed during a load is silent corruption rather
  than an error. The `validate` step re-validates every foreign key; do not skip
  it.
- **Importing appends.** Truncate before retrying a load that failed partway.
- **`NULL ''` means empty strings arrive as NULL.** If the schema distinguishes
  an empty string from NULL, correct it in `finalize`.
'''


# ------------------------------------------------------- CockroachDB DDL ---
# A schema for the reproduction, synthesized from the contract rather than
# translated from the dump. profile.json already carries column types,
# nullability, index key order and direction, STORING payloads, foreign keys
# and sequences; recovering the same thing by parsing pg_dump text would be
# strictly less reliable. What the contract cannot express is listed in the
# emitted header and flagged in place -- never dropped quietly.

CRDB_TYPES = {
    # Width is part of the type. CockroachDB's bare INT is 8 bytes, so mapping
    # `integer` to it would silently widen every such column.
    "smallint": "INT2", "int2": "INT2",
    "integer": "INT4", "int4": "INT4",
    "bigint": "INT8", "int8": "INT8",
    "real": "FLOAT4", "float4": "FLOAT4",
    "double precision": "FLOAT8", "float8": "FLOAT8",
    "boolean": "BOOL", "bool": "BOOL",
    "text": "STRING", "character varying": "STRING",
    "bytea": "BYTES",
    "json": "JSONB", "jsonb": "JSONB",
    "uuid": "UUID",
    "date": "DATE",
    "interval": "INTERVAL",
    "inet": "INET",
    "numeric": "DECIMAL", "decimal": "DECIMAL",
    "timestamp without time zone": "TIMESTAMP",
    "timestamp with time zone": "TIMESTAMPTZ",
    "time without time zone": "TIME",
    "time with time zone": "TIMETZ",
}

_PARAMETERIZED = {
    "character varying": "VARCHAR",
    "varchar": "VARCHAR",
    "character": "CHAR",
    "char": "CHAR",
    "numeric": "DECIMAL",
    "decimal": "DECIMAL",
}


def _crdb_mapped(data_type: str) -> tuple[str, bool]:
    """Return (CockroachDB spelling, whether the mapping is known)."""
    raw = str(data_type).strip()
    low = raw.lower()

    if low.endswith("[]"):
        element, known = _crdb_mapped(raw[:-2])
        return element + "[]", known

    match = _VARCHAR_LENGTH.search(low)
    if match:
        base = low[: match.start()].strip()
        if base in _PARAMETERIZED:
            args = match.group(0)
            return _PARAMETERIZED[base] + args.replace(" ", ""), True

    if low in CRDB_TYPES:
        return CRDB_TYPES[low], True
    return raw, False


def crdb_type(data_type: str) -> str:
    """Map a PostgreSQL declared type to its CockroachDB spelling."""
    return _crdb_mapped(data_type)[0]


def _key_columns(index: dict) -> list:
    return [c["name"] for c in index.get("columns", ()) if c.get("is_key", True)]


def _storing_columns(index: dict) -> list:
    return [c["name"] for c in index.get("columns", ()) if not c.get("is_key", True)]


def _reproducible(index: dict) -> bool:
    """Whether the contract holds enough to recreate this index.

    A partial index's predicate and an expression key's expression are both
    recorded only as flags -- the text lives in schema.sql. Emitting such an
    index without them would create something subtly different from the source
    and call it a reproduction.
    """
    if index.get("is_partial") or index.get("has_expressions"):
        return False
    return all(name for name in _key_columns(index))


def index_recommendations(table: dict, indexes, relationships) -> list:
    """Index advice for one table, derived from the profile alone.

    Structural only. Whether an index is ever *scanned* lives in
    observations/pg_stat_indexes.csv rather than in the contract, so "never
    used, consider dropping" is deliberately not among these.

    Returning nothing is the common case and the intended one: advice that
    appears on every table is advice nobody reads.
    """
    name = table["name"]
    rows = int(float(table.get("row_count_estimate") or 0))
    columns = {c["name"]: c for c in table.get("columns", ())}
    mine = [i for i in indexes if i.get("table") == name]
    # Compare only indexes the contract fully describes. A partial index is not
    # a duplicate of an unfiltered one on the same columns -- its predicate is
    # the difference -- and an expression index's key is not the column it was
    # derived from. Judging either by its column list alone produces advice
    # that is confidently wrong, which is worse than none.
    comparable = [i for i in mine if _reproducible(i)]
    out = []

    # A foreign key with no index behind it. Neither PostgreSQL nor CockroachDB
    # creates one, so the join -- and every cascading delete on the parent --
    # scans the child.
    leading = [tuple(_key_columns(i)) for i in comparable]
    for relationship in relationships:
        if relationship.get("child_table") != name:
            continue
        child = tuple(relationship.get("child_columns") or ())
        if not child:
            continue
        covered = any(tuple(keys[: len(child)]) == child for keys in leading if keys)
        if not covered:
            out.append(
                "no index on ({cols}), the key of {fk}: joins to {parent} and any "
                "cascade from it scan this table. "
                "CREATE INDEX ON {schema}.{table} ({cols});".format(
                    cols=", ".join(child),
                    fk=relationship.get("constraint_name", "a foreign key"),
                    parent=relationship.get("parent_table", "the parent"),
                    schema=table["schema"],
                    table=name,
                )
            )

    # Duplicates and prefixes. An index whose keys are the opening of another's
    # is served by that other one; keeping it costs writes and space.
    for a in comparable:
        ka = _key_columns(a)
        if not ka or a.get("is_primary"):
            continue
        for b in comparable:
            if a is b or b.get("is_primary"):
                continue
            kb = _key_columns(b)
            if ka == kb and a["name"] < b["name"]:
                out.append(
                    f"{a['name']} and {b['name']} are duplicates on "
                    f"({', '.join(ka)}); drop one."
                )
            elif len(ka) < len(kb) and kb[: len(ka)] == ka:
                out.append(
                    f"{a['name']} ({', '.join(ka)}) is a prefix of "
                    f"{b['name']} ({', '.join(kb)}); {b['name']} already serves it."
                )
                break

    # A primary key that only ever increases puts every insert on one range.
    primary = next((i for i in mine if i.get("is_primary")), None)
    if primary:
        keys = _key_columns(primary)
        lead = columns.get(keys[0]) if keys else None
        if lead is not None:
            monotonic = bool(lead.get("identity")) or "nextval" in str(
                lead.get("default_expression") or ""
            )
            correlation = lead.get("correlation")
            if not monotonic and str(lead.get("data_type", "")).startswith(("timestamp", "date")):
                monotonic = correlation is not None and abs(float(correlation)) > 0.99
            if monotonic:
                out.append(
                    f"the primary key leads with {keys[0]}, which only increases: every "
                    "insert lands on the last range. Consider a hash-sharded primary "
                    f"key -- PRIMARY KEY ({', '.join(keys)}) USING HASH -- or a "
                    "non-sequential key."
                )

    for index in comparable:
        keys = _key_columns(index)
        if not keys or not keys[0]:
            continue
        lead = columns.get(keys[0])
        if lead is None:
            continue
        if lead.get("null_fraction") is not None and float(lead["null_fraction"]) >= 1.0:
            out.append(
                f"{index['name']} leads with {keys[0]}, which is null in every "
                "profiled row; the index cannot select anything."
            )
            continue
        if index.get("is_unique") or index.get("is_primary"):
            continue
        distinct = lead.get("distinct_estimate")
        if distinct is not None and rows >= 1000:
            if 1 <= float(distinct) <= max(2.0, rows * 0.0001):
                out.append(
                    f"{index['name']} leads with {keys[0]}, which has about "
                    f"{int(float(distinct)):,} distinct values over {rows:,} rows; a scan "
                    "may beat it."
                )
    return out


def render_crdb_schema(schema, tables, indexes, relationships, sequences, order,
                       identity_starts=None) -> str:
    """Render a CockroachDB schema grouped one section per table."""
    by_name = {t["name"]: t for t in tables}
    lines = [
        "-- CockroachDB schema for the reproduction, generated by dbprofiler "
        f"{VERSION}.",
        "--",
        "-- One section per table: its columns, primary key, indexes, foreign keys and",
        "-- index recommendations together, rather than split by kind the way a dump is.",
        "-- Tables are in foreign-key order, so this file applies top to bottom.",
        "--",
        "-- This is the schema for a REPRODUCTION, not a migration of the source. It is",
        "-- synthesized from profile.json, which does not carry everything a schema has.",
        "-- Absent here, and present in the bundle's schema.sql, which stays the source",
        "-- of truth:",
        "--",
        "--   * CHECK constraints -- not collected at all",
        "--   * the predicate of a partial index, and the expression of an expression",
        "--     index: each such index is emitted commented out, by name",
        "--   * triggers, views, comments, partitioning",
        "--   * column DEFAULT expressions, omitted on purpose: a PostgreSQL default",
        "--     often does not parse here, and the loaded data supplies every value.",
        "--     Identity columns are the exception: the source's inserts omit them, so",
        "--     they are kept, BY DEFAULT so the load can supply values, and starting",
        "--     past the keys the kit generates",
        "",
    ]

    # The namespace has to exist before anything in it. A kit applied to a newly
    # created database would otherwise fail on the first CREATE TABLE, which is
    # exactly the moment it is most likely to be run.
    lines.append(f"CREATE SCHEMA IF NOT EXISTS {schema};")
    lines.append("")

    for sequence in sequences or ():
        lines.append(
            "CREATE SEQUENCE IF NOT EXISTS {s}.{n} START {start} INCREMENT {inc};".format(
                s=schema, n=sequence.get("name"),
                start=sequence.get("start", 1), inc=sequence.get("increment", 1),
            )
        )
    if sequences:
        lines.append("")

    rule = "-- " + "-" * 72
    for table_name in order:
        table = by_name[table_name]
        mine = [i for i in indexes if i.get("table") == table_name]
        rows = int(float(table.get("row_count_estimate") or 0))
        size = int(float(table.get("size_bytes") or 0))

        lines.append(rule)
        lines.append(f"-- {schema}.{table_name}")
        lines.append(f"--   {rows:,} rows, {size / 1024 / 1024:,.1f} MB in the source")
        lines.append(rule)

        body = []
        width = max((len(c["name"]) for c in table.get("columns", ())), default=1)
        for column in sorted(table.get("columns", ()), key=lambda c: c.get("ordinal", 0)):
            spelling, known = _crdb_mapped(column["data_type"])
            null = "NULL" if column.get("is_nullable", True) else "NOT NULL"
            if column.get("identity"):
                start = (identity_starts or {}).get((table_name, column["name"]), 1)
                null += f" GENERATED BY DEFAULT AS IDENTITY (START WITH {start})"
            note = ""
            if not known:
                note = f"  -- review: no CockroachDB mapping for {column['data_type']!r}"
            body.append(f"    {column['name']:<{width}} {spelling} {null},{note}")

        primary = next((i for i in mine if i.get("is_primary")), None)
        if primary and _reproducible(primary):
            keys = ", ".join(
                f"{c['name']} {'DESC' if c.get('descending') else 'ASC'}"
                for c in primary["columns"] if c.get("is_key", True)
            )
            body.append(f"    CONSTRAINT {primary['name']} PRIMARY KEY ({keys})")
        else:
            body[-1] = body[-1].replace(",  --", "  --", 1)
            if body[-1].rstrip().endswith(","):
                body[-1] = body[-1].rstrip()[:-1]

        lines.append(f"CREATE TABLE {schema}.{table_name} (")
        lines.extend(body)
        lines.append(");")
        lines.append("")

        for index in sorted(mine, key=lambda i: i["name"]):
            if index.get("is_primary"):
                continue
            unique = "UNIQUE " if index.get("is_unique") else ""
            if not _reproducible(index):
                why = "a WHERE predicate" if index.get("is_partial") else "an expression key"
                lines.append(f"-- {index['name']} has {why}, which profile.json does not")
                lines.append("-- carry. Copy it from schema.sql:")
                lines.append(
                    f"-- CREATE {unique}INDEX {index['name']} ON {schema}.{table_name} (...);"
                )
                lines.append("")
                continue
            keys = ", ".join(
                f"{c['name']} {'DESC' if c.get('descending') else 'ASC'}"
                for c in index["columns"] if c.get("is_key", True)
            )
            storing = _storing_columns(index)
            tail = f" STORING ({', '.join(storing)})" if storing else ""
            lines.append(
                f"CREATE {unique}INDEX {index['name']} ON {schema}.{table_name} ({keys}){tail};"
            )
        if any(not i.get("is_primary") for i in mine):
            lines.append("")

        for relationship in relationships:
            if relationship.get("child_table") != table_name:
                continue
            lines.append(
                "ALTER TABLE {s}.{t} ADD CONSTRAINT {c}\n"
                "    FOREIGN KEY ({child}) REFERENCES {s}.{parent} ({pcols});".format(
                    s=schema, t=table_name, c=relationship.get("constraint_name"),
                    child=", ".join(relationship.get("child_columns") or ()),
                    parent=relationship.get("parent_table"),
                    pcols=", ".join(relationship.get("parent_columns") or ()),
                )
            )
            lines.append("")

        advice = index_recommendations(table, indexes, relationships)
        if advice:
            lines.append("-- Index recommendations")
            for item in advice:
                wrapped = textwrap.wrap(item, 74)
                lines.append(f"--   * {wrapped[0]}")
                lines.extend(f"--     {part}" for part in wrapped[1:])
            lines.append("")

    return "\n".join(lines) + "\n"


# ------------------------------------------------------------------- build ---


@dataclass(frozen=True)
class Kit:
    """A generated kit, held in memory until it is written.

    Built whole before anything reaches disk, so a failure part way through
    derivation leaves no half-written directory for someone to mistake for a
    complete one.
    """

    schema: str
    entries: tuple[tuple[str, str], ...]

    @property
    def files(self) -> dict:
        return dict(self.entries)


def kit_schemas(profile: dict) -> list[str]:
    """Schemas in the bundle that actually have tables, in a stable order."""
    return sorted({t["schema"] for t in profile.get("tables", ())})


def _fan_out_table(relationships, schema: str) -> str:
    rows = []
    for relationship in sorted(
        relationships or (),
        key=lambda r: (r.get("child_table", ""), r.get("constraint_name", "")),
    ):
        if relationship.get("child_schema") != schema:
            continue
        fan_out = relationship.get("fan_out") or {}
        mean = fan_out.get("mean")
        floor = fan_out.get("parent_mean")
        if mean and floor:
            # The true children-per-referenced-parent lies between the two:
            # sampled n_distinct undercounts a skewed key, inflating `mean`.
            mean_text = (
                f"{float(floor):.2f} per parent row; at most {float(mean):.2f} "
                "per referenced parent"
            )
        elif mean:
            mean_text = f"{float(mean):.2f} children per parent"
        else:
            mean_text = "fan-out unknown"
        rows.append(
            "    {child}.{child_cols} -> {parent}.{parent_cols}  ({mean})".format(
                child=relationship.get("child_table", "?"),
                child_cols=",".join(relationship.get("child_columns") or ()),
                parent=relationship.get("parent_table", "?"),
                parent_cols=",".join(relationship.get("parent_columns") or ()),
                mean=mean_text,
            )
        )
    return "\n".join(rows) if rows else "    (none in this schema)"


def _derived_summary(tables, order, scale: int, procs: int) -> str:
    lines = [
        "| Table | Source estimate | Generated | Columns |",
        "| --- | ---: | ---: | ---: |",
    ]
    by_name = {t["name"]: t for t in tables}
    for name in order:
        table = by_name[name]
        source = int(float(table.get("row_count_estimate") or 0))
        lines.append(
            "| `{name}` | {source:,} | {count:,} | {columns} |".format(
                name=name,
                source=source,
                count=scaled_row_count(source, scale, procs),
                columns=len(table.get("columns", ())),
            )
        )
    lines.append("")
    lines.append(f"Scale factor {scale}, generated for `-x {procs}`.")
    return "\n".join(lines)


# Generators whose output is unique in practice. Everything else draws from a
# range and will collide, which a UNIQUE or PRIMARY KEY column will not forgive.
UNIQUE_CAPABLE = frozenset({"uuid"})


def _unique_column_warnings(tables, indexes, plan=None) -> list:
    """Unique columns that no built-in generator can actually keep unique.

    dbworkload has no sequence generator: `integer` draws from a range, so a
    single-column integer primary key collides as soon as the table is bigger
    than the range -- and the collision surfaces as a failed load, long after
    the kit looked fine. Saying it here is the difference between a TODO and a
    wasted load.
    """
    out = []
    by_table = {t["name"]: t for t in tables}
    for index in indexes:
        if not (index.get("is_primary") or index.get("is_unique")):
            continue
        table = by_table.get(index.get("table"))
        if table is None:
            continue
        keys = [c["name"] for c in index.get("columns", ()) if c.get("is_key", True)]
        columns = {c["name"]: c for c in table.get("columns", ())}
        for name in keys:
            column = columns.get(name)
            if column is None or (plan and (table["name"], name) in plan):
                continue
            kind, _ = column_generator(column)
            if kind in UNIQUE_CAPABLE:
                continue
            what = "primary key" if index.get("is_primary") else "unique index"
            out.append(
                f"- `{table['name']}.{name}` is part of {index['name']}, a {what}, but "
                f"generates as `{kind}`, which draws from a range and will repeat. The "
                "load will stop on a duplicate key. This column needs `keys.py`."
            )
            break
    return out


def _flagged_columns(tables) -> str:
    flagged = []
    for table in tables:
        for column in table.get("columns", ()):
            data_type = str(column["data_type"]).lower()
            if data_type.endswith("[]"):
                flagged.append(
                    f"- `{table['name']}.{column['name']}` is `{column['data_type']}`. "
                    f"It generates arrays of {DEFAULT_ARRAY_ELEMENTS} elements: nothing in "
                    "the statistics records how long the source arrays were, so the length "
                    "is an assumption. Adjust `array:` in the yaml if it matters."
                )
            elif not column.get("is_supported", True):
                flagged.append(
                    f"- `{table['name']}.{column['name']}` is `{column['data_type']}`, "
                    "which the bundle marks as having no direct CockroachDB equivalent."
                )
    if not flagged:
        return ""
    return "### Columns that need a second look\n\n" + "\n".join(flagged) + "\n"


def _keys_readme(plan: dict, unsupported: list) -> str:
    """The README's keys item: what keys.py derived, and what it left out."""
    keys = sum(1 for a in plan.values() if a["role"] == "key")
    refs = len(plan) - keys
    text = (
        f"1. **Keys that span tables** (`keys.py`) -- derived: {keys} key column(s) "
        f"and {refs} foreign key(s) generate from keys.py, so keys are unique and\n"
        "   every reference names a generated parent, with the hottest parents\n"
        "   keeping their share."
    )
    if unsupported:
        text += (
            " **TODO:** these are still generated independently and can fail the\n"
            "   load or leave joins empty:\n\n"
            + "\n".join(f"   - {u}" for u in unsupported)
        )
    return text


def _flagged_section(tables, indexes, plan=None) -> str:
    parts = []
    unique = _unique_column_warnings(tables, indexes, plan)
    if unique:
        parts.append(
            "### Unique columns that will collide -- TODO\n\n"
            + "\n".join(unique)
            + "\n"
        )
    columns = _flagged_columns(tables)
    if columns:
        parts.append(columns)
    return "\n".join(parts)


# ------------------------------------------------------------ workload draft ---
# pg_stat_statements records every statement shape the source ran, with its call
# count, and normalizes literals to $n placeholders. A shape whose placeholders
# can each be tied to a column -- `col = $1`, `col IN ($2, $3)`, a position in an
# INSERT's column list -- can run against the reproduction with values sampled
# from the rows already loaded there, so a read finds rows and a write lands on
# real keys. Anything that cannot be bound that way is reported by name, with a
# reason, rather than guessed at: the draft is a starting point a person
# reviews, and a list of what it left out is the most useful part of that.

# Shapes in a draft, busiest first. Past this the long tail is listed, not drafted.
DRAFT_MAX_SHAPES = 25

# Rows each worker samples per bound column when the workload starts. No ORDER
# BY: a random sample would sort the whole table, and the first rows of an index
# are a cheap, adequate pool for a draft.
DRAFT_SAMPLE_ROWS = 1000

# Characters of statement text quoted when a shape is listed as not modeled.
DRAFT_EXCERPT_CHARS = 160

# The value a LIMIT or OFFSET placeholder runs with.
DRAFT_CONSTANTS = {"limit": 10, "offset": 0, "fetch": 10}

_DRAFT_IDENT = r'(?:"(?:[^"]|"")+"|[A-Za-z_][A-Za-z0-9_$]*)'
_DRAFT_CAST = r"(?:\s*::\s*[A-Za-z_][\w]*(?:\s*\([\d\s,]*\))?(?:\[\])?)*"
_DRAFT_PARAM = rf"\$(\d+){_DRAFT_CAST}"
_DRAFT_COLUMN = rf"(?:({_DRAFT_IDENT})\s*\.\s*)?({_DRAFT_IDENT})"
_DRAFT_OP = r"(?:=|<>|!=|<=|>=|<|>|(?:not\s+)?i?like)"

_DRAFT_KIND = re.compile(r"^\s*(select|insert|update|delete)\b", re.IGNORECASE)
_DRAFT_TABLE = re.compile(
    rf"\b(?:from|join|into|update)\s+(?:only\s+)?"
    rf"({_DRAFT_IDENT}(?:\s*\.\s*{_DRAFT_IDENT})?)"
    rf"(?:\s+(?:as\s+)?({_DRAFT_IDENT}))?",
    re.IGNORECASE,
)
_DRAFT_COLUMN_OP_PARAM = re.compile(
    rf"(?<![\w.$]){_DRAFT_COLUMN}\s*{_DRAFT_OP}\s*{_DRAFT_PARAM}", re.IGNORECASE
)
_DRAFT_PARAM_OP_COLUMN = re.compile(
    rf"{_DRAFT_PARAM}\s*{_DRAFT_OP}\s*{_DRAFT_COLUMN}(?![\w(])", re.IGNORECASE
)
_DRAFT_COLUMN_ARITH_PARAM = re.compile(
    rf"(?<![\w.$]){_DRAFT_COLUMN}\s*[-+*/]\s*{_DRAFT_PARAM}", re.IGNORECASE
)
_DRAFT_PARAM_ARITH_COLUMN = re.compile(
    rf"{_DRAFT_PARAM}\s*[-+*/]\s*{_DRAFT_COLUMN}(?![\w(])", re.IGNORECASE
)
_DRAFT_BETWEEN = re.compile(
    rf"(?<![\w.$]){_DRAFT_COLUMN}\s+(?:not\s+)?between\s+{_DRAFT_PARAM}\s+and\s+{_DRAFT_PARAM}",
    re.IGNORECASE,
)
_DRAFT_IN_LIST = re.compile(
    rf"(?<![\w.$]){_DRAFT_COLUMN}\s+(?:not\s+)?in\s*\(((?:\s*{_DRAFT_PARAM}\s*,?)+)\)",
    re.IGNORECASE,
)
_DRAFT_CONSTANT = re.compile(
    rf"\b(limit|offset|fetch\s+(?:first|next))\s+{_DRAFT_PARAM}", re.IGNORECASE
)
_DRAFT_INSERT = re.compile(
    rf"^\s*insert\s+into\s+{_DRAFT_IDENT}(?:\s*\.\s*{_DRAFT_IDENT})?\s*\(([^)]*)\)\s*"
    rf"values\s*(.+?)(?:\s+on\s+conflict\b.*|\s+returning\b.*)?$",
    re.IGNORECASE | re.DOTALL,
)
_DRAFT_ANY_PARAM = re.compile(r"\$(\d+)")
# A trailing row-locking clause. Its `UPDATE` and its `OF alias` are not a table
# reference, so table scanning runs on the text with this removed.
_DRAFT_LOCKING = re.compile(
    rf"\s+for\s+(?:no\s+key\s+update|update|key\s+share|share)"
    rf"(?:\s+of\s+{_DRAFT_IDENT}(?:\s*,\s*{_DRAFT_IDENT})*)?"
    rf"(?:\s+(?:nowait|skip\s+locked))?\s*$",
    re.IGNORECASE,
)
_DRAFT_CALL = re.compile(rf"({_DRAFT_IDENT})\s*\($")
# ON CONFLICT naming a partial index by its predicate. With the predicate's
# literals normalized to placeholders PostgreSQL cannot prove the index applies,
# so the statement fails on every call however its values are chosen.
_DRAFT_CONFLICT_PREDICATE = re.compile(
    r"\bon\s+conflict\s*\([^)]*\)\s*where\b(?:(?!\bdo\b).)*\$\d", re.IGNORECASE
)
# Calls whose arguments all share one type, so a normalized literal among them
# can be drawn from the column beside it. date_trunc's unit, round's digits and
# the like are not of their column's type, and their value is not recoverable.
_DRAFT_SAME_TYPE_CALLS = frozenset({"coalesce", "nullif", "greatest", "least"})
_DRAFT_UNIT_CALLS = frozenset({"date_trunc", "date_part", "extract", "to_char", "date_bin"})
_DRAFT_REFERENCE = re.compile(rf"(?<![\w.$]){_DRAFT_COLUMN}(?![\w(])")

# Statements that ran exactly as often as each other, at least this often, and
# include a write or a locking read, are drafted as one transaction. Below this
# an equal count is too likely to be a coincidence.
DRAFT_GROUP_MIN_CALLS = 1000
_DRAFT_KEYWORDS = frozenset({
    "where", "join", "inner", "left", "right", "full", "cross", "natural", "on",
    "using", "set", "values", "order", "group", "having", "limit", "offset",
    "fetch", "returning", "union", "except", "intersect", "for", "window", "as",
    "lateral", "default", "select", "into", "from", "outer",
})

_INTEGER_BITS = {
    "smallint": 15, "int2": 15, "integer": 31, "int": 31, "int4": 31,
    "bigint": 63, "int8": 63,
}
_TEXT_TYPES = ("text", "character varying", "varchar", "character", "char", "string")


@dataclass(frozen=True)
class WorkloadShape:
    """One transaction shape: a statement, its weight, and how to bind it.

    params holds one (placeholder, kind, detail) per placeholder:
    ("sample", (table, column)) draws from rows in the target, ("row", (table,
    column, n)) takes that column from the one row sampled for VALUES row n of
    this execution, ("const", value) is fixed, and ("uuid" | "int" | "text", detail) mints a value an INSERT must
    not repeat -- detail is the bit width for "int".
    """

    name: str
    weight: int
    sql: str
    params: tuple
    # Further (sql, params) statements run after this one in the same
    # transaction, for a group inferred from identical call counts.
    then: tuple = ()


@dataclass(frozen=True)
class WorkloadDraft:
    shapes: tuple
    skipped: tuple  # (excerpt, reason)


def _draft_ident(text: str) -> str:
    text = text.strip()
    if text.startswith('"') and text.endswith('"'):
        return text[1:-1].replace('""', '"')
    return text.lower()


def _draft_excerpt(text: str) -> str:
    """A short quotation of a statement that is safe to write into a kit file.

    Kit files may never carry a COUNT or a credentialed URL, and a statement
    that held one is exactly the kind that gets listed as not modeled, so the
    text of those is withheld rather than quoted.
    """
    flat = " ".join(text.split())
    if CREDENTIALED_URL.search(flat) or COUNT_CALL.search(flat):
        return "(statement text withheld)"
    if len(flat) > DRAFT_EXCERPT_CHARS:
        flat = flat[: DRAFT_EXCERPT_CHARS - 3] + "..."
    return flat


def _draft_written_time(column: dict):
    """("now", kind) for a date or timestamp column a statement writes, else None.

    Sampling history for a value being written backdates it: an UPDATE stamping
    resolved_at, or an INSERT's created_at, would land wherever the sampled row
    did -- often before a sibling column it is checked against, and never in the
    recent window the workload's own reads ask about. The source wrote the
    current time far more often than anything else, so that is what runs.
    """
    data_type = str(column.get("data_type", "")).lower()
    if data_type.startswith("timestamp"):
        return ("now", "timestamptz" if "with time zone" in data_type else "timestamp")
    if data_type == "date":
        return ("now", "date")
    return None


def _draft_mint(column: dict):
    """How an INSERT gets a fresh value for a key column, or None to sample."""
    data_type = str(column.get("data_type", "")).lower()
    if data_type == "uuid":
        return ("uuid", None)
    if data_type in _INTEGER_BITS:
        return ("int", _INTEGER_BITS[data_type])
    if data_type.startswith(_TEXT_TYPES):
        return ("text", None)
    return None


def _draft_values_rows(text: str) -> list:
    """Split a VALUES list into rows, and each row into its top-level items.

    Depth-aware, because a row routinely holds a call -- now(),
    jsonb_build_object($3, $4) -- and the commas inside it are not the row's.
    Quoted text is skipped so a comma or parenthesis in a literal is inert.
    """
    rows, items, current, depth, quoted = [], [], [], 0, False
    for char in text:
        if quoted:
            current.append(char)
            quoted = char != "'"
            continue
        if char == "'":
            quoted = True
            current.append(char)
        elif char == "(":
            depth += 1
            if depth > 1:
                current.append(char)
        elif char == ")":
            depth -= 1
            if depth == 0:
                items.append("".join(current))
                rows.append(items)
                items, current = [], []
            elif depth > 0:
                current.append(char)
        elif char == "," and depth == 1:
            items.append("".join(current))
            current = []
        elif depth >= 1:
            current.append(char)
    return rows


def _draft_call_arguments(flat: str, position: int) -> tuple | None:
    """(function name, argument text) of the call directly enclosing position."""
    depth = 0
    for start in range(position - 1, -1, -1):
        char = flat[start]
        if char == ")":
            depth += 1
        elif char == "(":
            if depth:
                depth -= 1
                continue
            call = _DRAFT_CALL.search(flat[: start + 1])
            if not call or _draft_ident(call.group(1)) in _DRAFT_KEYWORDS | {"in", "values"}:
                return None
            depth = 0
            for end in range(start + 1, len(flat)):
                if flat[end] == "(":
                    depth += 1
                elif flat[end] == ")":
                    if not depth:
                        return _draft_ident(call.group(1)), flat[start + 1:end]
                    depth -= 1
            return None
    return None


def _draft_one(text, schema, tables, keys, parents):
    """Return (sql, params, first table, kind) or a reason string."""
    flat = " ".join(text.split())
    if not flat:
        return "empty statement"
    if flat.lower().startswith("with "):
        return "a WITH query; transcribe it by hand"
    match = _DRAFT_KIND.match(flat)
    if not match:
        return "not a SELECT, INSERT, UPDATE or DELETE"
    kind = match.group(1).lower()
    if _DRAFT_CONFLICT_PREDICATE.search(flat):
        return ("ON CONFLICT names a partial index by a predicate whose literals were "
                "normalized to placeholders; transcribe it by hand with the real literals")
    if CREDENTIALED_URL.search(flat):
        return "carries a connection URL with credentials"

    aliases = {}
    first = None
    for ref, alias in _DRAFT_TABLE.findall(_DRAFT_LOCKING.sub("", flat)):
        parts = [_draft_ident(p) for p in re.split(r"\s*\.\s*(?=[\"A-Za-z_])", ref)]
        if len(parts) == 2 and parts[0] != schema.lower() and parts[0] != schema:
            return f"reads {'.'.join(parts)}, outside schema {schema}"
        name = parts[-1]
        if name not in tables:
            return f"reads {name}, which is not a table in schema {schema}"
        first = first or name
        aliases[name] = name
        if alias and _draft_ident(alias) not in _DRAFT_KEYWORDS:
            aliases[_draft_ident(alias)] = name
    if first is None:
        return f"reads no table in schema {schema}"

    def resolve(qualifier, column):
        column = _draft_ident(column)
        if qualifier:
            table = aliases.get(_draft_ident(qualifier))
            return (table, column) if table and column in tables[table] else None
        owners = [t for t in dict.fromkeys(aliases.values()) if column in tables[t]]
        return (owners[0], column) if len(owners) == 1 else None

    bound = {}

    def bind(number, value):
        bound.setdefault(int(number), value)

    if kind == "insert":
        insert = _DRAFT_INSERT.match(flat)
        if insert:
            columns = [_draft_ident(c) for c in insert.group(1).split(",")]
            for row_number, row in enumerate(_draft_values_rows(insert.group(2))):
                for column, item in zip(columns, row):
                    param = re.fullmatch(rf"\s*{_DRAFT_PARAM}\s*", item)
                    if not param or column not in tables[first]:
                        continue
                    # A foreign key points at a row that exists, even when it is
                    # also unique (one payment per order); only a key that
                    # references nothing is minted.
                    mint = None
                    if (first, column) not in parents and column in keys[first]:
                        mint = _draft_mint(tables[first][column])
                    if mint:
                        bind(param.group(1), mint)
                    elif _draft_written_time(tables[first][column]):
                        bind(param.group(1), _draft_written_time(tables[first][column]))
                    elif (first, column) in parents:
                        bind(param.group(1), ("sample", parents[(first, column)]))
                    else:
                        # The row's own columns come from one sampled row, so
                        # values the schema ties together -- a status and the
                        # reason only some statuses carry -- stay together.
                        bind(param.group(1), ("row", (first, column, row_number)))

    if kind == "update":
        assignments = re.search(r"\bset\b(.*?)(?:\bwhere\b|\breturning\b|$)", flat,
                                re.IGNORECASE)
        for qualifier, column, number in _DRAFT_COLUMN_OP_PARAM.findall(
                assignments.group(1) if assignments else ""):
            target = resolve(qualifier, column)
            written = target and _draft_written_time(tables[target[0]][target[1]])
            if written:
                bind(number, written)

    for word, number in _DRAFT_CONSTANT.findall(flat):
        bind(number, ("const", DRAFT_CONSTANTS[word.split()[0].lower()]))
    for qualifier, column, low, high in _DRAFT_BETWEEN.findall(flat):
        target = resolve(qualifier, column)
        if target:
            bind(low, ("sample", target))
            bind(high, ("sample", target))
    for qualifier, column, items, _ in _DRAFT_IN_LIST.findall(flat):
        target = resolve(qualifier, column)
        if target:
            for number in _DRAFT_ANY_PARAM.findall(items):
                bind(number, ("sample", target))
    for qualifier, column, number in _DRAFT_COLUMN_OP_PARAM.findall(flat):
        target = resolve(qualifier, column)
        if target:
            bind(number, ("sample", target))
    for number, qualifier, column in _DRAFT_PARAM_OP_COLUMN.findall(flat):
        target = resolve(qualifier, column)
        if target:
            bind(number, ("sample", target))
    # `reserved = reserved + $1`: a value of the column's own scale is a
    # reasonable operand, and far better than leaving the statement out.
    for qualifier, column, number in _DRAFT_COLUMN_ARITH_PARAM.findall(flat):
        target = resolve(qualifier, column)
        if target:
            bind(number, ("sample", target))
    for number, qualifier, column in _DRAFT_PARAM_ARITH_COLUMN.findall(flat):
        target = resolve(qualifier, column)
        if target:
            bind(number, ("sample", target))

    # `coalesce(sum(amount), $3)`: a normalized literal beside exactly one
    # column, inside one call, is drawn from that column's own values.
    for found in _DRAFT_ANY_PARAM.finditer(flat):
        if int(found.group(1)) in bound:
            continue
        call = _draft_call_arguments(flat, found.start())
        if call is None:
            continue
        function, arguments = call
        if function in _DRAFT_UNIT_CALLS:
            return (f"${found.group(1)} is a {function} unit or format, a literal "
                    "pg_stat_statements normalized away; transcribe it by hand")
        if function not in _DRAFT_SAME_TYPE_CALLS:
            continue
        targets = {
            target
            for qualifier, column in _DRAFT_REFERENCE.findall(arguments)
            if _draft_ident(column) not in _DRAFT_KEYWORDS
            for target in [resolve(qualifier, column)]
            if target
        }
        if len(targets) == 1:
            bind(found.group(1), ("sample", targets.pop()))

    wanted = sorted({int(n) for n in _DRAFT_ANY_PARAM.findall(flat)})
    for number in wanted:
        if number not in bound:
            return f"could not tell which column ${number} binds"

    sql = flat
    if wanted:
        sql = sql.replace("%", "%%")
        sql = _DRAFT_ANY_PARAM.sub(lambda m: f"%(p{m.group(1)})s", sql)
    params = tuple((f"p{n}", bound[n][0], bound[n][1]) for n in wanted)
    return sql, params, first, kind


def _draft_touches(flat: str, schema: str, tables) -> bool:
    """True if a statement reads or writes any table in the kit's schema."""
    for ref, _ in _DRAFT_TABLE.findall(_DRAFT_LOCKING.sub("", flat)):
        parts = [_draft_ident(p) for p in re.split(r"\s*\.\s*(?=[\"A-Za-z_])", ref)]
        if len(parts) == 2 and parts[0] not in (schema, schema.lower()):
            continue
        if parts[-1] in tables:
            return True
    return False


def _draft_transactions(drafted) -> list:
    """Group drafted statements into transactions, busiest first.

    pg_stat_statements records no transaction boundaries, only per-statement
    call counts. Statements that ran exactly as often as each other -- at a
    count too high to be a coincidence, and including a write or a locking read
    -- almost certainly ran together, so they become one transaction. Within it
    the order is locking reads, other reads, inserts, updates, deletes: the
    source's real order is not recorded, and that is the usual one.
    """
    def rank(entry):
        sql, kind = entry[1][0], entry[1][3]
        if kind == "select":
            return 0 if _DRAFT_LOCKING.search(sql) else 1
        return {"insert": 2, "update": 3, "delete": 4}[kind]

    def writes(entry):
        return rank(entry) != 1

    by_calls: dict = collections.defaultdict(list)
    for entry in drafted:
        by_calls[int(entry[0]["calls"])].append(entry)
    groups, seen = [], set()
    for entry in drafted:
        if id(entry) in seen:
            continue
        calls = int(entry[0]["calls"])
        members = by_calls[calls]
        if calls >= DRAFT_GROUP_MIN_CALLS and len(members) > 1 and any(map(writes, members)):
            group = sorted(members, key=rank)
        else:
            group = [entry]
        seen.update(id(m) for m in group)
        groups.append(group)
    return groups


def derive_workload(statements, schema, tables, indexes, relationships=()) -> WorkloadDraft:
    """Turn pg_stat_statements rows into the shapes a draft workload can run.

    Opens nothing and runs nothing: it reads statement text and the profile.
    """
    by_table = {t["name"]: {c["name"]: c for c in t.get("columns", ())} for t in tables}
    keys = {name: set() for name in by_table}
    for index in indexes:
        if (index.get("is_primary") or index.get("is_unique")) and index.get("table") in keys:
            keys[index["table"]].update(
                c["name"] for c in index.get("columns", ()) if c.get("is_key", True) and c["name"]
            )
    parents = {}
    for relationship in relationships or ():
        if schema not in (relationship.get("child_schema"), relationship.get("parent_schema")):
            continue
        if relationship.get("child_schema") != relationship.get("parent_schema"):
            continue
        for child, parent in zip(relationship.get("child_columns") or (),
                                 relationship.get("parent_columns") or ()):
            parents[(relationship["child_table"], child)] = (relationship["parent_table"], parent)

    drafted, skipped, utility, outside = [], [], [], []
    # Parameter types are part of a queryid, so one statement bound to NULL on
    # some calls and to a value on others arrives as two rows. One shape each.
    merged: dict = {}
    for row in statements:
        calls = int(row.get("calls") or 0)
        if calls <= 0:
            continue
        flat = " ".join((row.get("query_text") or "").split())
        if flat in merged:
            merged[flat]["calls"] += calls
        else:
            merged[flat] = dict(row, query_text=flat, calls=calls)
    ordered = sorted(merged.values(), key=lambda s: (-s["calls"], s["query_text"]))
    for row in ordered:
        text = row.get("query_text") or ""
        result = _draft_one(text, schema, by_table, keys, parents)
        if not isinstance(result, str):
            drafted.append((row, result))
            continue
        # Catalog reads by monitoring, pg_dump and this profiler, and transaction
        # control, are counted rather than listed: one line each, so the gaps in
        # the application's own statements are not buried under them.
        flat = " ".join(text.split())
        if not flat.lower().startswith("with ") and not _DRAFT_KIND.match(flat):
            utility.append(row)
        elif not _draft_touches(flat, schema, by_table):
            outside.append(row)
        else:
            skipped.append((_draft_excerpt(text), result))

    for row, _ in drafted[DRAFT_MAX_SHAPES:]:
        skipped.append((
            _draft_excerpt(row["query_text"]),
            f"outside the {DRAFT_MAX_SHAPES} busiest statements this draft models",
        ))
    shapes, names = [], collections.Counter()
    for members in _draft_transactions(drafted[:DRAFT_MAX_SHAPES]):
        (row, (sql, params, first, kind)), rest = members[0], members[1:]
        base = re.sub(r"\W", "_", f"{'txn' if rest else kind}_{first}")
        names[base] += 1
        name = base if names[base] == 1 else f"{base}_{names[base]}"
        shapes.append(WorkloadShape(
            name=name, weight=int(row["calls"]), sql=sql, params=params,
            then=tuple((r[1][0], r[1][1]) for r in rest),
        ))
    for group, reason in (
        (outside, f"touch no table in schema {schema}: monitoring, pg_dump, this "
                  "profiler, or another application"),
        (utility, "not a SELECT, INSERT, UPDATE or DELETE: transaction control, SET, "
                  "LOCK and maintenance"),
    ):
        if group:
            calls = sum(int(r["calls"]) for r in group)
            skipped.append((f"{len(group)} statement(s), {calls:,} calls", reason))
    return WorkloadDraft(shapes=tuple(shapes), skipped=tuple(skipped))



STUB_STATUS = "THIS FILE IS A STUB. TODO: implement the three sections marked below."


def _workload_literal(values) -> str:
    """A Python tuple literal, one element per line, that _fill can embed."""
    if not values:
        return "()"
    return "(\n" + "".join(f"    {value!r},\n" for value in values) + ")"


def render_workload(draft: WorkloadDraft, common: dict) -> str:
    """workload.py: a runnable draft when shapes were derived, a stub otherwise."""
    if draft.shapes:
        status = (
            "THIS FILE IS A GENERATED DRAFT of the workload, transcribed from the\n"
            "    bundle's observations/pg_stat_statements.csv: "
            f"{len(draft.shapes)} statement shape(s),\n"
            "    weighted by call count. Review it before trusting it -- NOT_MODELED lists\n"
            "    what it leaves out. TODO: BOOTSTRAP and FINALIZE are still yours."
        )
    else:
        status = STUB_STATUS
    shapes = tuple(
        (shape.name, shape.weight, shape.sql, shape.params, shape.then)
        if shape.then else (shape.name, shape.weight, shape.sql, shape.params)
        for shape in draft.shapes
    )
    return _fill(
        EMIT_WORKLOAD,
        STATUS_DOC=status,
        IS_STUB="False" if draft.shapes else "True",
        SAMPLE_ROWS=str(DRAFT_SAMPLE_ROWS),
        SHAPES=_workload_literal(shapes),
        NOT_MODELED=_workload_literal(draft.skipped),
        **common,
    )


def _workload_readme(draft: WorkloadDraft, had_statements: bool) -> tuple[str, str]:
    """(file-table status, TODO paragraph) for the workload in the kit README."""
    if draft.shapes:
        lines = [
            "3. **TODO: review the drafted workload** (`workload.py`). "
            f"{len(draft.shapes)} statement shape(s) were transcribed from the bundle's",
            "   `observations/pg_stat_statements.csv`, weighted by call count, with each",
            "   placeholder bound to a sample of the rows in the target. Check the mix is",
            "   the one that matters before reading anything into a run.",
        ]
        if draft.skipped:
            lines += ["", "   Not modeled -- transcribe these by hand if they matter:", ""]
            lines += [f"   - {reason}: `{excerpt}`" for excerpt, reason in draft.skipped]
        return "**draft.**", "\n".join(lines)
    reason = (
        "None of the statements it recorded could be bound to columns, so nothing was "
        "drafted."
        if had_statements
        else "This bundle carries no statements, so nothing was drafted."
    )
    return "**stub.**", (
        "3. **TODO: the workload** (`workload.py`). The bundle's\n"
        "   `observations/pg_stat_statements.csv` carries the statement text, call count\n"
        "   and execution time for every shape the source ran. Transcribe the ones that\n"
        f"   matter and weight them by call count. {reason}"
    )


def build_kit(
    profile: dict,
    scale: int = 1,
    procs: int = DEFAULT_PROCS,
    schema: str | None = None,
    bundle: str = ".",
    output: str = ".",
    dbprofiler_path: str = "dbprofiler.py",
    target_url: str | None = None,
    statements=(),
) -> Kit:
    """Derive a complete kit from a profile. Writes nothing."""
    available = kit_schemas(profile)
    if not available:
        raise BundleError("the bundle profiles no tables, so there is nothing to generate")
    if schema is None:
        if len(available) > 1:
            raise BundleError(
                "the bundle covers more than one schema ("
                + ", ".join(available)
                + "); choose one with --schema"
            )
        schema = available[0]
    elif schema not in available:
        raise BundleError(
            f"the bundle has no tables in schema {schema}; it covers: " + ", ".join(available)
        )

    tables = [t for t in profile.get("tables", ()) if t["schema"] == schema]
    relationships = [
        r
        for r in profile.get("relationships", ())
        if r.get("child_schema") == schema and r.get("parent_schema") == schema
    ]
    order = table_load_order(tables, relationships)
    indexes = [i for i in profile.get("indexes", ()) if i.get("schema") == schema]
    sequences = [q for q in profile.get("sequences", ()) if q.get("schema") == schema]
    yaml_name = KIT_YAML.format(schema=schema)
    draft = derive_workload(statements, schema, tables, indexes, relationships)
    workload_status, workload_todo = _workload_readme(draft, bool(statements))
    plan, unsupported = key_plan(tables, indexes, relationships, scale, procs)

    common = {
        "SCHEMA": schema,
        "PROCS": str(procs),
        "SCALE": str(scale),
        "YAML": yaml_name,
        "SCHEMA_SQL": KIT_SCHEMA_SQL,
        "DEFAULT_DSN": target_dsn(target_url)[0] if target_url else "",
        "TARGET_ENV": TARGET_URL_ENV_VAR,
        "TOOL_VERSION": VERSION,
        "DATAGEN_APP_NAME": DATAGEN_APP_NAME,
        "VERIFY_APP_NAME": VERIFY_APP_NAME,
    }

    entries = (
        (yaml_name, render_kit_yaml(schema, tables, order, scale, procs, plan)),
        (
            KIT_SCHEMA_SQL,
            render_crdb_schema(
                schema, tables, indexes, relationships, sequences, order,
                identity_starts={
                    (t["name"], c["name"]): scaled_row_count(t.get("row_count_estimate"),
                                                             scale, procs) + 1
                    for t in tables for c in t.get("columns", ()) if c.get("identity")
                },
            ),
        ),
        (
            KIT_GEN_YAML,
            _fill(
                EMIT_GEN_YAML,
                BUNDLE=bundle,
                OUTPUT=output,
                DBPROFILER=dbprofiler_path,
                **common,
            ),
        ),
        (
            KIT_KEYS,
            _fill(
                EMIT_KEYS,
                FAN_OUT=_fan_out_table(relationships, schema),
                KEYS_UNSUPPORTED="\n".join(f"    {u}" for u in unsupported) or "    (none)",
                **common,
            ),
        ),
        (KIT_DISTRIBUTIONS, EMIT_DISTRIBUTIONS),
        (KIT_WORKLOAD, render_workload(draft, common)),
        (
            KIT_GEN_IMPORT,
            _fill(
                EMIT_GEN_IMPORT,
                TABLE_LIST="\n".join(f'    "{name}",' for name in order),
                **common,
            ),
        ),
        (
            KIT_REPRODUCE,
            _fill(
                EMIT_REPRODUCE,
                TABLES_BASH="\n".join(f"  {name}" for name in order),
                **common,
            ),
        ),
        (
            KIT_MANIFEST,
            json.dumps(
                {
                    "tool_version": VERSION,
                    "schema": schema,
                    "scale": scale,
                    "procs": procs,
                    "yaml": yaml_name,
                    "schema_sql": KIT_SCHEMA_SQL,
                    "tables": list(order),
                },
                indent=2,
            )
            + "\n",
        ),
        (
            KIT_README,
            _fill(
                EMIT_README,
                DERIVED=_derived_summary(tables, order, scale, procs),
                FLAGGED=_flagged_section(tables, indexes, plan),
                KEYS_TODO=_keys_readme(plan, unsupported),
                WORKLOAD_STATUS=workload_status,
                WORKLOAD_TODO=workload_todo,
                **common,
            ),
        ),
    )
    return Kit(schema=schema, entries=entries)


def default_kit_output(bundle: Path) -> Path:
    """Where a kit goes when --output is not given: beside the bundle it came from.

    A kit is only meaningful next to the bundle it was derived from -- same
    scale, same schema, same key space -- and the pair is what gets archived or
    handed on. Defaulting to a sibling keeps them together without the operator
    having to name a second path that is almost always a function of the first.
    """
    bundle = Path(bundle)
    name = bundle.name
    if name.lower().endswith(".zip"):
        name = name[: -len(".zip")]
    # Deliberately not resolved: the kit path should read the way the operator
    # spelled the bundle, and resolving would print a path through whatever
    # symlinks the platform happens to use for temporary and home directories.
    return bundle.parent / (name + "-kit")


def _untouched_workload_stub(name: str, existing: str) -> bool:
    """True for a workload.py stub that holds nothing anyone wrote.

    Byte comparison against a fresh stub cannot see this across releases: a
    stub emitted by an earlier version differs from today's template without
    having been touched, and keeping it would hide a drafted workload behind a
    message saying it had been edited. A stub whose loop, BOOTSTRAP and
    FINALIZE are all still empty has nothing to lose.
    """
    if name == KIT_KEYS:
        # Earlier releases emitted keys.py as a stub that raised on first use.
        # One whose __next__ still raises was never implemented.
        return 'raise NotImplementedError("keys.py is a stub' in existing
    if name != KIT_WORKLOAD:
        return False
    flag = _WORKLOAD_STUB_FLAG.search(existing)
    is_stub = flag.group(1) == "True" if flag else "THIS FILE IS A STUB" in existing
    return (
        is_stub
        and "return [self.todo_transaction]" in existing
        and "\nBOOTSTRAP: tuple = ()\n" in existing
        and "\nFINALIZE: tuple = ()\n" in existing
    )


def write_kit(kit: Kit, destination: Path, force: bool = False) -> tuple[str, ...]:
    """Write a kit into destination. Returns the names of stubs left untouched.

    The derived files are regenerated every time; they are output, and the
    bundle is their only source. The stubs are not. They hold the correlated-key
    generator and the workload -- the part of a kit that cannot be rebuilt from
    statistics, and the only part someone spends real time on. Overwriting an
    implemented generator with a fresh stub because the scale changed would
    destroy exactly the work the kit exists to carry, so a stub that differs
    from what this run would emit is kept.

    Comparing bytes is what makes that judgement, which means no marker file, no
    timestamp, and nothing to go stale: a stub nobody has touched is byte-equal
    to a fresh one and is simply rewritten.
    """
    problems = [f"{name}: {problem}" for name, body in kit.entries
                for problem in audit_kit_file(name, body)]
    if problems:
        raise ConfigError("refusing to write a kit that fails its audit: " + "; ".join(problems))
    destination = Path(destination)
    destination.mkdir(parents=True, exist_ok=True)
    preserved = []
    for name, body in kit.entries:
        target = destination / name
        if not force and name in KIT_STUBS and target.is_file():
            try:
                existing = target.read_text(encoding="utf-8")
            except (OSError, UnicodeDecodeError):
                existing = None
            if (existing is not None and existing != body
                    and not _untouched_workload_stub(name, existing)):
                preserved.append(name)
                continue
        target.write_text(body, encoding="utf-8")
        if name.endswith(".sh"):
            target.chmod(0o755)
    return tuple(preserved)


def run_generate(args) -> int:
    """Build a kit from a bundle. Opens no connection and starts no child process."""
    bundle = Path(args.bundle)
    profile = read_bundle_profile(bundle)
    statements = read_bundle_statements(bundle)

    available = kit_schemas(profile)
    schema = args.schema
    if schema is None and len(available) == 1:
        schema = available[0]

    destination = Path(args.output) if args.output else default_kit_output(bundle)

    target = args.target_url or os.environ.get(TARGET_URL_ENV_VAR)
    if target:
        # Validated here so a bad URL fails before anything is written, and so
        # the notice below is printed once rather than per file.
        _, had_credentials = target_dsn(target)
        if had_credentials:
            progress(
                "the target URL carried a username or password; the kit records it "
                "without them. Set PGUSER and PGPASSWORD, or keep them in the URL you "
                "pass at run time -- that one is never written down"
            )

    kit = build_kit(
        profile,
        scale=args.scale,
        procs=args.procs,
        schema=schema,
        bundle=str(bundle.resolve()),
        output=str(destination.resolve()),
        dbprofiler_path=str(Path(__file__).resolve()),
        target_url=target,
        statements=statements,
    )

    progress(f"schema {kit.schema}: {len(kit.entries)} files")
    preserved = write_kit(kit, destination, force=args.force)
    for name in preserved:
        progress(f"kept {name}: it has been edited, so it was not replaced")
    if KIT_WORKLOAD not in preserved:
        workload = kit.files[KIT_WORKLOAD]
        if "WORKLOAD_IS_STUB = True" in workload:
            progress("workload.py is a stub; see README.md")
        else:
            progress("workload.py is a generated draft; review it before running")
    if KIT_KEYS not in preserved:
        progress("keys.py derives the keys it can; README.md lists any it could not")

    # stdout carries the output path and nothing else, as with a bundle.
    print(destination)
    return 0


# ----------------------------------------------------------- reproduction ---
# Driving a kit into a target. Everything here runs through run_command(), the
# single subprocess call site, so this adds none: a new call site would fail
# audit_subprocess_usage() and it would deserve to.
#
# Two consequences of going through that helper, both deliberate:
#
#   No stdin. run_command passes stdin=DEVNULL, so a `\copy ... FROM STDIN`
#   would hang forever. Loading uses `\copy ... FROM '<path>'` in a script file
#   instead, which psql reads itself.
#
#   Credentials never reach a command line. The target URL is parsed into libpq
#   environment variables by the same parse_connection_url() the collector
#   uses, and safe_env() strips every DBPROFILER_* variable before a child sees
#   the environment.

# A catalog query and the statements that follow it are issued against the
# reproduction target, not against anyone's source. They are audited on their
# own rule -- see audit_target_sql() -- which is why they are not SQL_*.
TARGET_SQL_FOREIGN_KEYS = """
SELECT format('%I.%I', n.nspname, c.relname), k.conname
  FROM pg_constraint k
  JOIN pg_class c ON c.oid = k.conrelid
  JOIN pg_namespace n ON n.oid = c.relnamespace
 WHERE k.contype = 'f' AND n.nspname = %(schema)s
 ORDER BY 1, 2
"""

TARGET_SQL_VALIDATE = "ALTER TABLE {table} VALIDATE CONSTRAINT {constraint}"

# The planner has nothing to work with until a bulk-loaded target is analyzed.
# Named per table rather than bare: PostgreSQL treats a bare ANALYZE as "every
# table", but CockroachDB requires a target and rejects it outright. Per table
# is accepted by both, and it reports progress on a load worth analyzing.
TARGET_SQL_ANALYZE = "ANALYZE {table}"

TARGET_SQL_COPY = (
    "\\copy {table} FROM '{path}' WITH (FORMAT csv, DELIMITER E'\\t', NULL '')"
)

# A bulk load is not a catalog query. The collector's 300 seconds would abort
# one partway and leave a half-populated table behind.
DEFAULT_REPRODUCE_TIMEOUT = 7200

REPRODUCE_STEPS = (
    "schema", "bootstrap", "generate", "load", "finalize", "validate", "analyze", "run",
)

# psql for running a script. PSQL_ARGS is shaped for single queries whose rows
# are parsed; a script's output is for the operator.
PSQL_SCRIPT_ARGS = ("-X", "-w", "-v", "ON_ERROR_STOP=1")


def build_target_config(args, env: dict | None = None) -> PostgresConfig:
    """Validate the target URL into a PostgresConfig.

    Reuses parse_connection_url(), so the target's credentials travel the same
    way the source's do: through the environment of a child process, never on
    its command line.
    """
    env = os.environ if env is None else env
    url = getattr(args, "target_url", None) or env.get(TARGET_URL_ENV_VAR)
    if not url:
        raise ConfigError(
            f"no target URL: set {TARGET_URL_ENV_VAR} or pass --target-url"
        )
    timeout = getattr(args, "timeout", DEFAULT_REPRODUCE_TIMEOUT)
    if timeout <= 0:
        raise ConfigError("--timeout must be a positive number of seconds")
    libpq = parse_connection_url(url)
    # An explicit flag wins, then an application_name in the URL, then ours.
    libpq["PGAPPNAME"] = (
        getattr(args, "datagen_app_name", None) or libpq.get("PGAPPNAME") or DATAGEN_APP_NAME
    )
    return PostgresConfig(
        env=libpq,
        output=Path("."),
        psql_path=getattr(args, "psql_path", "psql"),
        dbworkload_path=getattr(args, "dbworkload_path", "dbworkload"),
        timeout=timeout,
    )


def selected_steps(spec: str | None, run: bool = False) -> list:
    """Resolve a --steps selection, keeping dependency order whatever was typed.

    No selection builds the dataset and stops: the run step is load on the
    target for minutes, so it is named in --steps or asked for with --run.
    """
    if not spec:
        wanted = {step for step in REPRODUCE_STEPS if step != "run"}
        if run:
            wanted.add("run")
        return [step for step in REPRODUCE_STEPS if step in wanted]
    wanted = {part.strip() for part in spec.split(",") if part.strip()}
    if run:
        wanted.add("run")
    unknown = sorted(wanted - set(REPRODUCE_STEPS))
    if unknown:
        raise ConfigError(
            "unknown step(s): " + ", ".join(unknown) + "; choose from "
            + ", ".join(REPRODUCE_STEPS)
        )
    return [step for step in REPRODUCE_STEPS if step in wanted]


def reproduce_start(kit, bundle) -> str:
    """Where the one command begins, given what the operator supplied.

    Supplying nothing is the whole job: collect from the source, derive a kit,
    load the target. Supplying a bundle skips the collection; supplying a kit
    skips the derivation too. Each is a resumption of the same pipeline rather
    than a different command to learn.
    """
    if kit and bundle:
        raise ConfigError("pass --kit or --bundle, not both: they name different steps")
    if kit:
        return "kit"
    if bundle:
        return "bundle"
    return "source"


def reproduce_workdir(workdir) -> Path:
    """Where a bundle and kit land when the command made them itself."""
    return Path(workdir) if workdir else Path.cwd()


def read_kit_manifest(kit: Path) -> dict:
    """Read kit.json, which records what the kit was generated for."""
    path = Path(kit) / KIT_MANIFEST
    if not path.is_file():
        raise ConfigError(
            f"{kit} does not look like a kit: no {KIT_MANIFEST}. Generate one with "
            "`dbprofiler generate`"
        )
    try:
        return json.loads(path.read_text(encoding="utf-8"))
    except ValueError:
        raise ConfigError(f"{path} is not readable JSON") from None


def _psql_script(path: Path, config: PostgresConfig) -> str:
    return run_command(
        [config.psql_path, *PSQL_SCRIPT_ARGS, "-f", str(path)], config, "psql"
    )


def _reproduce_schema(kit: Path, manifest: dict, config: PostgresConfig) -> None:
    schema_file = kit / manifest.get("schema_sql", KIT_SCHEMA_SQL)
    if not schema_file.is_file():
        raise ConfigError(f"the kit has no {schema_file.name}")
    progress(f"applying {schema_file.name}")
    _psql_script(schema_file, config)


def _reproduce_generate(kit: Path, manifest: dict, config: PostgresConfig, regenerate) -> None:
    kit = Path(kit).resolve()
    csv_dir = kit / "csv"
    existing = sorted(csv_dir.glob("*.tsv")) if csv_dir.is_dir() else []
    if existing and not regenerate:
        progress(f"{len(existing)} TSV files already present; skipping (use --regenerate)")
        return
    procs = int(manifest.get("procs", DEFAULT_PROCS))
    progress(f"generating TSV files with -x {procs}")
    run_command(
        [
            config.dbworkload_path, "util", "csv",
            "-i", str(kit / manifest["yaml"]),
            "-x", str(procs),
            "-o", str(csv_dir),
        ],
        config,
        "dbworkload",
        # The yaml's `type: custom` paths are relative to the kit.
        cwd=str(kit),
    )


def _explain_load_failure(error: CommandError, table: str) -> CommandError:
    """Turn the one predictable load failure into the sentence that explains it.

    A kit whose keys.py is still a stub generates every column independently,
    so a child's foreign key holds a value no parent row has and the load stops
    on a constraint violation. That is the stub working as designed, not a bug
    in the data path, and saying so here saves reading a constraint name and
    inferring it.
    """
    text = str(error)
    low = text.lower()
    if "foreign key constraint" in low:
        return CommandError(
            f"loading {table} violated a foreign key. If keys.py is still the generated "
            "stub, this is expected: every column is generated independently, so a child "
            "row references a parent that was never generated. Implement keys.py (see the "
            "kit's README), or load without the constraints and add them afterwards.\n"
            f"{text}"
        )
    if "duplicate key" in low or "unique constraint" in low:
        return CommandError(
            f"loading {table} hit a duplicate key. If keys.py is still the generated "
            "stub, this is expected for any unique column that is not a uuid: no "
            "built-in generator produces a unique sequence, so values repeat. The "
            "kit's README lists the affected columns; implement keys.py for them.\n"
            f"{text}"
        )
    return error


def _reproduce_load(kit: Path, manifest: dict, config: PostgresConfig) -> None:
    schema = manifest["schema"]
    csv_dir = kit / "csv"
    for table in manifest["tables"]:
        files = sorted(csv_dir.glob(f"{schema}.{table}.*.tsv"))
        if not files:
            raise ConfigError(
                f"no TSV files for {table} in {csv_dir}; run the generate step first"
            )
        # A script file rather than stdin: run_command gives children no stdin,
        # so `\\copy ... FROM STDIN` would wait forever.
        with tempfile.NamedTemporaryFile(
            "w", suffix=".sql", delete=False, encoding="utf-8"
        ) as handle:
            for path in files:
                handle.write(
                    TARGET_SQL_COPY.format(table=f"{schema}.{table}", path=path) + "\n"
                )
            script = Path(handle.name)
        try:
            progress(f"{table}: {len(files)} file(s)")
            _psql_script(script, config)
        except CommandError as error:
            raise _explain_load_failure(error, table) from None
        finally:
            script.unlink(missing_ok=True)


def _reproduce_validate(manifest: dict, config: PostgresConfig) -> None:
    schema = manifest["schema"]
    rows = run_psql(
        TARGET_SQL_FOREIGN_KEYS.replace("%(schema)s", f"'{schema}'"), config
    )
    pairs = [row for row in rows if len(row) == 2 and row[0]]
    if not pairs:
        progress(f"no foreign keys in {schema}")
        return
    for table, constraint in pairs:
        progress(f"validating {constraint} on {table}")
        run_psql(
            TARGET_SQL_VALIDATE.format(table=table, constraint=f'"{constraint}"'), config
        )


def _reproduce_analyze(manifest: dict, config: PostgresConfig) -> None:
    schema = manifest["schema"]
    for table in manifest["tables"]:
        progress(f"analyzing {schema}.{table}")
        run_psql(TARGET_SQL_ANALYZE.format(table=f"{schema}.{table}"), config)


# The steps after the load that need the kit's workload.py, and the workload
# run itself. bootstrap and finalize are no-ops for a stub, so they belong in
# the default sequence; run is minutes of load on the target and is only ever
# asked for.
WORKLOAD_STEPS = ("bootstrap", "finalize", "run")

DEFAULT_RUN_DURATION = 300

# application_name for each phase against a target, so the database's own
# statement statistics separate building the reproduction from exercising it:
# schema, load, validation, ANALYZE, bootstrap and finalize are one; the
# workload run that verifies the result is the other.
DATAGEN_APP_NAME = "dbprofiler-datagen"
VERIFY_APP_NAME = "dbprofiler-verify"
DEFAULT_RUN_CONCURRENCY = 32

# The flag a workload.py sets to say loop() does real work. A kit generated
# before the flag existed is judged by its stub banner instead.
_WORKLOAD_STUB_FLAG = re.compile(r"(?m)^WORKLOAD_IS_STUB\s*=\s*(True|False)\b")

# The non-secret connection settings a workload child can be handed on its
# command line. User and password stay in the environment.
_CHILD_URI_PARAMS = ("sslmode", "sslrootcert", "sslcert", "connect_timeout")


def workload_is_stub(path: Path) -> bool:
    """True while a kit's workload.py has not been made to do anything."""
    text = Path(path).read_text(encoding="utf-8")
    flag = _WORKLOAD_STUB_FLAG.search(text)
    if flag:
        return flag.group(1) == "True"
    return "THIS FILE IS A STUB" in text


def run_total_ops(output: str) -> int:
    """Transactions a dbworkload run completed, from its last __cycle__ row.

    A worker whose every transaction raises never finishes a cycle, so no
    __cycle__ row is printed at all -- which is how a stub workload used to
    report success while doing nothing.
    """
    total = 0
    for line in output.splitlines():
        if "__cycle__" not in line:
            continue
        numbers = re.findall(r"\d[\d,]*", line.split("__cycle__", 1)[1])
        if len(numbers) >= 2:
            total = int(numbers[1].replace(",", ""))
    return total


def run_completed_names(output: str) -> set:
    """Transaction functions with a row in dbworkload's final report."""
    names = set()
    for line in output.splitlines():
        fields = [f.strip() for f in line.split("\u2502")]
        if len(fields) > 3 and fields[1].isdigit():
            names.add(fields[2])
    return names


def kit_shape_names(path: Path) -> list:
    """The shape names in a workload.py's SHAPES, or [] if it has none to read."""
    try:
        tree = ast.parse(Path(path).read_text(encoding="utf-8"))
    except (OSError, SyntaxError, UnicodeDecodeError):
        return []
    for node in tree.body:
        target = getattr(node, "target", None) or (getattr(node, "targets", None) or [None])[0]
        if getattr(target, "id", None) == "SHAPES" and getattr(node, "value", None):
            try:
                return [str(shape[0]) for shape in ast.literal_eval(node.value)]
            except (ValueError, TypeError, IndexError):
                return []
    return []


def workload_child(config: PostgresConfig, schema: str) -> tuple[PostgresConfig, str]:
    """A config and URI for a child that runs the kit's workload.py.

    search_path goes in as a connection default (PGOPTIONS, and options= in the
    URI for dbworkload) because dbworkload calls setup() once per thread: a
    connection it reopens after an error never sees a SET again. The URI names
    only where to connect; who connects stays in PGUSER and PGPASSWORD.
    """
    option = f"-csearch_path={schema}"
    child = dataclasses.replace(config, env={**config.env, "PGOPTIONS": option})
    env = child.env
    netloc = env.get("PGHOST", "")
    if env.get("PGPORT"):
        netloc += f":{env['PGPORT']}"
    query = {
        key: env[LIBPQ_QUERY_PARAMS[key]]
        for key in _CHILD_URI_PARAMS
        if env.get(LIBPQ_QUERY_PARAMS[key])
    }
    query["options"] = option
    uri = urllib.parse.urlunsplit((
        "postgresql",
        netloc,
        "/" + urllib.parse.quote(env.get("PGDATABASE", "")),
        urllib.parse.urlencode(query, quote_via=urllib.parse.quote, safe="/"),
        "",
    ))
    return child, uri


def kit_python(config: PostgresConfig) -> str:
    """The interpreter that runs workload.py: the one dbworkload runs on.

    workload.py needs psycopg, and dbworkload's postgres driver depends on it,
    so dbworkload's own interpreter is the one guaranteed to have it. PYTHON
    overrides, as it does for reproduce.sh.
    """
    if os.environ.get("PYTHON"):
        return os.environ["PYTHON"]
    located = shutil.which(config.dbworkload_path)
    if located:
        try:
            with open(located, encoding="utf-8", errors="replace") as handle:
                first = handle.readline().strip()
        except OSError:
            first = ""
        if first.startswith("#!/") and " " not in first:
            return first[2:]
    return sys.executable


def _reproduce_workload_script(kit: Path, manifest: dict, config: PostgresConfig, step: str):
    child, uri = workload_child(config, manifest["schema"])
    progress(f"workload.py {step}")
    output = run_command(
        [kit_python(config), str(kit / KIT_WORKLOAD), step, uri], child, f"workload.py {step}"
    )
    for line in output.splitlines():
        if line.strip():
            progress(line.strip())


def _reproduce_run(kit: Path, manifest: dict, config: PostgresConfig, args) -> None:
    workload = kit / KIT_WORKLOAD
    if workload_is_stub(workload):
        raise ConfigError(
            f"{workload} is still a stub (WORKLOAD_IS_STUB = True), so a run would do "
            "nothing and look like it worked. Implement loop() and set the flag to False, "
            "or regenerate from a bundle that carries pg_stat_statements for a draft."
        )
    duration = int(getattr(args, "duration", DEFAULT_RUN_DURATION))
    concurrency = int(getattr(args, "concurrency", DEFAULT_RUN_CONCURRENCY))
    child, uri = workload_child(config, manifest["schema"])
    progress(f"running the workload: {concurrency} workers for {duration}s")
    output = run_command(
        [
            config.dbworkload_path, "run",
            "-w", str(workload),
            "--uri", uri,
            "--driver", "postgres",
            "-c", str(concurrency),
            "-d", str(duration),
            "-a", getattr(args, "verify_app_name", None) or VERIFY_APP_NAME,
        ],
        dataclasses.replace(child, timeout=max(config.timeout, duration + 600)),
        "dbworkload",
    )
    total = run_total_ops(output)
    if total == 0:
        raise CommandError(
            "the workload ran but completed no transaction; every one failed. Run "
            "reproduce.sh --start-at run to watch the errors as they happen."
        )
    for line in output.splitlines():
        if line.startswith("\u2502"):
            progress(line)
    progress(f"{total:,} transactions completed")
    # dbworkload logs a failing transaction and carries on, so one shape can
    # fail every time while the others keep the total healthy.
    missing = [n for n in kit_shape_names(workload) if n not in run_completed_names(output)]
    if missing:
        progress(
            "warning: " + ", ".join(missing) + " never completed a transaction. Either "
            "every attempt failed, or the shape is too rare to be picked in a run this "
            "short; reproduce.sh --start-at run shows any errors as they happen"
        )


def run_reproduce(args) -> int:
    """Collect, derive and load as far as the operator's arguments require."""
    start = reproduce_start(getattr(args, "kit", None), getattr(args, "bundle", None))
    workdir = reproduce_workdir(getattr(args, "workdir", None))
    bundle = getattr(args, "bundle", None)

    if start == "source":
        # No bundle to work from, so make one. run_postgres owns the single
        # child-process call site; nothing new is spent here.
        workdir.mkdir(parents=True, exist_ok=True)
        bundle = str(workdir / "source-profile.zip")
        progress(f"collecting the source profile into {bundle}")
        collect = argparse.Namespace(
            output=bundle,
            url=getattr(args, "url", None),
            schema_include=[args.schema] if getattr(args, "schema", None) else None,
            schema_exclude=getattr(args, "schema_exclude", None),
            psql_path=getattr(args, "psql_path", "psql"),
            pg_dump_path=getattr(args, "pg_dump_path", "pg_dump"),
            timeout=DEFAULT_TIMEOUT_SECONDS,
        )
        status = run_postgres(collect)
        if status != 0:
            return status
        start = "bundle"

    if start == "bundle":
        generate = argparse.Namespace(
            bundle=bundle,
            output=None,
            scale=getattr(args, "scale", 1),
            procs=getattr(args, "procs", DEFAULT_PROCS),
            schema=getattr(args, "schema", None),
            force=getattr(args, "force", False),
            target_url=getattr(args, "target_url", None),
        )
        with contextlib.redirect_stdout(io.StringIO()) as captured:
            status = run_generate(generate)
        if status != 0:
            return status
        kit = Path(captured.getvalue().strip())
    else:
        kit = Path(args.kit)

    manifest = read_kit_manifest(kit)
    steps = selected_steps(getattr(args, "steps", None), getattr(args, "run", False))
    config = build_target_config(args)

    progress(f"kit {kit} -> schema {manifest['schema']}, steps: {', '.join(steps)}")
    for step in steps:
        if step == "schema":
            _reproduce_schema(kit, manifest, config)
        elif step == "generate":
            _reproduce_generate(kit, manifest, config, getattr(args, "regenerate", False))
        elif step == "load":
            _reproduce_load(kit, manifest, config)
        elif step == "validate":
            _reproduce_validate(manifest, config)
        elif step == "analyze":
            _reproduce_analyze(manifest, config)
        elif step in ("bootstrap", "finalize"):
            _reproduce_workload_script(kit, manifest, config, step)
        elif step == "run":
            _reproduce_run(kit, manifest, config, args)

    progress("done")
    print(kit)
    return 0


# ---------------------------------------------------------------------------
# Collector build
# ---------------------------------------------------------------------------
# dbprofiler-collect.py is what a customer runs against their source: this file
# with every line between the markers below removed -- kit generation,
# reproduction, the subcommands that reach them, and this builder. Nothing is
# added, so each of its lines is a line of this file, in order, and a reviewer
# who has read this file has read it. It is generated, committed, and checked
# current by the unit suite; edit this file and rebuild, never the output.

COLLECTOR_NAME = "dbprofiler-collect.py"
COLLECTOR_EXCLUDE_BEGIN = "# collector: exclude-begin"
COLLECTOR_EXCLUDE_END = "# collector: exclude-end"


def collector_source(source: str) -> str:
    """The collector's text: source minus every marked region. Raises on bad markers."""
    kept, excluding = [], False
    for number, line in enumerate(source.splitlines(keepends=True), 1):
        marker = line.strip()
        if marker == COLLECTOR_EXCLUDE_BEGIN:
            if excluding:
                raise ValueError(f"line {number}: exclude-begin inside an excluded region")
            excluding = True
        elif marker == COLLECTOR_EXCLUDE_END:
            if not excluding:
                raise ValueError(f"line {number}: exclude-end without an exclude-begin")
            excluding = False
        elif not excluding:
            kept.append(line)
    if excluding:
        raise ValueError("an excluded region is never closed")
    text = "".join(kept)
    compile(text, COLLECTOR_NAME, "exec")
    return text


def build_collector(path: str) -> int:
    Path(path).write_text(collector_source(own_source()), encoding="utf-8")
    print(path)
    return 0


# collector: exclude-end


# ---------------------------------------------------------------------------
# Orchestration
# ---------------------------------------------------------------------------


def progress(message: str) -> None:
    """Report a step. stderr, so stdout stays the bundle path and nothing else.

    Every message here is composed from constants and from values the source
    itself reported; nothing derived from the connection string reaches it.
    """
    print(f"{PROG}: {message}", file=sys.stderr)


def collected_schemas(catalog: CatalogObservations) -> tuple[str, ...]:
    """The schemas the run actually read, not the ones it was asked for.

    --schema-include names an intent; this records the outcome, so a bundle
    that silently covered less than the operator expected says so.
    """
    return tuple(sorted({table.schema for table in catalog.tables}))


def require_complete_bundle(payloads) -> None:
    missing = REQUIRED_BUNDLE_PATHS.difference(entry.path for entry in payloads)
    if missing:
        raise BundleError(
            "refusing to publish an incomplete bundle, missing: " + ", ".join(sorted(missing))
        )


def require_stable_schema(before: str, after: str) -> None:
    """Fail on concurrent DDL rather than publish two versions of one schema.

    Each psql invocation is its own transaction, so the collection is not
    isolated. Comparing the catalog fingerprint on either side of it turns
    that relaxation into a detected condition instead of a silent one.
    """
    if before != after:
        raise SchemaDrift(
            "the source schema changed during collection, so the bundle would mix two "
            "versions of it; re-run when no migration is in flight"
        )


def run_postgres(args: argparse.Namespace) -> int:
    """Collect a profile from a PostgreSQL source and publish the bundle."""
    config = build_postgres_config(args)

    # Before a connection is opened: a destination that turns out not to be
    # writable costs the operator a full pass over the catalog to discover.
    require_publishable_destination(config.output)

    progress("checking the source server version")
    server_version_num = probe_server_version(config)
    server_version = format_server_version(server_version_num)

    progress(f"reading the schema of PostgreSQL {server_version}")
    schema_sql, fingerprint = collect_schema(config, server_version_num)
    if not schema_sql.strip():
        raise CommandError("pg_dump produced no schema; the role may not see any objects")

    progress("reading the catalog")
    catalog = collect_catalog(config)

    progress("reading the statistics views")
    workload = collect_workload(config)
    for warning in workload.warnings:
        progress(f"warning: {warning.code}: {warning.message}")

    progress("checking the schema did not change during collection")
    require_stable_schema(fingerprint, schema_fingerprint(config))

    source = Source(
        kind="postgres",
        server_version_num=server_version_num,
        server_version=server_version,
        database=config.env.get("PGDATABASE", ""),
        collected_schemas=collected_schemas(catalog),
        collate=catalog.collate,
        ctype=catalog.ctype,
    )
    profile = build_profile(source, catalog, workload)
    payloads = build_payloads(profile, catalog, workload, schema_sql)
    require_complete_bundle(payloads)
    manifest = build_manifest(
        source=source,
        schema_fingerprint=fingerprint,
        payloads=payloads,
        warnings=workload.warnings,
        stats_reset=workload.stats_reset,
    )

    progress("publishing the bundle")
    write_bundle(config.output, payloads, manifest)
    print(config.output)
    return 0


# ---------------------------------------------------------------------------
# Entry point
# ---------------------------------------------------------------------------


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog=PROG,
        description="Collect a shareable source profile for CockroachDB migration planning.",
    )
    parser.add_argument(
        "--version",
        action="version",
        version=VERSION,
        help="print the version and exit",
    )
    parser.add_argument(
        "--check-safety",
        action="store_true",
        help="audit this file's own SQL against the safety boundary and exit",
    )

    # collector: exclude-begin
    parser.add_argument(
        "--build-collector",
        metavar="PATH",
        help=f"write the customer-facing collector ({COLLECTOR_NAME}) to PATH and exit",
    )
    # collector: exclude-end

    # Not required: --check-safety and --version are valid without a subcommand.
    subparsers = parser.add_subparsers(dest="command", metavar="SOURCE")

    postgres = subparsers.add_parser(
        "postgres",
        help=f"profile a PostgreSQL {SUPPORTED_MAJOR} source",
        description=(
            f"Profile a PostgreSQL {SUPPORTED_MAJOR} source. Set {URL_ENV_VAR} to the "
            "connection string."
        ),
    )
    postgres.add_argument(
        "--output",
        required=True,
        metavar="PATH",
        help="path to write the profile bundle (must end in .zip)",
    )
    postgres.add_argument(
        "--url",
        metavar="URL",
        help=(
            f"connection string; defaults to {URL_ENV_VAR}. Prefer the environment "
            "variable: a URL passed here is visible to other users in the process list"
        ),
    )
    postgres.add_argument(
        "--schema-include",
        action="append",
        metavar="NAME",
        help="collect only this schema; repeatable",
    )
    postgres.add_argument(
        "--schema-exclude",
        action="append",
        metavar="NAME",
        help="skip this schema; repeatable",
    )
    postgres.add_argument(
        "--psql-path",
        default="psql",
        metavar="PATH",
        help="psql executable to use (default: found on PATH)",
    )
    postgres.add_argument(
        "--pg-dump-path",
        default="pg_dump",
        metavar="PATH",
        help="pg_dump executable to use (default: found on PATH)",
    )
    postgres.add_argument(
        "--timeout",
        type=int,
        default=DEFAULT_TIMEOUT_SECONDS,
        metavar="SECONDS",
        help=f"per-command timeout in seconds (default: {DEFAULT_TIMEOUT_SECONDS})",
    )

    # collector: exclude-begin
    generate = subparsers.add_parser(
        "generate",
        help="build a dbworkload generation kit from a bundle",
        description=(
            "Build a dbworkload generation kit from a profile bundle. Reads the "
            "bundle and writes files; it opens no connection and runs nothing."
        ),
    )
    generate.add_argument(
        "--bundle",
        required=True,
        metavar="PATH",
        help="profile bundle to read, as a .zip or an extracted directory",
    )
    generate.add_argument(
        "--output",
        metavar="DIR",
        help=(
            "directory to write the kit into; created if absent. Defaults to a "
            "'-kit' directory beside the bundle"
        ),
    )
    generate.add_argument(
        "--target-url",
        metavar="URL",
        help=(
            f"reproduction target to record in the kit; defaults to {TARGET_URL_ENV_VAR}. "
            "Nothing here connects to it. Its username and password are stripped before "
            "it is written: supply those at run time with PGUSER and PGPASSWORD"
        ),
    )
    generate.add_argument(
        "--force",
        action="store_true",
        help=(
            "replace keys.py and workload.py even if they have been edited. "
            "Without it, an edited stub is kept and every other file is refreshed"
        ),
    )
    generate.add_argument(
        "--scale",
        type=int,
        default=1,
        metavar="N",
        help=(
            "divide every row count by N (default: 1, meaning source size). Counts "
            "are floored to a multiple of --procs"
        ),
    )
    generate.add_argument(
        "--procs",
        type=int,
        default=DEFAULT_PROCS,
        metavar="N",
        help=(
            f"generation processes the kit is built for (default: {DEFAULT_PROCS}). "
            "Part of the data definition, not a performance setting: the same kit "
            "generated with a different value is different data"
        ),
    )
    generate.add_argument(
        "--schema",
        metavar="NAME",
        help="schema to generate for; required when the bundle covers more than one",
    )

    reproduce = subparsers.add_parser(
        "reproduce",
        help="drive a generated kit into a target database",
        description=(
            "Apply a kit's schema to a target, generate its data, load it, validate "
            f"the foreign keys and refresh statistics. Set {TARGET_URL_ENV_VAR} to the "
            "target connection string."
        ),
    )
    reproduce.add_argument(
        "--kit",
        metavar="DIR",
        help="drive this existing kit. Omit to derive one first",
    )
    reproduce.add_argument(
        "--bundle",
        metavar="PATH",
        help=(
            "derive a kit from this bundle, then drive it. Omit both --kit and "
            f"--bundle to collect from {URL_ENV_VAR} first"
        ),
    )
    reproduce.add_argument(
        "--workdir",
        metavar="DIR",
        help="where a collected bundle and derived kit are written (default: .)",
    )
    reproduce.add_argument(
        "--url",
        metavar="URL",
        help=f"source connection string for the collect step; defaults to {URL_ENV_VAR}",
    )
    reproduce.add_argument(
        "--scale", type=int, default=1, metavar="N",
        help="divide every row count by N when deriving the kit (default: 1)",
    )
    reproduce.add_argument(
        "--procs", type=int, default=DEFAULT_PROCS, metavar="N",
        help=f"generation processes the kit is built for (default: {DEFAULT_PROCS})",
    )
    reproduce.add_argument(
        "--schema", metavar="NAME",
        help="schema to collect and reproduce; required when a bundle covers several",
    )
    reproduce.add_argument(
        "--schema-exclude", action="append", metavar="NAME",
        help="skip this schema while collecting; repeatable",
    )
    reproduce.add_argument(
        "--force", action="store_true",
        help="when deriving a kit, replace keys.py and workload.py even if edited",
    )
    reproduce.add_argument(
        "--pg-dump-path", default="pg_dump", metavar="PATH",
        help="pg_dump executable for the collect step",
    )
    reproduce.add_argument(
        "--target-url",
        metavar="URL",
        help=(
            f"target connection string; defaults to {TARGET_URL_ENV_VAR}. Prefer the "
            "environment variable: a URL passed here is visible in the process list"
        ),
    )
    reproduce.add_argument(
        "--steps",
        metavar="LIST",
        help="comma-separated subset of: " + ", ".join(REPRODUCE_STEPS),
    )
    reproduce.add_argument(
        "--run",
        action="store_true",
        help="run the kit's workload against the target after building it",
    )
    reproduce.add_argument(
        "--duration", type=int, default=DEFAULT_RUN_DURATION, metavar="SECONDS",
        help=f"how long the run step drives the workload (default: {DEFAULT_RUN_DURATION})",
    )
    reproduce.add_argument(
        "--concurrency", type=int, default=DEFAULT_RUN_CONCURRENCY, metavar="N",
        help=f"workers for the run step (default: {DEFAULT_RUN_CONCURRENCY})",
    )
    reproduce.add_argument(
        "--datagen-app-name", metavar="NAME",
        help="application_name for building the target: schema, load, validate, "
             f"analyze (default: the URL's application_name, else {DATAGEN_APP_NAME})",
    )
    reproduce.add_argument(
        "--verify-app-name", metavar="NAME",
        help=f"application_name for the workload run (default: {VERIFY_APP_NAME})",
    )
    reproduce.add_argument(
        "--regenerate",
        action="store_true",
        help="rebuild the TSV files even if the kit's csv directory is populated",
    )
    reproduce.add_argument(
        "--psql-path", default="psql", metavar="PATH", help="psql executable to use"
    )
    reproduce.add_argument(
        "--dbworkload-path",
        default="dbworkload",
        metavar="PATH",
        help="dbworkload executable to use",
    )
    reproduce.add_argument(
        "--timeout",
        type=int,
        default=DEFAULT_REPRODUCE_TIMEOUT,
        metavar="SECONDS",
        help=(
            f"per-command timeout (default: {DEFAULT_REPRODUCE_TIMEOUT}). A bulk load "
            "is not a catalog query; the collector's timeout would abort one"
        ),
    )
    # collector: exclude-end

    return parser


def main(argv: list[str] | None = None) -> int:
    parser = build_parser()
    args = parser.parse_args(argv)

    if args.check_safety:
        return check_safety()

    runners = {"postgres": run_postgres}
    # collector: exclude-begin
    if args.build_collector:
        return build_collector(args.build_collector)
    runners.update(generate=run_generate, reproduce=run_reproduce)
    # collector: exclude-end

    if args.command in runners:
        runner = runners[args.command]
        try:
            return runner(args)
        except DbprofilerError as error:
            # Expected failures are reported as a message, not a traceback: a
            # traceback here would be noise, and stack frames can carry values
            # we have promised not to print.
            print(f"{PROG}: {error}", file=sys.stderr)
            return 2
        except KeyboardInterrupt:
            # write_bundle removes its own temporary file on the way out, so
            # there is nothing to clean up here -- only something to say.
            print(f"{PROG}: cancelled; nothing was written", file=sys.stderr)
            return 130

    parser.print_help(sys.stderr)
    return 2


if __name__ == "__main__":
    sys.exit(main())
