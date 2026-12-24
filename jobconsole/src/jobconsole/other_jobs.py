"""Jobs the console did not start, summarised in one line for the UI:

    Other jobs: backup running · stats on orders, items · schema change on users

They are observed, never controlled. The console's own jobs and the tables its running
or paused tasks hold are left out, and so are statistics refreshes of system tables,
which CockroachDB runs all the time as housekeeping.
"""

from __future__ import annotations

from collections.abc import Collection, Sequence
from dataclasses import dataclass
from typing import Any

from jobconsole import sql

MAX_TABLES = 3

SCHEMA_CHANGE = "schema change"

# Job types with no table to name, in the order they are listed, and their words.
_COUNTED = (
    ("BACKUP", "backup", "backups"),
    ("RESTORE", "restore", "restores"),
    ("IMPORT", "import", "imports"),
    ("CHANGEFEED", "changefeed", "changefeeds"),
    ("ROW LEVEL TTL", "row-level TTL", "row-level TTL jobs"),
)

_REFRESH_PREFIX = "Table statistics refresh for "


@dataclass(frozen=True)
class Job:
    job_id: int
    job_type: str
    status: str
    # Only for statistics jobs; None for every other type (see SQL_TARGET_OTHER_JOBS).
    stats_description: str | None


@dataclass(frozen=True)
class SchemaChange:
    table_id: int
    table_name: str


@dataclass(frozen=True)
class Reading:
    jobs: Sequence[Job]
    schema_changes: Sequence[SchemaChange]


def read(conn: Any) -> Reading:
    jobs = [Job(int(r[0]), r[1], r[2], r[3]) for r in conn.execute(sql.SQL_TARGET_OTHER_JOBS)]
    changes = [
        SchemaChange(int(r[0]), r[1]) for r in conn.execute(sql.SQL_TARGET_OTHER_SCHEMA_CHANGES)
    ]
    return Reading(jobs, changes)


def _qualified_name(description: str) -> str | None:
    if description.startswith(_REFRESH_PREFIX):
        return description[len(_REFRESH_PREFIX) :].strip()
    _, sep, rest = description.partition(" FROM ")
    if not sep:
        return None
    name = rest.strip().split(" ", 1)[0]
    if not name or name.startswith("["):
        return None
    return name


def _parts(name: str) -> list[str]:
    parts, cur, quoted = [], "", False
    for ch in name:
        if ch == '"':
            quoted = not quoted
        if ch == "." and not quoted:
            parts.append(cur)
            cur = ""
        else:
            cur += ch
    parts.append(cur)
    return parts


def stats_table(description: str | None) -> str | None:
    """The table a statistics job works on, from its description, or None."""
    if not description:
        return None
    name = _qualified_name(description)
    return _parts(name)[-1] if name else None


def _is_stats(job_type: str) -> bool:
    # The query admits three statistics types, all named "... STATS".
    return job_type.endswith(" STATS")


def _is_system(description: str | None) -> bool:
    name = _qualified_name(description or "")
    return bool(name) and _parts(name or "")[0] == "system"


def _tables(names: Sequence[str]) -> str:
    unique = list(dict.fromkeys(names))
    shown = ", ".join(unique[:MAX_TABLES])
    more = len(unique) - MAX_TABLES
    return f"{shown} and {more} more" if more > 0 else shown


def summarize(
    jobs: Sequence[Job],
    schema_changes: Sequence[SchemaChange],
    *,
    own_job_ids: Collection[int],
    own_table_ids: Collection[int],
) -> dict[str, Any]:
    """The line and its groups: {"line": str, "groups": [{"kind", "text", "count",
    "tables"}]}."""
    theirs = [j for j in jobs if j.job_id not in own_job_ids]
    groups: list[dict[str, Any]] = []
    for job_type, one, many in _COUNTED:
        n = sum(j.job_type == job_type for j in theirs)
        if n:
            text = f"{one} running" if n == 1 else f"{n} {many} running"
            groups.append({"kind": one, "text": text, "count": n, "tables": []})

    stats = [j for j in theirs if _is_stats(j.job_type) and not _is_system(j.stats_description)]
    if stats:
        names = [t for t in (stats_table(j.stats_description) for j in stats) if t]
        text = f"stats on {_tables(names)}" if names else "stats running"
        groups.append(
            {
                "kind": "stats",
                "text": text,
                "count": len(stats),
                "tables": list(dict.fromkeys(names)),
            }
        )

    changed = [c.table_name for c in schema_changes if c.table_id not in own_table_ids]
    if changed:
        groups.append(
            {
                "kind": SCHEMA_CHANGE,
                "text": f"{SCHEMA_CHANGE} on {_tables(changed)}",
                "count": len(set(changed)),
                "tables": list(dict.fromkeys(changed)),
            }
        )

    body = " · ".join(g["text"] for g in groups) if groups else "none"
    return {"line": f"Other jobs: {body}", "groups": groups}
