"""Admission: whether one ready task may start now.

A task is admitted only when every check passes, and every check that fails gives its
own one-line reason, so the UI can say exactly what a task waits for:

- Disk: the extra bytes it keeps until it finishes, times the replication factor, plus
  what running tasks will still add, spread evenly over the stores, leave every store
  at or above the free-disk floor. The fullest store decides.
- Memory: running backfills, this one included, times the backfill buffer
  (schemachanger.backfiller.max_buffer_size, read at preflight) stay under a share of
  the smallest node's memory.
- Blackout: the estimated time ends before the next blackout starts, and no blackout
  is on now.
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

from jobconsole.health.metrics import StoreSample
from jobconsole.sizing import Sizing, human_bytes

MiB = 1024 * 1024
DEFAULT_BACKFILL_BUFFER_BYTES = 512 * MiB  # v25.4 default of the backfiller buffer setting


@dataclass(frozen=True)
class AdmissionPolicy:
    disk_free_floor: float = 0.20
    replication_factor: int = 3
    # The smallest node's memory, from preflight. None until preflight has run.
    node_memory_bytes: float | None = None
    backfill_buffer_bytes: int = DEFAULT_BACKFILL_BUFFER_BYTES
    memory_share: float = 0.25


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
    running_backfills: running tasks whose sizing says they run a backfill.
    held_keys: resource key -> the task of the console that holds it.
    foreign_keys: resource key -> the schema change the console did not start.
    """

    pending_disk_bytes: float = 0.0
    running_backfills: int = 0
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


def _memory(sizing: Sizing, load: Load, policy: AdmissionPolicy) -> str | None:
    if not sizing.backfill:
        return None
    if not policy.node_memory_bytes:
        return "Memory: node memory unknown; preflight has not recorded it"
    backfills = load.running_backfills + 1
    used = backfills * policy.backfill_buffer_bytes
    allowed = policy.node_memory_bytes * policy.memory_share
    if used <= allowed:
        return None
    return (
        f"Memory: {backfills} backfills x {human_bytes(policy.backfill_buffer_bytes)} buffer = "
        f"{human_bytes(used)} over {_pct(policy.memory_share)} of "
        f"{human_bytes(int(policy.node_memory_bytes))} node memory "
        f"({human_bytes(int(allowed))})"
    )


def _blackout(sizing: Sizing, now: float, blackouts: Iterable[Blackout]) -> str | None:
    ends = now + sizing.est_seconds
    upcoming = sorted((b for b in blackouts if b.end > now), key=lambda b: b.start)
    for b in upcoming:
        if b.start <= now:
            return f"Blackout: {b.label} until {_utc(b.end)}"
        if ends > b.start:
            return (
                f"Blackout: estimated {sizing.est_seconds / 60:.0f} min would run into "
                f"{b.label} at {_utc(b.start)}"
            )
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
    load: Load,
    policy: AdmissionPolicy,
    blackouts: Iterable[Blackout] = (),
) -> Decision:
    reasons = [
        r
        for r in (
            _disk(sizing, stores, load, policy),
            _memory(sizing, load, policy),
            _blackout(sizing, now, blackouts),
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
