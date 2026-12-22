"""What every processor provides to the controller.

A planner inspects the target and writes tasks; an executor runs one named step of a
task at a time. The controller re-checks health before every step and is the only
caller of run_step().
"""

from __future__ import annotations

from collections.abc import Mapping
from dataclasses import dataclass
from typing import Any, Protocol


@dataclass(frozen=True)
class StepResult:
    """What one call to run_step() found or did.

    done: the step has happened; the controller may move to the next one. False means
        "not yet" (for example a build still running): call the same step again later.
    job_ids: CockroachDB jobs the step started or is waiting on, for the controller to
        record, show, and pause or resume.
    hold_for_health_window: keep the next step back for one healthy window.
    manual_action: something a person must do by hand; the task can still succeed.
    """

    done: bool
    note: str = ""
    job_ids: tuple[int, ...] = ()
    hold_for_health_window: bool = False
    manual_action: str = ""


class StepError(RuntimeError):
    """The target is not in a state the step can work from. Nothing was changed; a
    person should look before the task is retried."""


class Executor(Protocol):
    kind: str

    def steps(self, spec: Mapping[str, Any]) -> tuple[str, ...]: ...

    def run_step(self, spec: Mapping[str, Any], step: str) -> StepResult: ...

    def running_jobs(self, spec: Mapping[str, Any]) -> tuple[int, ...]: ...

    def restore(self, spec: Mapping[str, Any]) -> list[str]: ...
