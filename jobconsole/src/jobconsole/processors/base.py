"""What every processor provides to the controller.

A planner inspects the target and writes tasks; an executor runs one named step of a
task at a time. The controller re-checks health before every step and is the only
caller of run_step().
"""

from __future__ import annotations

from collections.abc import Mapping, Sequence
from dataclasses import dataclass
from typing import Any, Protocol

# How long a step that asks for a health window waits: this long of continuous green.
# Between two indexes of one table the window is short: the table keeps its lane slot
# through it, so it is what holds the run up, and an index's own load shows within a
# few readings. After a table's last index the window is long: the table has given its
# slot back, so it costs the run almost nothing, and it covers the table's statistics
# refresh, which can change query plans minutes later. The controller's defaults
# (LoopPolicy), and what the plan's ETA counts.
HEALTH_WINDOW_SECONDS = 60.0
FINAL_HEALTH_WINDOW_SECONDS = 300.0


def windows_seconds(count: int, between: float, final: float) -> float:
    """How long a table's health windows last at their shortest: all but the last
    between its indexes, the last after its final index."""
    if count <= 0:
        return 0.0
    return (count - 1) * between + final


@dataclass(frozen=True)
class StepResult:
    """What one call to run_step() found or did.

    done: the step has happened; the controller may move to the next one. False means
        "not yet" (for example a build still running): call the same step again later.
    job_ids: CockroachDB jobs the step started or is waiting on, for the controller to
        record, show, and pause or resume.
    hold_for_health_window: keep the next step back for one healthy window.
    release_slot: the task's heavy work is over; it may give back its lane slot (it
        keeps its resource keys and disk) while it runs its remaining light steps.
    manual_action: something a person must do by hand; the task can still succeed.
    """

    done: bool
    note: str = ""
    job_ids: tuple[int, ...] = ()
    hold_for_health_window: bool = False
    release_slot: bool = False
    manual_action: str = ""


class StepError(RuntimeError):
    """The target is not in a state the step can work from. Nothing was changed; a
    person should look before the task is retried."""


class RestoreIncomplete(RuntimeError):
    """restore() could not put everything back. `left` names what is still changed, in
    the console's own words (never a server message, which can carry a host or user);
    `restored` is what it did put back."""

    def __init__(self, left: Sequence[str], restored: Sequence[str]) -> None:
        self.left = tuple(left)
        self.restored = tuple(restored)
        super().__init__("not restored: " + "; ".join(self.left))


class Executor(Protocol):
    kind: str

    def steps(self, spec: Mapping[str, Any]) -> tuple[str, ...]: ...

    def run_step(self, spec: Mapping[str, Any], step: str) -> StepResult: ...

    def running_jobs(self, spec: Mapping[str, Any]) -> tuple[int, ...]: ...

    def restore(self, spec: Mapping[str, Any]) -> list[str]: ...
