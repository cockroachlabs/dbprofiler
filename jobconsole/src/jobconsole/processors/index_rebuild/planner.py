"""Index-rebuild planner: inspect one database and write the tasks that rebuild its
secondary indexes.

Everything it knows comes from catalog and statistics views (see the SQL_PLANNER_*
constants): index definitions from crdb_internal.table_indexes, sizes from span
statistics, row counts from existing table statistics, and hinted indexes from
statement fingerprints. It never reads a customer table.

The planner is split in two so most of it is testable without a database:
read_catalog() runs the queries, parse_catalog() turns rows into a Catalog, and plan()
turns a Catalog into tasks and edges.

One task per secondary index, holding the resource key table:<id>, so two rebuilds of
one table never overlap. A large or huge table with two or more indexes also gets a
small statistics graph: turn automatic statistics off for the table, rebuild, then put
the original setting back exactly as it was.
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
from jobconsole.model import NewTask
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

ACTION_REBUILD = "rebuild_index"
ACTION_STATS_OFF = "stats_off"
ACTION_STATS_RESTORE = "stats_restore"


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
class Catalog:
    tables: dict[int, TableInfo]
    indexes: tuple[IndexInfo, ...]
    hinted: frozenset[tuple[str, str]]  # (table name, index name)
    cluster_auto_stats: bool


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
    return Catalog(
        tables=parsed_tables,
        indexes=parsed_indexes,
        hinted=frozenset(hinted_pairs(hinted_queries)),
        cluster_auto_stats=cluster_auto_stats,
    )


def read_catalog(conn: psycopg.Connection) -> Catalog:
    """Read the catalog of the connection's current database."""
    with conn.cursor(row_factory=dict_row) as cur:
        tables = cur.execute(sql.SQL_PLANNER_LIST_TABLES).fetchall()
        indexes = cur.execute(sql.SQL_PLANNER_LIST_INDEXES).fetchall()
        span_stats = cur.execute(sql.SQL_PLANNER_SPAN_STATS).fetchall()
        queries = [r["query"] for r in cur.execute(sql.SQL_PLANNER_HINTED_QUERIES)]
    setting = conn.execute(sql.SQL_PLANNER_CLUSTER_AUTO_STATS).fetchone()[0]
    return parse_catalog(
        tables=tables,
        indexes=indexes,
        span_stats=span_stats,
        hinted_queries=queries,
        cluster_auto_stats=_bool(setting),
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


def _rebuild_task(
    table: TableInfo,
    index: IndexInfo,
    *,
    hinted: bool,
    rates: RateTable,
    thresholds: SizeThresholds,
) -> NewTask:
    definition = sql.parse_create_index(index.create_statement)
    sizing = size_index_rebuild(
        table.live_bytes or 0, index.live_bytes or 0, rates=rates, thresholds=thresholds
    )
    spec = _table_spec(table) | {
        "action": ACTION_REBUILD,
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
        "copy_name": copy_name(index.name),
        "old_name": old_name(index.name),
        "stats_graph": False,
        "sizing": sizing.to_json(),
    }
    return NewTask(
        kind=KIND,
        name=f"rebuild {sql.display_ident(index.name)} on {table.display}",
        size_class=sizing.size_class,
        resource_keys=(f"table:{table.table_id}",),
        spec=spec,
        priority=sizing.work_bytes,
    )


def _stats_task(table: TableInfo, action: str, restore: str, priority: int) -> NewTask:
    verb = "statistics off" if action == ACTION_STATS_OFF else "restore statistics"
    sizing = Sizing(size_class="small", work_bytes=0, est_seconds=1, reason="table setting change")
    return NewTask(
        kind=KIND,
        name=f"{verb} on {table.display}",
        size_class="small",
        resource_keys=(f"table:{table.table_id}",),
        spec=_table_spec(table)
        | {"action": action, "restore": restore, "sizing": sizing.to_json()},
        priority=priority,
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

    per_table: dict[int, list[NewTask]] = {}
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
        hinted = (table.name, index.name) in catalog.hinted
        per_table.setdefault(table.table_id, []).append(
            _rebuild_task(table, index, hinted=hinted, rates=rates, thresholds=thresholds)
        )

    for table_id in per_table:
        table = catalog.tables[table_id]
        if table.live_bytes is None:
            result.warnings.append(
                f"{table.display} has no span statistics; it is sized as 0 bytes."
            )

    # Largest table first, and largest rebuild first within a table.
    def table_work(tid: int) -> int:
        return max(t.priority for t in per_table[tid])

    for table_id in sorted(per_table, key=table_work, reverse=True):
        table = catalog.tables[table_id]
        rebuilds = sorted(per_table[table_id], key=lambda t: t.priority, reverse=True)
        big = size_class(table.live_bytes or 0, thresholds) in ("large", "huge")
        graph = big and len(rebuilds) >= 2
        if graph and not catalog.cluster_auto_stats:
            graph = False
            if not any("cluster" in n for n in result.notes):
                result.notes.append(
                    "Automatic statistics are off for the cluster; no statistics graph is needed."
                )
        elif graph and table.auto_stats == "false":
            graph = False
            result.notes.append(
                f"Automatic statistics are already off for {table.display}; "
                "its rebuilds run without a statistics graph."
            )
        if not graph:
            result.tasks.extend(rebuilds)
            continue

        restore = "reset" if table.auto_stats is None else table.auto_stats
        top = table_work(table_id) + 1
        off_at = len(result.tasks)
        result.tasks.append(_stats_task(table, ACTION_STATS_OFF, restore, top))
        rebuild_at = []
        for task in rebuilds:
            task.spec["stats_graph"] = True
            rebuild_at.append(len(result.tasks))
            result.tasks.append(task)
        restore_at = len(result.tasks)
        result.tasks.append(_stats_task(table, ACTION_STATS_RESTORE, restore, top))
        for i in rebuild_at:
            result.edges.append((i, off_at))
            result.edges.append((restore_at, i))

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


def _flags(spec: Mapping[str, Any]) -> list[str]:
    index = spec.get("index")
    flags = []
    if index:
        if index["hinted_by_app"]:
            flags.append("hinted")
        if index["unique"]:
            flags.append("unique")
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
    if not spec["has_stats"]:
        flags.append("no statistics")
    return flags


def render_plan(plan: Plan) -> str:
    """The dry-run plan an operator approves: every task in order, with its size class,
    work, flags and estimated time."""
    tables = {t.spec["table_id"] for t in plan.tasks}
    total_work = sum(t.spec["sizing"]["work_bytes"] for t in plan.tasks)
    total_seconds = sum(t.spec["sizing"]["est_seconds"] for t in plan.tasks)
    lines = [
        f"Index rebuild plan for {plan.database}: {len(plan.tasks)} tasks on "
        f"{len(tables)} tables, {human_bytes(total_work)} of work, "
        f"about {_duration(total_seconds)} if run one at a time.",
        "",
    ]
    order = ordered(plan)
    width = len(str(len(order)))
    for n, i in enumerate(order, start=1):
        task = plan.tasks[i]
        spec = task.spec
        sizing = spec["sizing"]
        if spec["action"] == ACTION_REBUILD:
            detail = f"{human_bytes(sizing['work_bytes'])}  ~{_duration(sizing['est_seconds'])}"
            flags = _flags(spec)
            if flags:
                detail += "  [" + ", ".join(flags) + "]"
        elif spec["action"] == ACTION_STATS_OFF:
            detail = "table setting, ~1s"
        else:
            form = "RESET" if spec["restore"] == "reset" else f"= {spec['restore']}"
            detail = f"{AUTO_STATS_OPTION} {form}, ~1s"
        lines.append(f"{n:>{width}}. {task.size_class:<6}  {task.name}  {detail}")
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
