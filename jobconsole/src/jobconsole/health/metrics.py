"""Cluster metrics read over SQL from crdb_internal.kv_node_status and kv_store_status.

Each node refreshes its row about every 10 seconds. A row older than STALE_AFTER_SECONDS,
or the all-zero row a node publishes before its first metrics pass, means that node's
numbers cannot be trusted; a query that fails or times out means no
numbers at all. The health rules treat both as reasons to hold, never as healthy.
"""

from __future__ import annotations

from collections.abc import Iterable, Mapping
from dataclasses import dataclass
from typing import Any, Literal

import psycopg
from psycopg.rows import dict_row

from jobconsole import sql

STALE_AFTER_SECONDS = 30.0

Status = Literal["ok", "stale", "unavailable"]


def _float(value: Any) -> float | None:
    return None if value is None else float(value)


def _ns_to_s(value: Any) -> float | None:
    return None if value is None else float(value) / 1e9


@dataclass(frozen=True)
class NodeSample:
    node_id: int
    updated_epoch: float
    age_seconds: float
    cpu_fraction: float | None
    rss_bytes: float | None
    total_mem_bytes: float | None
    query_count: float | None
    contended_count: float | None
    p99_seconds: float | None
    rtt_seconds: float | None
    live_nodes: float | None
    # The machine's CPU, every process on it counted. Used in place of the node's own
    # when the node reports exactly 0 for itself and the host reports more: CockroachDB
    # on macOS does that (seen on v25.4), and a blind CPU rule would never hold.
    host_cpu_fraction: float | None = None
    cpu_source: Literal["process", "host"] = "process"
    # Charted, never judged: the rules watch P99.
    p50_seconds: float | None = None

    @property
    def not_reporting(self) -> bool:
        """A just-started node publishes its first row with every metric at zero, before
        its first metrics pass. No node has zero total memory, so that is the tell."""
        return not self.total_mem_bytes

    @property
    def memory_fraction(self) -> float | None:
        if self.rss_bytes is None or not self.total_mem_bytes:
            return None
        return self.rss_bytes / self.total_mem_bytes


@dataclass(frozen=True)
class StoreSample:
    node_id: int
    store_id: int
    age_seconds: float
    io_overload: float | None
    l0_sublevels: float | None
    capacity_bytes: float | None
    available_bytes: float | None

    @property
    def free_fraction(self) -> float | None:
        if self.available_bytes is None or not self.capacity_bytes:
            return None
        return self.available_bytes / self.capacity_bytes


def _cpu(
    process: float | None, host: float | None
) -> tuple[float | None, Literal["process", "host"]]:
    if not process and host:
        return host, "host"
    return process, "process"


def parse_node_rows(rows: Iterable[Mapping[str, Any]]) -> list[NodeSample]:
    return [_parse_node_row(r) for r in rows]


def _parse_node_row(r: Mapping[str, Any]) -> NodeSample:
    host = _float(r.get("host_cpu"))
    cpu, source = _cpu(_float(r["cpu"]), host)
    return NodeSample(
        node_id=int(r["node_id"]),
        updated_epoch=float(r["updated_epoch"]),
        age_seconds=float(r["age_seconds"]),
        cpu_fraction=cpu,
        rss_bytes=_float(r["rss"]),
        total_mem_bytes=_float(r["total_mem"]),
        query_count=_float(r["query_count"]),
        contended_count=_float(r["contended_count"]),
        p99_seconds=_ns_to_s(r["p99_ns"]),
        rtt_seconds=_ns_to_s(r["rtt_ns"]),
        live_nodes=_float(r["live_nodes"]),
        host_cpu_fraction=host,
        cpu_source=source,
        p50_seconds=_ns_to_s(r["p50_ns"]),
    )


def parse_store_rows(rows: Iterable[Mapping[str, Any]]) -> list[StoreSample]:
    return [
        StoreSample(
            node_id=int(r["node_id"]),
            store_id=int(r["store_id"]),
            age_seconds=float(r["age_seconds"]),
            io_overload=_float(r["io_overload"]),
            l0_sublevels=_float(r["l0_sublevels"]),
            capacity_bytes=_float(r["capacity"]),
            available_bytes=_float(r["available"]),
        )
        for r in rows
    ]


@dataclass(frozen=True)
class Snapshot:
    status: Status
    nodes: tuple[NodeSample, ...] = ()
    stores: tuple[StoreSample, ...] = ()
    stale_nodes: tuple[int, ...] = ()
    error: str = ""

    @classmethod
    def from_samples(cls, nodes: Iterable[NodeSample], stores: Iterable[StoreSample]) -> Snapshot:
        nodes, stores = tuple(nodes), tuple(stores)
        if not nodes:
            return cls(status="unavailable", error="no node status rows")
        stale = tuple(
            n.node_id for n in nodes if n.age_seconds > STALE_AFTER_SECONDS or n.not_reporting
        )
        return cls(status="stale" if stale else "ok", nodes=nodes, stores=stores, stale_nodes=stale)

    @classmethod
    def unavailable(cls, error: str) -> Snapshot:
        return cls(status="unavailable", error=error)


def read_snapshot(conn: psycopg.Connection, *, timeout_seconds: float) -> Snapshot:
    """Read one snapshot. A failed or timed-out query returns an unavailable snapshot
    instead of raising, so the controller can hold rather than crash."""
    try:
        conn.execute(sql.SQL_SET_STATEMENT_TIMEOUT, (f"{int(timeout_seconds * 1000)}ms",))
        with conn.cursor(row_factory=dict_row) as cur:
            node_rows = cur.execute(sql.SQL_READ_NODE_METRICS).fetchall()
            store_rows = cur.execute(sql.SQL_READ_STORE_METRICS).fetchall()
    except psycopg.Error as e:
        first_line = (str(e).splitlines() or [type(e).__name__])[0]
        return Snapshot.unavailable(f"{type(e).__name__}: {first_line}")
    return Snapshot.from_samples(parse_node_rows(node_rows), parse_store_rows(store_rows))


def node_rates(before: NodeSample, after: NodeSample) -> dict[str, float] | None:
    """Per-second rates between two readings of one node, timed by the node's own
    updated_at. None when the node has not refreshed since, or a counter went
    backwards (the node restarted)."""
    elapsed = after.updated_epoch - before.updated_epoch
    if elapsed <= 0:
        return None
    pairs = {
        "qps": (before.query_count, after.query_count),
        "contended_per_s": (before.contended_count, after.contended_count),
    }
    rates = {}
    for name, (b, a) in pairs.items():
        if a is None or b is None or a < b:
            return None
        rates[name] = (a - b) / elapsed
    return rates


def cluster_rates(before: Snapshot, after: Snapshot) -> dict[str, float]:
    """Sum node rates across nodes that have a rate in both snapshots."""
    earlier = {n.node_id: n for n in before.nodes}
    total = {"qps": 0.0, "contended_per_s": 0.0, "nodes_with_rate": 0}
    for node in after.nodes:
        prev = earlier.get(node.node_id)
        rates = node_rates(prev, node) if prev else None
        if rates is None:
            continue
        total["qps"] += rates["qps"]
        total["contended_per_s"] += rates["contended_per_s"]
        total["nodes_with_rate"] += 1
    return total


def chart_metrics(before: Snapshot | None, after: Snapshot) -> dict[int, dict[str, float]]:
    """What the UI charts for each node in one reading, keyed by node id.

    Only fresh nodes: a stale row repeats old numbers and an unreported one is all
    zeros, and either would draw a reading that never happened. A metric with no
    value is left out rather than written as zero. QPS is the node's rate since
    `before`; a disk metric is the node's worst store (highest I/O overload, least
    free space)."""
    if after.status == "unavailable":
        return {}
    earlier = {n.node_id: n for n in before.nodes} if before else {}
    stale = set(after.stale_nodes)
    out: dict[int, dict[str, float]] = {}
    for node in after.nodes:
        if node.node_id in stale:
            continue
        prev = earlier.get(node.node_id)
        rates = node_rates(prev, node) if prev else None
        stores = [s for s in after.stores if s.node_id == node.node_id]
        io = [s.io_overload for s in stores if s.io_overload is not None]
        free = [f for f in (s.free_fraction for s in stores) if f is not None]
        values = {
            "qps": rates["qps"] if rates else None,
            "p50_seconds": node.p50_seconds,
            "p99_seconds": node.p99_seconds,
            "cpu_fraction": node.cpu_fraction,
            "memory_fraction": node.memory_fraction,
            "io_overload": max(io) if io else None,
            "disk_free_fraction": min(free) if free else None,
        }
        out[node.node_id] = {k: v for k, v in values.items() if v is not None}
    return out
