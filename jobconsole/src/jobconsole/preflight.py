"""Preflight: whether a cluster is ready for the console, and exactly what to fix if not.

Run as the console's own SQL user (jobconsole_ctl in the spec) before a cluster is used.
It checks:

- version     the cluster runs a release in the support matrix
- session     the user's session defaults let the console write (not read-only), and
              notes autocommit_before_ddl and any default statement timeout
- user        the user is not an admin: the console needs only the privileges below
- privileges  each system privilege in the spec's table, CREATE and SELECT on every
              table in scope, and USAGE on every schema they are in; each missing one
              comes with the exact GRANT that fixes it
- metrics     node and store metrics are readable over SQL and every node reports
- disk        every store has more free space than the floor
- settings    the backfill buffer and automatic-statistics settings are readable
- backups     backup schedules are readable, for blackout windows

It also records the cluster profile: nodes and their memory, stores and their space, the
backfill buffer, and backup schedules. It is a record for people and the support bundle;
admission judges memory on live RSS, not on this snapshot.

Like the planner it is split in two: read_facts() runs the read-only SQL_PREFLIGHT_*
statements, each on its own so one the user may not run is reported and the rest still
are; evaluate() judges the facts and needs no database. Errors are kept only as the
driver's class name and SQLSTATE, never the server's text.

The GRANT statements it prints are for an operator to run as an admin. The console never
issues them.
"""

from __future__ import annotations

import dataclasses
import re
from collections.abc import Callable, Collection, Mapping
from dataclasses import dataclass, field
from datetime import datetime
from typing import Any, Literal

import psycopg

from jobconsole import sql
from jobconsole.controller.admission import AdmissionPolicy
from jobconsole.health import metrics
from jobconsole.health.metrics import Snapshot
from jobconsole.sizing import human_bytes

# Releases the console supports, as major.minor. Any patch release of one passes.
SUPPORTED_VERSIONS = ("25.4",)

# The spec's privilege table: what each one is needed for.
SYSTEM_PRIVILEGES = {
    "VIEWACTIVITY": "span statistics and statement statistics",
    "VIEWCLUSTERMETADATA": "node and store metrics",
    "VIEWCLUSTERSETTING": "the backfill buffer and statistics settings",
    "VIEWJOB": "jobs the console did not start",
    "VIEWSYSTEMTABLE": "backup schedules",
}
TABLE_PRIVILEGES = {
    "CREATE": "index DDL and the table's automatic-statistics setting",
    "SELECT": "statistics refreshes (CREATE STATISTICS) and optional row-count checks",
}
# Missing these warns instead of failing: backup times can be entered by hand.
OPTIONAL_PRIVILEGES = ("VIEWSYSTEMTABLE",)

DEFAULT_DISK_FREE_FLOOR = AdmissionPolicy.disk_free_floor
METRICS_TIMEOUT_SECONDS = 5.0

Status = Literal["pass", "warn", "fail"]


@dataclass(frozen=True)
class TablePrivileges:
    table_id: int
    schema: str
    name: str
    can_create: bool
    can_select: bool
    # USAGE on the table's schema. Every role has it on public, not on other schemas, and
    # without it CREATE on the table is not enough for CREATE INDEX.
    can_use_schema: bool = True


@dataclass(frozen=True)
class BackupSchedule:
    id: str  # schedule IDs pass 2**53, so they travel as text
    label: str
    status: str
    next_run: str | None  # ISO 8601, or None when paused
    recurrence: str
    backup_type: str  # FULL or INCREMENTAL


@dataclass(frozen=True)
class Facts:
    """What preflight read. A fact it could not read is None and errors says why."""

    user: str
    database: str
    version: str | None
    is_admin: bool | None
    session: Mapping[str, str] | None
    system_privileges: Mapping[str, bool] | None
    tables: tuple[TablePrivileges, ...] | None
    snapshot: Snapshot
    settings: Mapping[str, Any] | None
    backups: tuple[BackupSchedule, ...] | None
    errors: Mapping[str, str] = field(default_factory=dict)


@dataclass(frozen=True)
class Check:
    name: str
    status: Status
    detail: str
    fixes: tuple[str, ...] = ()


@dataclass(frozen=True)
class Report:
    checks: tuple[Check, ...]
    profile: dict[str, Any]

    @property
    def ok(self) -> bool:
        """No check failed. Warnings do not stop a run."""
        return all(c.status != "fail" for c in self.checks)

    @property
    def fixes(self) -> list[str]:
        return [fix for c in self.checks for fix in c.fixes]


# --- reading --------------------------------------------------------------------------


def _error_kind(e: psycopg.Error) -> str:
    """The class and SQLSTATE only: the server's text can carry a host or a user."""
    code = getattr(e, "sqlstate", None)
    return f"{type(e).__name__} ({code})" if code else type(e).__name__


def _iso(value: Any) -> str | None:
    if value is None:
        return None
    return value.isoformat() if isinstance(value, datetime) else str(value)


def read_facts(conn: psycopg.Connection) -> Facts:
    """Run every preflight query as the connection's user. Never raises for a query the
    user may not run; that fact is None instead."""
    errors: dict[str, str] = {}

    def attempt(name: str, fn: Callable[[], Any]) -> Any:
        try:
            return fn()
        except psycopg.Error as e:
            errors[name] = _error_kind(e)
            return None

    identity = attempt("identity", lambda: conn.execute(sql.SQL_PREFLIGHT_IDENTITY).fetchone())
    user, database, version, is_admin = identity or ("", "", None, None)

    # Before the metrics read, which sets a statement timeout on this session.
    row = attempt("session", lambda: conn.execute(sql.SQL_PREFLIGHT_SESSION).fetchone())
    session = (
        None
        if row is None
        else {
            "autocommit_before_ddl": str(row[0]),
            "default_transaction_read_only": str(row[1]),
            "statement_timeout": str(row[2]),
        }
    )

    rows = attempt(
        "system_privileges",
        lambda: conn.execute(
            sql.SQL_PREFLIGHT_SYSTEM_PRIVILEGES, (list(SYSTEM_PRIVILEGES),)
        ).fetchall(),
    )
    system_privileges = None if rows is None else {str(p): bool(ok) for p, ok in rows}

    rows = attempt("tables", lambda: conn.execute(sql.SQL_PREFLIGHT_TABLE_PRIVILEGES).fetchall())
    tables = (
        None
        if rows is None
        else tuple(
            TablePrivileges(int(r[0]), str(r[1]), str(r[2]), bool(r[3]), bool(r[4]), bool(r[5]))
            for r in rows
        )
    )

    buffer = attempt("settings", lambda: conn.execute(sql.SQL_PREFLIGHT_BACKFILL_BUFFER).fetchone())
    auto_stats = attempt(
        "settings", lambda: conn.execute(sql.SQL_PLANNER_CLUSTER_AUTO_STATS).fetchone()
    )
    settings = (
        None
        if buffer is None or auto_stats is None
        else {"backfill_buffer": str(buffer[0]), "cluster_auto_stats": _bool(auto_stats[0])}
    )

    rows = attempt("backups", lambda: conn.execute(sql.SQL_PREFLIGHT_BACKUP_SCHEDULES).fetchall())
    backups = (
        None
        if rows is None
        else tuple(
            BackupSchedule(str(r[0]), str(r[1]), str(r[2]), _iso(r[3]), str(r[4]), str(r[5]))
            for r in rows
        )
    )

    snapshot = metrics.read_snapshot(conn, timeout_seconds=METRICS_TIMEOUT_SECONDS)
    if snapshot.status == "unavailable":
        # The snapshot keeps the server's first line for the controller's log; preflight
        # output may be shown to anyone, so it keeps only the class.
        kind = snapshot.error.split(":", 1)[0]
        errors["metrics"] = kind
        snapshot = Snapshot.unavailable(kind)

    return Facts(
        user=str(user),
        database=str(database),
        version=None if version is None else str(version),
        is_admin=None if is_admin is None else bool(is_admin),
        session=session,
        system_privileges=system_privileges,
        tables=tables,
        snapshot=snapshot,
        settings=settings,
        backups=backups,
        errors=errors,
    )


def _bool(value: Any) -> bool:
    if isinstance(value, str):
        return value.strip().lower() in ("true", "t", "on", "1")
    return bool(value)


# --- judging --------------------------------------------------------------------------

_VERSION = re.compile(r"CockroachDB (?:CCL|OSS) (v(\d+)\.(\d+)\.\d+\S*)")
_BYTE_SIZE = re.compile(r"^\s*([0-9]+(?:\.[0-9]+)?)\s*([KMGTP]i?B|B)?\s*$")
_UNITS = {
    "B": 1,
    "KB": 10**3,
    "MB": 10**6,
    "GB": 10**9,
    "TB": 10**12,
    "PB": 10**15,
    "KiB": 2**10,
    "MiB": 2**20,
    "GiB": 2**30,
    "TiB": 2**40,
    "PiB": 2**50,
}


def parse_byte_size(text: str) -> int | None:
    """A byte size as SHOW CLUSTER SETTING prints it ("512 MiB"), or None."""
    m = _BYTE_SIZE.match(text)
    if not m:
        return None
    return int(float(m.group(1)) * _UNITS[m.group(2) or "B"])


def _version(facts: Facts) -> tuple[Check, str | None]:
    m = _VERSION.search(facts.version or "")
    if not m:
        why = "could not be read" if facts.version is None else "is not a CockroachDB version"
        return Check("version", "fail", f"the server version {why}"), None
    release, major_minor = m.group(1), f"{m.group(2)}.{m.group(3)}"
    supported = ", ".join(f"v{v}" for v in SUPPORTED_VERSIONS)
    if major_minor not in SUPPORTED_VERSIONS:
        detail = f"CockroachDB {release} is not supported; supported releases: {supported}"
        return Check("version", "fail", detail), release
    return Check("version", "pass", f"CockroachDB {release} is supported"), release


def _session(facts: Facts) -> Check:
    s = facts.session
    if s is None:
        return Check("session", "fail", "session defaults could not be read")
    if _bool(s["default_transaction_read_only"]):
        return Check(
            "session",
            "fail",
            "transactions are read-only by default for this user; the console cannot "
            "change anything",
            (sql.alter_role_read_write(facts.user),),
        )
    notes = [
        f"autocommit_before_ddl is {s['autocommit_before_ddl']} by default; the console "
        "turns it off in its own swap session"
    ]
    if s["statement_timeout"] not in ("0", "0s", "0ms", ""):
        notes.append(
            f"statement_timeout defaults to {s['statement_timeout']}; a long index build "
            "can outlast it. Consider ALTER ROLE ... RESET statement_timeout for this user"
        )
        return Check("session", "warn", "; ".join(notes))
    return Check("session", "pass", "; ".join(notes))


def _user(facts: Facts) -> Check:
    if facts.is_admin is None:
        return Check("user", "warn", "could not tell whether the user is an admin")
    if facts.is_admin:
        return Check(
            "user",
            "warn",
            f"{sql.display_ident(facts.user)} is a member of admin. That works, but the "
            "console needs only the privileges below; run it as a dedicated user without "
            "admin",
        )
    return Check("user", "pass", f"{sql.display_ident(facts.user)} is not an admin")


def _system_privileges(facts: Facts) -> list[Check]:
    checks = []
    granted = facts.system_privileges
    for privilege, why in SYSTEM_PRIVILEGES.items():
        if granted is not None and granted.get(privilege):
            checks.append(Check(f"privilege {privilege}", "pass", f"granted; needed for {why}"))
            continue
        optional = privilege in OPTIONAL_PRIVILEGES
        detail = (
            f"could not be checked; needed for {why}"
            if granted is None
            else f"missing; needed for {why}"
        )
        if optional:
            detail += ". Without it, enter backup times by hand as blackout windows"
        checks.append(
            Check(
                f"privilege {privilege}",
                "warn" if optional else "fail",
                detail,
                (sql.grant_system_privilege(privilege, facts.user),),
            )
        )
    return checks


SCHEMA_USAGE_NEED = "index DDL on tables outside the public schema"


def _schema_usage(facts: Facts, scope: Collection[int] | None) -> Check:
    if facts.tables is None:
        return Check(
            "privilege USAGE",
            "fail",
            f"schema privileges could not be read; needed for {SCHEMA_USAGE_NEED}",
        )
    tables = [t for t in facts.tables if scope is None or t.table_id in scope]
    if not tables:
        return Check("privilege USAGE", "warn", "no tables in scope to check")
    schemas = sorted({t.schema for t in tables})
    missing = sorted({t.schema for t in tables if not t.can_use_schema})
    if not missing:
        detail = f"held on all {len(schemas)} schemas in scope; needed for {SCHEMA_USAGE_NEED}"
        return Check("privilege USAGE", "pass", detail)
    names = ", ".join(
        f"{sql.display_ident(facts.database)}.{sql.display_ident(s)}" for s in missing[:5]
    )
    more = f" and {len(missing) - 5} more" if len(missing) > 5 else ""
    return Check(
        "privilege USAGE",
        "fail",
        f"missing on {len(missing)} of {len(schemas)} schemas in scope ({names}{more}); "
        f"needed for {SCHEMA_USAGE_NEED}",
        tuple(sql.grant_schema_usage(facts.database, s, facts.user) for s in missing),
    )


def _table_privileges(facts: Facts, scope: Collection[int] | None) -> list[Check]:
    if facts.tables is None:
        return [
            Check(f"privilege {p}", "fail", f"table privileges could not be read; needed for {why}")
            for p, why in TABLE_PRIVILEGES.items()
        ]
    tables = [t for t in facts.tables if scope is None or t.table_id in scope]
    if not tables:
        return [
            Check(f"privilege {p}", "warn", "no tables in scope to check") for p in TABLE_PRIVILEGES
        ]

    def lacks(t: TablePrivileges) -> list[str]:
        return [p for p, ok in (("CREATE", t.can_create), ("SELECT", t.can_select)) if not ok]

    def display(t: TablePrivileges) -> str:
        return ".".join(sql.display_ident(p) for p in (facts.database, t.schema, t.name))

    # One GRANT per table naming all it lacks, or one per schema when it has several
    # tables and every one lacks the same privileges.
    fixes: list[str] = []
    by_schema: dict[str, list[TablePrivileges]] = {}
    for t in tables:
        by_schema.setdefault(t.schema, []).append(t)
    for schema, members in by_schema.items():
        needs = [lacks(t) for t in members]
        if len(members) > 1 and needs[0] and all(n == needs[0] for n in needs):
            fixes.append(
                sql.grant_schema_table_privileges(needs[0], facts.database, schema, facts.user)
            )
            continue
        for t, need in zip(members, needs, strict=True):
            if need:
                fixes.append(
                    sql.grant_table_privileges(need, (facts.database, t.schema, t.name), facts.user)
                )

    checks = []
    attached = False
    for privilege, why in TABLE_PRIVILEGES.items():
        missing = [t for t in tables if privilege in lacks(t)]
        if not missing:
            detail = f"held on all {len(tables)} tables in scope; needed for {why}"
            checks.append(Check(f"privilege {privilege}", "pass", detail))
            continue
        names = ", ".join(display(t) for t in missing[:5])
        more = f" and {len(missing) - 5} more" if len(missing) > 5 else ""
        detail = (
            f"missing on {len(missing)} of {len(tables)} tables in scope ({names}{more}); "
            f"needed for {why}"
        )
        # The GRANTs cover both privileges; attach them to the first failing check only
        # so the report lists each once.
        checks.append(
            Check(f"privilege {privilege}", "fail", detail, () if attached else tuple(fixes))
        )
        attached = True
    return checks


def _metrics(snap: Snapshot) -> Check:
    if snap.status == "unavailable":
        return Check(
            "metrics", "fail", "node metrics could not be read over SQL (needs VIEWCLUSTERMETADATA)"
        )
    if snap.stale_nodes:
        nodes = ", ".join(f"n{n}" for n in snap.stale_nodes)
        return Check(
            "metrics",
            "warn",
            f"{nodes} not reporting yet (a node that just started takes a few seconds); "
            "run preflight again shortly",
        )
    return Check("metrics", "pass", f"{len(snap.nodes)} nodes and {len(snap.stores)} stores report")


def _disk(snap: Snapshot, floor: float) -> Check:
    stores = [s for s in snap.stores if s.free_fraction is not None]
    if not stores:
        return Check("disk", "fail", "free disk is unknown: no store reported its space")
    fullest = min(stores, key=lambda s: s.free_fraction or 0.0)
    free = fullest.free_fraction or 0.0
    where = f"s{fullest.store_id} on n{fullest.node_id}"
    if free < floor:
        return Check(
            "disk",
            "fail",
            f"{where} has {free:.0%} free, under the {floor:.0%} floor; free space first",
        )
    return Check(
        "disk",
        "pass",
        f"fullest store {where} has {free:.0%} free "
        f"({human_bytes(int(fullest.available_bytes or 0))}); floor {floor:.0%}",
    )


def _settings(facts: Facts) -> tuple[Check, int | None]:
    if facts.settings is None:
        return Check("settings", "fail", "cluster settings could not be read"), None
    raw = str(facts.settings["backfill_buffer"])
    buffer = parse_byte_size(raw)
    stats = "on" if facts.settings["cluster_auto_stats"] else "off"
    if buffer is None:
        return Check("settings", "warn", f"backfill buffer {raw!r} could not be read"), None
    detail = f"backfill buffer {raw}; automatic statistics {stats} for the cluster"
    return Check("settings", "pass", detail), buffer


def _backups(facts: Facts) -> Check:
    if facts.backups is None:
        return Check(
            "backups",
            "warn",
            "backup schedules could not be read; enter backup times by hand as blackouts",
        )
    n = len(facts.backups)
    s = "" if n == 1 else "s"
    nexts = sorted(b.next_run for b in facts.backups if b.next_run and b.backup_type == "FULL")
    when = f"; next full backup {nexts[0]}" if nexts else ""
    return Check("backups", "pass", f"{n} backup schedule{s} found{when}")


def evaluate(
    facts: Facts,
    *,
    disk_free_floor: float = DEFAULT_DISK_FREE_FLOOR,
    scope: Collection[int] | None = None,
    checked_at: str = "",
) -> Report:
    """Judge the facts. scope, when given, limits the table checks to those table IDs."""
    version, release = _version(facts)
    settings, buffer = _settings(facts)
    snap = facts.snapshot
    checks = (
        version,
        _session(facts),
        _user(facts),
        *_system_privileges(facts),
        *_table_privileges(facts, scope),
        _schema_usage(facts, scope),
        _metrics(snap),
        _disk(snap, disk_free_floor),
        settings,
        _backups(facts),
    )
    reporting = [n for n in snap.nodes if not n.not_reporting]
    profile: dict[str, Any] = {
        "checked_at": checked_at,
        "ok": all(c.status != "fail" for c in checks),
        "user": facts.user,
        "database": facts.database,
        "version": release,
        "node_count": len(snap.nodes),
        "nodes": [{"node_id": n.node_id, "total_mem_bytes": n.total_mem_bytes} for n in snap.nodes],
        "node_memory_min_bytes": (
            min(n.total_mem_bytes or 0.0 for n in reporting) if reporting else None
        ),
        "stores": [
            {
                "node_id": s.node_id,
                "store_id": s.store_id,
                "capacity_bytes": s.capacity_bytes,
                "available_bytes": s.available_bytes,
            }
            for s in snap.stores
        ],
        "backfill_buffer_bytes": buffer,
        "cluster_auto_stats": None
        if facts.settings is None
        else facts.settings["cluster_auto_stats"],
        "backups": (
            None if facts.backups is None else [dataclasses.asdict(b) for b in facts.backups]
        ),
        "problems": [c.name for c in checks if c.status != "pass"],
    }
    return Report(checks=checks, profile=profile)


def run(
    conn: psycopg.Connection,
    *,
    disk_free_floor: float = DEFAULT_DISK_FREE_FLOOR,
    scope: Collection[int] | None = None,
    checked_at: str = "",
) -> Report:
    return evaluate(
        read_facts(conn), disk_free_floor=disk_free_floor, scope=scope, checked_at=checked_at
    )


# --- the report a person reads --------------------------------------------------------

_MARK = {"pass": "ok  ", "warn": "WARN", "fail": "FAIL"}


def render(report: Report) -> str:
    fails = sum(c.status == "fail" for c in report.checks)
    warns = sum(c.status == "warn" for c in report.checks)
    p = report.profile
    who = (
        f"as {sql.display_ident(p['user'])} on {sql.display_ident(p['database'])}"
        if p["user"]
        else ""
    )
    if fails:
        s = "" if fails == 1 else "s"
        head = f"Preflight {who}: {fails} problem{s}"
    else:
        head = f"Preflight {who}: ready"
    if warns:
        head += f", {warns} warning{'' if warns == 1 else 's'}"
    width = max(len(c.name) for c in report.checks)
    lines = [head + ".", ""]
    lines += [f"  {_MARK[c.status]}  {c.name:<{width}}  {c.detail}" for c in report.checks]
    if report.fixes:
        lines += ["", "To fix, run as an admin:"] + [f"  {fix}" for fix in report.fixes]
    return "\n".join(lines) + "\n"
