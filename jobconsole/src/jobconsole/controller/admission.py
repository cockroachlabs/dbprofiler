"""Admission: whether one ready task may start now.

A task is admitted only when every check passes, and every check that fails gives its
own one-line reason, so the UI can say exactly what a task waits for:

- Disk: the extra bytes it keeps until it finishes, times the replication factor, plus
  what running tasks will still add, spread evenly over the stores, leave every store
  at or above the free-disk floor. The fullest store decides.
- Memory: on every fresh node, the RSS it reports now plus an estimated amount per
  build that has not shown up in RSS yet (this one, and those admitted moments ago)
  stays under the memory hold line. Measured on v25.4, RSS rose 1.5-4 GB per busy
  node while builds ran, about the same with a 64 MiB or a 512 MiB backfill buffer, so
  the buffer setting is no guide: what nodes report is.
- Blackout: the estimated time, with a margin for the big size classes, ends before the
  next blackout starts, and no blackout is on now.
- Resource: no task the console runs holds one of its resource keys, and no schema
  change the console did not start is running on its table.

The lane slot is the controller's to check (controller.lanes); this module looks only
at the task and the cluster.
"""

from __future__ import annotations

from collections.abc import Iterable, Mapping, Sequence
from dataclasses import dataclass, field
from datetime import UTC, datetime
from typing import Any

from jobconsole.health.metrics import NodeSample, StoreSample
from jobconsole.sizing import Sizing, human_bytes

GiB = 1024 * 1024 * 1024


@dataclass(frozen=True)
class AdmissionPolicy:
    disk_free_floor: float = 0.20
    replication_factor: int = 3
    # The health rules' memory hold line: a new build must not take any node past it.
    memory_hold: float = 0.80
    # What one build is expected to add to a busy node's RSS before RSS shows it.
    backfill_memory_bytes: int = 1 * GiB
    # How much longer than its estimate a build is allowed to run before a blackout,
    # by size class. Big builds' estimates are the least certain, and a big build that
    # overruns into a full backup is paused for the whole backup.
    blackout_margin: Mapping[str, float] = field(
        default_factory=lambda: {"huge": 1.25, "large": 1.25}
    )


@dataclass(frozen=True)
class Blackout:
    """A window in which no work may run: a full backup, business hours. Epoch seconds."""

    start: float
    end: float
    label: str

    def __post_init__(self) -> None:
        if self.end <= self.start:
            raise ValueError(f"blackout {self.label!r} must end after it starts")


@dataclass(frozen=True)
class Load:
    """What the console already has in flight.

    pending_disk_bytes: replicated bytes running tasks will still add.
    ramping_backfills: backfills admitted so recently that RSS may not show them yet.
    held_keys: resource key -> the task of the console that holds it.
    foreign_keys: resource key -> the schema change the console did not start.
    """

    pending_disk_bytes: float = 0.0
    ramping_backfills: int = 0
    held_keys: Mapping[str, str] = field(default_factory=dict)
    foreign_keys: Mapping[str, str] = field(default_factory=dict)


@dataclass(frozen=True)
class Decision:
    admitted: bool
    reasons: tuple[str, ...] = ()


def _pct(fraction: float) -> str:
    return f"{fraction * 100:.0f}%"


def _utc(epoch: float) -> str:
    return datetime.fromtimestamp(epoch, UTC).strftime("%Y-%m-%d %H:%M UTC")


def _disk(sizing: Sizing, stores: Sequence[StoreSample], load: Load, policy: AdmissionPolicy):
    if sizing.disk_bytes <= 0:
        return None
    if not stores:
        return "Disk: no store reported its free space"
    for s in stores:
        if not s.capacity_bytes or s.available_bytes is None:
            return f"Disk: free space unknown on store {s.store_id} (node {s.node_id})"
    extra = load.pending_disk_bytes + sizing.disk_bytes * policy.replication_factor
    per_store = extra / len(stores)
    worst = min(stores, key=lambda s: (s.available_bytes - per_store) / s.capacity_bytes)
    free = (worst.available_bytes - per_store) / worst.capacity_bytes
    if free >= policy.disk_free_floor:
        return None
    return (
        f"Disk: store {worst.store_id} (node {worst.node_id}) would fall to {_pct(free)} free, "
        f"under the {_pct(policy.disk_free_floor)} floor "
        f"(adds {human_bytes(int(per_store))} per store)"
    )


def _memory(
    sizing: Sizing,
    nodes: Sequence[NodeSample],
    stale_nodes: Iterable[int],
    load: Load,
    policy: AdmissionPolicy,
) -> str | None:
    if not sizing.backfill:
        return None
    stale = set(stale_nodes)
    fresh = [n for n in nodes if n.node_id not in stale]
    if not any(n.total_mem_bytes for n in fresh):
        return "Memory: no node has reported its memory yet"
    builds = load.ramping_backfills + 1
    extra = builds * policy.backfill_memory_bytes
    worst: tuple[float, NodeSample] | None = None
    for n in fresh:
        if n.rss_bytes is None or not n.total_mem_bytes:
            return f"Memory: node {n.node_id} did not report its memory"
        projected = (n.rss_bytes + extra) / n.total_mem_bytes
        if worst is None or projected > worst[0]:
            worst = (projected, n)
    assert worst is not None  # noqa: S101 - fresh has a node with memory
    projected, n = worst
    if projected <= policy.memory_hold:
        return None
    used = human_bytes(int(n.rss_bytes or 0))
    total = human_bytes(int(n.total_mem_bytes or 0))
    each = human_bytes(policy.backfill_memory_bytes)
    plural = "s" if builds != 1 else ""
    return (
        f"Memory: node {n.node_id} would reach {_pct(projected)} "
        f"({used} used + {builds} build{plural} x {each} of {total}), "
        f"over the {_pct(policy.memory_hold)} hold line"
    )


def _blackout(
    sizing: Sizing, now: float, blackouts: Iterable[Blackout], policy: AdmissionPolicy
) -> str | None:
    margin = policy.blackout_margin.get(sizing.size_class, 1.0)
    needed = sizing.est_seconds * margin
    ends = now + needed
    upcoming = sorted((b for b in blackouts if b.end > now), key=lambda b: b.start)
    for b in upcoming:
        if b.start <= now:
            return f"Blackout: {b.label} until {_utc(b.end)}"
        if ends > b.start:
            est = f"estimated {sizing.est_seconds / 60:.0f} min"
            if margin != 1.0:
                est += f" ({needed / 60:.0f} min with margin)"
            return f"Blackout: {est} would run into {b.label} at {_utc(b.start)}"
        break
    return None


def _resources(keys: Iterable[str], load: Load) -> list[str]:
    found = []
    for key in keys:
        if key in load.held_keys:
            found.append(f"Resource: {key} is held by {load.held_keys[key]}")
        elif key in load.foreign_keys:
            found.append(
                f"Resource: {key} is locked by a schema change the console did not start "
                f"({load.foreign_keys[key]})"
            )
    return found


def check(
    sizing: Sizing,
    resource_keys: Iterable[str],
    *,
    now: float,
    stores: Sequence[StoreSample],
    nodes: Sequence[NodeSample] = (),
    stale_nodes: Iterable[int] = (),
    load: Load,
    policy: AdmissionPolicy,
    blackouts: Iterable[Blackout] = (),
) -> Decision:
    reasons = [
        r
        for r in (
            _disk(sizing, stores, load, policy),
            _memory(sizing, nodes, stale_nodes, load, policy),
            _blackout(sizing, now, blackouts, policy),
        )
        if r is not None
    ]
    reasons += _resources(resource_keys, load)
    return Decision(admitted=not reasons, reasons=tuple(reasons))


def foreign_locks(
    schema_change_rows: Iterable[Sequence[Any]], *, own_keys: Iterable[str]
) -> dict[str, str]:
    """Tables with a schema change in flight that the console did not start, as
    resource key -> description. Rows are (table_id, table name, type, target name,
    state) from crdb_internal.schema_changes. A table that a running or paused task of
    the console holds is skipped: the change on it is the console's own build."""
    own = set(own_keys)
    found: dict[str, list[str]] = {}
    for table_id, table, kind, target, state in schema_change_rows:
        key = f"table:{int(table_id)}"
        if key in own:
            continue
        parts = found.setdefault(key, [])
        # A build's temporary index carries a placeholder name; the build itself is
        # listed beside it under its real name.
        if not str(target or "").startswith("crdb_internal_index_"):
            parts.append(f"{str(kind).lower()} {target} on {table}, {str(state).lower()}")
    return {key: "; ".join(parts) or "schema change in flight" for key, parts in found.items()}
