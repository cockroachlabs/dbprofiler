"""Index-rebuild planner: inspect one database and write the tasks that rebuild its
secondary indexes.

Everything it knows comes from catalog and statistics views (see the SQL_PLANNER_*
constants): index definitions from crdb_internal.table_indexes, sizes from span
statistics, row counts from existing table statistics, and hinted indexes from
statement fingerprints. It never reads a customer table.

The planner is split in two so most of it is testable without a database:
read_catalog() runs the queries, parse_catalog() turns rows into a Catalog, and plan()
turns a Catalog into tasks and edges.

One task per table, holding the resource key table:<id>. The task rebuilds the table's
secondary indexes one after another, largest first, so all the work on a table runs
in one lane slot and never overlaps. A large or huge table with two or more indexes
also turns automatic statistics off for itself first and puts the original setting
back exactly as it was at the end, inside the same task: otherwise every CREATE INDEX
would be followed by a full statistics refresh of a large table.
"""

from __future__ import annotations

import re
from collections.abc import Iterable, Mapping, Sequence
from dataclasses import dataclass, field
from typing import Any

import psycopg
from psycopg.rows import dict_row

from jobconsole import sql
from jobconsole.control import store
from jobconsole.model import SIZE_CLASSES, NewTask
from jobconsole.processors.base import (
    FINAL_HEALTH_WINDOW_SECONDS,
    HEALTH_WINDOW_SECONDS,
    windows_seconds,
)
from jobconsole.sizing import (
    RateTable,
    SizeThresholds,
    Sizing,
    human_bytes,
    size_class,
    size_index_rebuild,
)

KIND = "index_rebuild"

# Suffixes the executor gives the copy it builds and the original it retires. An index
# that already carries one is left over from an earlier run, never something to rebuild.
COPY_SUFFIX = "__rb"
OLD_SUFFIX = "__rb_old"

AUTO_STATS_OPTION = "sql_stats_automatic_collection_enabled"

ACTION_REBUILD_TABLE = "rebuild_table"


def copy_name(index_name: str) -> str:
    return index_name + COPY_SUFFIX


def old_name(index_name: str) -> str:
    return index_name + OLD_SUFFIX


# --- catalog -------------------------------------------------------------------------


@dataclass(frozen=True)
class TableInfo:
    table_id: int
    database_id: int
    database: str
    schema: str
    name: str
    live_bytes: int | None
    row_count: int | None  # from table statistics; None when the table has none
    auto_stats: str | None  # the table's own option: "true", "false", or None if unset

    @property
    def display(self) -> str:
        return ".".join(sql.display_ident(p) for p in (self.database, self.schema, self.name))


@dataclass(frozen=True)
class IndexInfo:
    table_id: int
    index_id: int
    name: str
    is_primary: bool
    is_unique: bool
    is_inverted: bool
    is_sharded: bool
    visibility: float
    create_statement: str
    live_bytes: int | None


@dataclass(frozen=True)
class ForeignKey:
    """A foreign key, in any database, that a unique index of this one serves."""

    table: str  # the referencing table, database.schema.name
    constraint: str


@dataclass(frozen=True)
class Catalog:
    tables: dict[int, TableInfo]
    indexes: tuple[IndexInfo, ...]
    hinted: frozenset[tuple[str, str]]  # (table name, index name)
    cluster_auto_stats: bool
    # (table_id, index_id) -> the foreign keys that index serves.
    foreign_keys: Mapping[tuple[int, int], tuple[ForeignKey, ...]] = field(default_factory=dict)
    # (table_id, index_id) -> views and functions that name the index, by name where
    # known; None for one the catalog gives no name for.
    named_by: Mapping[tuple[int, int], tuple[str | None, ...]] = field(default_factory=dict)


def _bool(value: Any) -> bool:
    if isinstance(value, bool):
        return value
    text = str(value).strip().lower()
    if text in ("t", "true"):
        return True
    if text in ("f", "false"):
        return False
    raise ValueError(f"not a boolean: {value!r}")


def _int_or_none(value: Any) -> int | None:
    if value is None or value == "":
        return None
    return int(value)


def _auto_stats_option(reloptions: str) -> str | None:
    for option in (reloptions or "").split(","):
        key, _, value = option.partition("=")
        if key.strip() == AUTO_STATS_OPTION:
            return value.strip().lower()
    return None


def parse_catalog(
    *,
    tables: Iterable[Mapping[str, Any]],
    indexes: Iterable[Mapping[str, Any]],
    span_stats: Iterable[Mapping[str, Any]],
    hinted_queries: Iterable[str],
    cluster_auto_stats: bool,
    foreign_keys: Iterable[Mapping[str, Any]] = (),
    index_dependents: Iterable[Mapping[str, Any]] = (),
) -> Catalog:
    table_bytes: dict[int, int] = {}
    index_bytes: dict[tuple[int, int], int] = {}
    for r in span_stats:
        live = _int_or_none(r["live_bytes"])
        if live is None:
            continue
        index_id = _int_or_none(r["index_id"])
        if index_id is None:
            table_bytes[int(r["table_id"])] = live
        else:
            index_bytes[(int(r["table_id"]), index_id)] = live

    parsed_tables = {}
    for r in tables:
        tid = int(r["table_id"])
        rows = _int_or_none(r["estimated_row_count"])
        parsed_tables[tid] = TableInfo(
            table_id=tid,
            database_id=int(r["database_id"]),
            database=r["database_name"],
            schema=r["schema_name"],
            name=r["table_name"],
            live_bytes=table_bytes.get(tid),
            # A table with no statistics shows an estimate of 0. An empty table with
            # statistics looks the same, and needs no row count either.
            row_count=rows if rows else None,
            auto_stats=_auto_stats_option(r["reloptions"]),
        )

    parsed_indexes = tuple(
        IndexInfo(
            table_id=int(r["table_id"]),
            index_id=int(r["index_id"]),
            name=r["index_name"],
            is_primary=r["index_type"] == "primary",
            is_unique=_bool(r["is_unique"]),
            is_inverted=_bool(r["is_inverted"]),
            is_sharded=_bool(r["is_sharded"]),
            visibility=float(r["visibility"]),
            create_statement=r["create_statement"],
            live_bytes=index_bytes.get((int(r["table_id"]), int(r["index_id"]))),
        )
        for r in indexes
    )
    fks: dict[tuple[int, int], list[ForeignKey]] = {}
    for r in foreign_keys:
        table = ".".join(
            sql.display_ident(r[k]) for k in ("database_name", "schema_name", "table_name")
        )
        key = (int(r["table_id"]), int(r["index_id"]))
        fks.setdefault(key, []).append(ForeignKey(table=table, constraint=r["constraint_name"]))
    named: dict[tuple[int, int], list[str | None]] = {}
    for r in index_dependents:
        parts = [r.get(k) for k in ("database_name", "schema_name", "dependent_name")]
        name = ".".join(sql.display_ident(p) for p in parts) if all(parts) else None
        named.setdefault((int(r["table_id"]), int(r["index_id"])), []).append(name)
    return Catalog(
        tables=parsed_tables,
        indexes=parsed_indexes,
        hinted=frozenset(hinted_pairs(hinted_queries)),
        cluster_auto_stats=cluster_auto_stats,
        foreign_keys={
            k: tuple(sorted(v, key=lambda f: (f.table, f.constraint))) for k, v in fks.items()
        },
        named_by={k: tuple(v) for k, v in named.items()},
    )


def read_catalog(conn: psycopg.Connection) -> Catalog:
    """Read the catalog of the connection's current database."""
    with conn.cursor(row_factory=dict_row) as cur:
        tables = cur.execute(sql.SQL_PLANNER_LIST_TABLES).fetchall()
        indexes = cur.execute(sql.SQL_PLANNER_LIST_INDEXES).fetchall()
        span_stats = cur.execute(sql.SQL_PLANNER_SPAN_STATS).fetchall()
        queries = [r["query"] for r in cur.execute(sql.SQL_PLANNER_HINTED_QUERIES)]
        foreign_keys = cur.execute(sql.SQL_PLANNER_FOREIGN_KEYS).fetchall()
        dependents = cur.execute(sql.SQL_PLANNER_INDEX_DEPENDENTS).fetchall()
        unnamed = [r["dependent_id"] for r in dependents if r["dependent_name"] is None]
        functions = {
            r["function_id"]: r
            for r in (cur.execute(sql.SQL_FUNCTION_NAMES) if unnamed else ())
            if r["function_id"] in unnamed
        }
    dependents = [
        r
        | {
            "database_name": f["database_name"],
            "schema_name": f["schema_name"],
            "dependent_name": f["function_name"],
        }
        if (f := functions.get(r["dependent_id"])) and r["dependent_name"] is None
        else r
        for r in dependents
    ]
    setting = conn.execute(sql.SQL_PLANNER_CLUSTER_AUTO_STATS).fetchone()[0]
    return parse_catalog(
        tables=tables,
        indexes=indexes,
        span_stats=span_stats,
        hinted_queries=queries,
        cluster_auto_stats=_bool(setting),
        foreign_keys=foreign_keys,
        index_dependents=dependents,
    )


# --- hinted indexes ------------------------------------------------------------------

_HINT_IDENT = r'(?:"(?:[^"]|"")+"|[A-Za-z_][A-Za-z0-9_$]*)'
_HINT = re.compile(
    rf"(?P<table>{_HINT_IDENT})\s*@\s*"
    rf"(?:\{{\s*FORCE_INDEX\s*=\s*(?P<forced>{_HINT_IDENT})[^}}]*\}}|(?P<index>{_HINT_IDENT}))"
)


def hinted_pairs(queries: Iterable[str]) -> set[tuple[str, str]]:
    """(table, index) pairs named by table@index or table@{FORCE_INDEX=index} hints.

    The table is the last part of a qualified name. Hints by index ID (t@[3]) and
    hints that name no index are ignored.
    """
    found = set()
    for query in queries:
        for m in _HINT.finditer(query):
            index = m.group("forced") or m.group("index")
            if index:
                found.add((sql.unquote_ident(m.group("table")), sql.unquote_ident(index)))
    return found


# --- the plan ------------------------------------------------------------------------


@dataclass
class Plan:
    database: str
    tasks: list[NewTask] = field(default_factory=list)
    edges: list[tuple[int, int]] = field(default_factory=list)  # (task, depends_on) indexes
    warnings: list[str] = field(default_factory=list)  # needs a person's attention
    notes: list[str] = field(default_factory=list)  # decisions the planner made


def _table_spec(table: TableInfo) -> dict[str, Any]:
    return {
        "kind": KIND,
        "database": table.database,
        "schema": table.schema,
        "table_name": table.name,
        "table": table.display,
        "table_id": table.table_id,
        "table_bytes": table.live_bytes or 0,
        "has_stats": table.row_count is not None,
        "row_count": table.row_count,
    }


def _index_entry(
    table: TableInfo,
    index: IndexInfo,
    *,
    hinted: bool,
    rates: RateTable,
    thresholds: SizeThresholds,
    foreign_keys: Sequence[ForeignKey] = (),
) -> dict[str, Any]:
    definition = sql.parse_create_index(index.create_statement)
    sizing = size_index_rebuild(
        table.live_bytes or 0, index.live_bytes or 0, rates=rates, thresholds=thresholds
    )
    return {
        "index": {
            "name": index.name,
            "index_id": index.index_id,
            "create_statement": index.create_statement,
            "unique": index.is_unique,
            "inverted": index.is_inverted,
            "sharded": index.is_sharded,
            "partial": definition.partial,
            "storing": definition.storing,
            "visibility": index.visibility,
            "hinted_by_app": hinted,
            "bytes": index.live_bytes or 0,
        },
        "health_windows": health_windows(index.visibility, hinted=hinted),
        # Foreign keys this index serves. Dropping the old index moves them to the copy.
        "referenced_by": [{"table": f.table, "constraint": f.constraint} for f in foreign_keys],
        "copy_name": copy_name(index.name),
        "old_name": old_name(index.name),
        "sizing": sizing.to_json(),
    }


def health_windows(visibility: float, *, hinted: bool) -> int:
    """How many health windows the executor holds while rebuilding one index: one after
    hiding the original (none if it was never visible, as there is nothing to hide), and
    one more after the swap for an index the application names in hints."""
    return (1 if visibility != 0 else 0) + (1 if hinted else 0)


def _table_sizing(entries: Sequence[Mapping[str, Any]]) -> Sizing:
    """The whole table's work: the sum of its rebuilds, in the lane of the largest. They
    run one at a time and each old index is dropped before the next build starts, so
    the most extra disk held at once is the largest index."""
    sizings = [Sizing.from_json(e["sizing"]) for e in entries]
    largest = max(sizings, key=lambda s: (SIZE_CLASSES.index(s.size_class), s.work_bytes))
    count = len(sizings)
    reason = largest.reason if count == 1 else f"{count} index rebuilds; largest {largest.reason}"
    return Sizing(
        size_class=largest.size_class,
        work_bytes=sum(s.work_bytes for s in sizings),
        est_seconds=sum(s.est_seconds for s in sizings),
        reason=reason,
        disk_bytes=max(s.disk_bytes for s in sizings),
        backfill=any(s.backfill for s in sizings),
    )


def _table_task(
    table: TableInfo, entries: list[dict[str, Any]], *, turn_off: bool, restore: str | None
) -> NewTask:
    entries = sorted(entries, key=lambda e: e["sizing"]["work_bytes"], reverse=True)
    sizing = _table_sizing(entries)
    count = len(entries)
    spec = _table_spec(table) | {
        "action": ACTION_REBUILD_TABLE,
        "indexes": entries,
        "auto_stats": {"turn_off": turn_off, "restore": restore if turn_off else None},
        "sizing": sizing.to_json(),
        "health_windows": sum(e["health_windows"] for e in entries),
    }
    return NewTask(
        kind=KIND,
        name=f"rebuild {count} {'index' if count == 1 else 'indexes'} on {table.display}",
        size_class=sizing.size_class,
        resource_keys=(f"table:{table.table_id}",),
        spec=spec,
        priority=sizing.work_bytes,
    )


def plan(
    catalog: Catalog,
    *,
    rates: RateTable | None = None,
    thresholds: SizeThresholds | None = None,
) -> Plan:
    rates = rates or RateTable()
    thresholds = thresholds or SizeThresholds()
    database = next(iter(catalog.tables.values())).database if catalog.tables else ""
    result = Plan(database=database)

    per_table: dict[int, list[dict[str, Any]]] = {}
    for index in catalog.indexes:
        table = catalog.tables.get(index.table_id)
        if index.is_primary or table is None:
            continue
        if index.name.endswith((COPY_SUFFIX, OLD_SUFFIX)):
            result.warnings.append(
                f"{sql.display_ident(index.name)} on {table.display} looks left over from an "
                "earlier rebuild; it is not planned. Check it and drop it by hand if unused."
            )
            continue
        key = (table.table_id, index.index_id)
        if catalog.named_by.get(key):
            names = [n for n in catalog.named_by[key] if n]
            others = len(catalog.named_by[key]) - len(names)
            listed = names + (
                [
                    f"{others} other view{'' if others == 1 else 's'} or function"
                    f"{'' if others == 1 else 's'}"
                ]
                if others
                else []
            )
            result.warnings.append(
                f"{sql.display_ident(index.name)} on {table.display} is not planned: it is "
                f"named by {', '.join(listed)}, and an index cannot be renamed while a view "
                "or function names it."
            )
            continue
        hinted = (table.name, index.name) in catalog.hinted
        per_table.setdefault(table.table_id, []).append(
            _index_entry(
                table,
                index,
                hinted=hinted,
                rates=rates,
                thresholds=thresholds,
                foreign_keys=catalog.foreign_keys.get(key, ()),
            )
        )

    for table_id in per_table:
        table = catalog.tables[table_id]
        if table.live_bytes is None:
            result.warnings.append(
                f"{table.display} has no span statistics; it is sized as 0 bytes."
            )

    tasks = []
    for table_id, entries in per_table.items():
        table = catalog.tables[table_id]
        big = size_class(table.live_bytes or 0, thresholds) in ("large", "huge")
        turn_off = big and len(entries) >= 2
        if turn_off and not catalog.cluster_auto_stats:
            turn_off = False
            if not any("cluster" in n for n in result.notes):
                result.notes.append(
                    "Automatic statistics are off for the cluster; no table needs to turn them off."
                )
        elif turn_off and table.auto_stats == "false":
            turn_off = False
            result.notes.append(
                f"Automatic statistics are already off for {table.display}; "
                "its rebuilds leave the setting untouched."
            )
        restore = "reset" if table.auto_stats is None else table.auto_stats
        tasks.append(_table_task(table, entries, turn_off=turn_off, restore=restore))

    # Largest table first.
    result.tasks = sorted(tasks, key=lambda t: t.priority, reverse=True)
    return result


def ordered(plan: Plan) -> list[int]:
    """Task indexes in an order that respects every edge, highest priority first among
    the tasks that are free to go, plan order breaking ties."""
    waiting_on: dict[int, set[int]] = {i: set() for i in range(len(plan.tasks))}
    for task, depends_on in plan.edges:
        waiting_on[task].add(depends_on)
    done: list[int] = []
    left = set(waiting_on)
    while left:
        free = [i for i in left if not waiting_on[i] - set(done)]
        if not free:
            raise ValueError("the plan's edges form a cycle")
        pick = min(free, key=lambda i: (-plan.tasks[i].priority, i))
        done.append(pick)
        left.remove(pick)
    return done


def _duration(seconds: int) -> str:
    if seconds < 60:
        return f"{seconds}s"
    minutes, s = divmod(seconds, 60)
    if minutes < 60:
        return f"{minutes}m {s:02d}s"
    hours, m = divmod(minutes, 60)
    return f"{hours}h {m:02d}m"


def _flags(entry: Mapping[str, Any]) -> list[str]:
    index = entry["index"]
    flags = []
    if index["hinted_by_app"]:
        flags.append("hinted")
    if index["unique"]:
        flags.append("unique")
    fks = len(entry.get("referenced_by", ()))
    if fks:
        flags.append(f"{fks} foreign key{'' if fks == 1 else 's'}")
    if index["partial"]:
        flags.append("partial")
    if index["inverted"]:
        flags.append("inverted")
    if index["sharded"]:
        flags.append("hash-sharded")
    if index["visibility"] == 0:
        flags.append("not visible")
    elif index["visibility"] < 1:
        flags.append(f"visibility {index['visibility']:.2f}")
    return flags


def _windows(count: int) -> str:
    return f"{count} health window{'' if count == 1 else 's'}"


def render_plan(
    plan: Plan,
    *,
    health_window_seconds: float = HEALTH_WINDOW_SECONDS,
    final_health_window_seconds: float = FINAL_HEALTH_WINDOW_SECONDS,
) -> str:
    """The dry-run plan an operator approves: every table task in order, with its size
    class, work and estimated time, and under it the steps it runs: auto stats off,
    each index with its flags, and the restore.

    Estimated times count the health windows the task holds as well as its builds, each
    window at its shortest: a window that sees hold or pause restarts and lasts longer.
    """
    between, final = int(health_window_seconds), int(final_health_window_seconds)

    def waits(t: NewTask) -> int:
        return int(windows_seconds(t.spec.get("health_windows", 0), between, final))

    indexes = sum(len(t.spec["indexes"]) for t in plan.tasks)
    total_work = sum(t.spec["sizing"]["work_bytes"] for t in plan.tasks)
    building = sum(t.spec["sizing"]["est_seconds"] for t in plan.tasks)
    windows = sum(t.spec.get("health_windows", 0) for t in plan.tasks)
    waiting = sum(waits(t) for t in plan.tasks)
    lines = [
        f"Index rebuild plan for {plan.database}: {indexes} indexes on "
        f"{len(plan.tasks)} tables, {human_bytes(total_work)} of work, "
        f"about {_duration(building + waiting)} if run one at a time.",
        f"That is {_duration(building)} of building and {_windows(windows)} "
        f"({_duration(between)} between a table's indexes, {_duration(final)} after its "
        "last), longer whenever health holds or pauses the work.",
        "",
    ]
    order = ordered(plan)
    width = len(str(len(order)))
    pad = " " * (width + 2)
    for n, i in enumerate(order, start=1):
        task = plan.tasks[i]
        spec = task.spec
        sizing = spec["sizing"]
        task_windows = spec.get("health_windows", 0)
        head = (
            f"{human_bytes(sizing['work_bytes'])}  "
            f"~{_duration(sizing['est_seconds'] + waits(task))}"
        )
        if task_windows:
            head += f" with {_windows(task_windows)}"
        if not spec["has_stats"]:
            head += "  [no statistics]"
        lines.append(f"{n:>{width}}. {task.size_class:<6}  {task.name}  {head}")
        stats = spec["auto_stats"]
        if stats["turn_off"]:
            lines.append(f"{pad}- auto stats off for the table")
        for entry in spec["indexes"]:
            s = entry["sizing"]
            detail = f"{human_bytes(s['work_bytes'])}  ~{_duration(s['est_seconds'])}"
            flags = _flags(entry)
            if flags:
                detail += "  [" + ", ".join(flags) + "]"
            lines.append(f"{pad}- {sql.display_ident(entry['index']['name'])}  {detail}")
        if stats["turn_off"]:
            form = "RESET" if stats["restore"] == "reset" else f"= {stats['restore']}"
            lines.append(f"{pad}- restore auto stats: {AUTO_STATS_OPTION} {form}")
    for heading, items in (("Warnings", plan.warnings), ("Notes", plan.notes)):
        if items:
            lines += ["", f"{heading}:"] + [f"- {item}" for item in items]
    return "\n".join(lines) + "\n"


def write_plan(conn: psycopg.Connection, run_id: Any, plan: Plan) -> Sequence[Any]:
    """Store the plan's tasks and edges in the control database; return task IDs."""
    ids = store.add_tasks(conn, run_id, plan.tasks)
    if plan.edges:
        store.add_edges(conn, run_id, [(ids[t], ids[d]) for t, d in plan.edges])
    return ids
