"""Swim lanes: one per size class, each with a cap and a current concurrency.

Lanes start at half their cap (rounded up, so a lane with a cap of one can run). After
ten minutes at green, one slot goes to the lane with the most queued work, and the
clock starts again; any reading that is not green restarts it too. On a pause every
lane is halved (rounded down, so the heavy lanes can empty) and the running tasks that
no longer fit are paused, huge first, then large. Medium and small tasks are never
paused by shedding: they finish, and the halved lane simply admits nothing new until
the count is back under it.
"""

from __future__ import annotations

import math
from collections.abc import Mapping, Sequence
from typing import TypeVar

from jobconsole.model import SIZE_CLASSES, check_size_class

T = TypeVar("T")

DEFAULT_CAPS: dict[str, int] = {"huge": 1, "large": 2, "medium": 4, "small": 8}
# Heaviest first: the order lanes are shed in, and the tie-break when growing.
LANE_ORDER = ("huge", "large", "medium", "small")
# Lanes whose running tasks are paused when a halved lane no longer fits them.
SHED_BY_PAUSING = ("huge", "large")
GROW_AFTER_SECONDS = 600.0


class Lanes:
    def __init__(
        self,
        caps: Mapping[str, int] | None = None,
        *,
        grow_after_seconds: float = GROW_AFTER_SECONDS,
    ) -> None:
        caps = dict(DEFAULT_CAPS if caps is None else caps)
        if set(caps) != set(SIZE_CLASSES):
            raise ValueError(f"lane caps must name exactly {SIZE_CLASSES}, got {sorted(caps)}")
        for cls, cap in caps.items():
            if cap < 0:
                raise ValueError(f"lane cap for {cls} cannot be negative: {cap}")
        self.caps = caps
        self.current = {cls: math.ceil(cap / 2) for cls, cap in caps.items()}
        self.grow_after_seconds = grow_after_seconds
        self._green_since: float | None = None

    def free_slots(self, size_class: str, *, running: int) -> int:
        return max(0, self.current[size_class] - running)

    def observe(self, now: float, level: str, queued: Mapping[str, float]) -> str | None:
        """Call once per tick with the health level and the queued work per lane (any
        positive measure; the controller passes estimated seconds). Returns the lane
        that gained a slot, if one did."""
        if level != "green":
            self._green_since = None
            return None
        if self._green_since is None:
            self._green_since = now
            return None
        if now - self._green_since < self.grow_after_seconds:
            return None
        candidates = [
            cls
            for cls in LANE_ORDER
            if queued.get(cls, 0) > 0 and self.current[cls] < self.caps[cls]
        ]
        if not candidates:
            return None
        pick = max(candidates, key=lambda cls: queued[cls])  # first (heaviest) on a tie
        self.current[pick] += 1
        self._green_since = now
        return pick

    def halve(self) -> None:
        for cls in self.current:
            self.current[cls] //= 2
        self._green_since = None

    def to_pause(self, running: Mapping[str, Sequence[T]]) -> list[T]:
        """Running tasks that no longer fit their lane and must be paused, in pause
        order. Each lane's list is in start order; the last started are paused first."""
        found: list[T] = []
        for cls in SHED_BY_PAUSING:
            tasks = list(running.get(cls, ()))
            excess = len(tasks) - self.current[cls]
            if excess > 0:
                found.extend(reversed(tasks[-excess:]))
        return found

    def make_room(self, size_class: str, running: int) -> None:
        """Raise a lane so `running` tasks fit, never past its cap: used when tasks a
        pause stopped are resumed."""
        self.current[size_class] = min(
            self.caps[size_class], max(self.current[size_class], running)
        )

    def set_cap(self, size_class: str, cap: int) -> None:
        check_size_class(size_class)
        if cap < 0:
            raise ValueError(f"lane cap for {size_class} cannot be negative: {cap}")
        self.caps[size_class] = cap
        self.current[size_class] = min(self.current[size_class], cap)
