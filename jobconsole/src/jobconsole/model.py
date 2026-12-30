"""The task model: what a run, a task and an edge are, with the rules that need no
database."""

from __future__ import annotations

from collections.abc import Iterable, Sequence
from dataclasses import dataclass, field
from datetime import datetime
from typing import Any
from uuid import UUID

SIZE_CLASSES = ("small", "medium", "large", "huge")

TASK_STATES = (
    "pending",
    "ready",
    "running",
    "paused",
    "succeeded",
    "failed",
    "skipped",
    "cancelled",
)
# What an operator or the controller may ask a task to become. The task's real state
# follows when the controller next acts on it.
DESIRED_STATES = ("running", "paused", "cancelled")
# States a task never leaves.
FINISHED_STATES = ("succeeded", "failed", "skipped", "cancelled")

# A run is planned until its dry-run plan is approved, then running until it finishes,
# is cancelled, or is stopped by the health rules (a stopped run waits for a person).
RUN_STATES = ("planned", "running", "stopped", "cancelled", "finished")
# What an operator may ask a run to become. "held" admits nothing new and lets running
# work continue; "paused" pauses running work too.
RUN_DESIRED_STATES = ("running", "held", "paused", "cancelled")

# A task in one of these states holds its resource keys: no other task sharing a key
# may start. A paused index build still has its schema change in flight.
HOLDING_STATES = ("running", "paused")


def check_size_class(size_class: str) -> None:
    if size_class not in SIZE_CLASSES:
        raise ValueError(f"unknown size class {size_class!r}; expected one of {SIZE_CLASSES}")


def check_task_state(state: str) -> None:
    if state not in TASK_STATES:
        raise ValueError(f"unknown task state {state!r}; expected one of {TASK_STATES}")


def check_run_state(state: str) -> None:
    if state not in RUN_STATES:
        raise ValueError(f"unknown run state {state!r}; expected one of {RUN_STATES}")


def check_run_desired_state(state: str) -> None:
    if state not in RUN_DESIRED_STATES:
        raise ValueError(
            f"unknown run desired state {state!r}; expected one of {RUN_DESIRED_STATES}"
        )


def check_desired_state(state: str) -> None:
    if state not in DESIRED_STATES:
        raise ValueError(f"unknown desired state {state!r}; expected one of {DESIRED_STATES}")


@dataclass(frozen=True)
class NewTask:
    """A task a planner proposes, before it has an ID."""

    kind: str
    name: str
    size_class: str
    resource_keys: Sequence[str] = ()
    spec: dict[str, Any] = field(default_factory=dict)
    priority: int = 0

    def __post_init__(self) -> None:
        check_size_class(self.size_class)
        object.__setattr__(self, "resource_keys", tuple(self.resource_keys))


@dataclass(frozen=True)
class Task:
    id: UUID
    run_id: UUID
    kind: str
    name: str
    size_class: str
    resource_keys: tuple[str, ...]
    spec: dict[str, Any]
    priority: int
    state: str
    desired_state: str | None
    current_step: str | None
    attempts: int
    crdb_job_ids: tuple[int, ...] = ()
    started_at: datetime | None = None
    finished_at: datetime | None = None


@dataclass(frozen=True)
class Cluster:
    """A registered cluster. conn_secret_ref names where its connection string is kept;
    the string itself is never stored."""

    id: UUID
    name: str
    conn_secret_ref: str
    profile: dict[str, Any]
    health_level: str | None


@dataclass(frozen=True)
class RunInfo:
    id: UUID
    cluster_id: UUID
    name: str
    kind: str
    policy: dict[str, Any]
    state: str
    desired_state: str | None
    created_at: datetime


@dataclass(frozen=True)
class Gate:
    """A checkpoint between phases. Tasks behind a closed gate are not ready. A manual
    gate is opened by an operator; an automatic one will open when its rule passes."""

    id: UUID
    run_id: UUID
    name: str
    kind: str
    rule: str | None
    state: str
    opened_by: str | None
    opened_at: datetime | None


@dataclass(frozen=True)
class HealthSample:
    cluster_id: UUID
    ts: datetime
    node_id: int
    metrics: dict[str, Any]
    level: str


@dataclass(frozen=True)
class AuditEntry:
    ts: datetime
    actor: str
    action: str
    target: str
    detail: dict[str, Any]


@dataclass(frozen=True)
class Event:
    run_id: UUID
    task_id: UUID | None
    ts: datetime
    actor: str
    kind: str
    detail: dict[str, Any]


def find_cycle(edges: Iterable[tuple[Any, Any]]) -> list[Any] | None:
    """Return one cycle as a list of nodes (first node repeated at the end), or None.

    Edges are (task, depends_on) pairs. A dependency graph must be acyclic: a cycle
    would leave every task on it waiting forever.
    """
    graph: dict[Any, list[Any]] = {}
    for task, depends_on in edges:
        graph.setdefault(task, []).append(depends_on)
        graph.setdefault(depends_on, [])

    white, grey, black = 0, 1, 2
    colour = dict.fromkeys(graph, white)
    for start in graph:
        if colour[start] != white:
            continue
        path = [start]
        stack = [iter(graph[start])]
        colour[start] = grey
        while stack:
            nxt = next(stack[-1], None)
            if nxt is None:
                colour[path.pop()] = black
                stack.pop()
            elif colour[nxt] == grey:
                return path[path.index(nxt) :] + [nxt]
            elif colour[nxt] == white:
                colour[nxt] = grey
                path.append(nxt)
                stack.append(iter(graph[nxt]))
    return None
