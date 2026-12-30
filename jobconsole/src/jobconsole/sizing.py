"""Size classes and the sizing block.

Every processor sizes its own tasks and writes a common `sizing` block into the task's
impact JSON. The controller reads only that block, never the workload-specific fields,
so a new processor needs no controller change.

For an index rebuild, the work is the bytes scanned (the table) plus the bytes written
(the new index). Classes use decimal units, as the spec's thresholds do. The estimated
time divides the work by a per-class rate, which starts from a default and then follows
a simple moving average of the tasks of that class that finished.
"""

from __future__ import annotations

import math
from collections import deque
from collections.abc import Mapping
from dataclasses import dataclass
from typing import Any

from jobconsole.model import SIZE_CLASSES, check_size_class

MB = 1_000_000
GB = 1_000_000_000

# Starting rates in bytes per second, before any task of the class has finished. They
# are placeholders, not measurements: the spec's example (12.4 GB in about 160 s) works
# out near 75 MB/s, and the first finished tasks of each class replace them.
DEFAULT_BYTES_PER_SECOND: dict[str, float] = dict.fromkeys(SIZE_CLASSES, 75.0 * MB)
DEFAULT_RATE_WINDOW = 5


@dataclass(frozen=True)
class SizeThresholds:
    """small: under small_below; medium: under medium_below; large: up to and
    including large_up_to; huge: above it. Tunable per run."""

    small_below: int = 100 * MB
    medium_below: int = 1 * GB
    large_up_to: int = 25 * GB

    def __post_init__(self) -> None:
        if not 0 < self.small_below < self.medium_below <= self.large_up_to:
            raise ValueError(
                "size thresholds must increase: "
                f"{self.small_below} < {self.medium_below} <= {self.large_up_to}"
            )


def size_class(work_bytes: int, thresholds: SizeThresholds | None = None) -> str:
    t = thresholds or SizeThresholds()
    if work_bytes < 0:
        raise ValueError(f"work bytes cannot be negative: {work_bytes}")
    if work_bytes < t.small_below:
        return "small"
    if work_bytes < t.medium_below:
        return "medium"
    if work_bytes <= t.large_up_to:
        return "large"
    return "huge"


_UNITS = ("B", "kB", "MB", "GB", "TB", "PB")


def _unit_for(n: int) -> int:
    exponent = 0
    while n >= 1000 ** (exponent + 1) and exponent < len(_UNITS) - 1:
        exponent += 1
    return exponent


def human_bytes(n: int, exponent: int | None = None) -> str:
    """Decimal units, one decimal place above bytes: 11500000000 -> '11.5 GB'."""
    e = _unit_for(n) if exponent is None else exponent
    if e == 0:
        return f"{n} B"
    return f"{n / 1000**e:.1f} {_UNITS[e]}"


class RateTable:
    """Bytes per second per size class: the mean of the last `window` finished tasks
    of that class, or the default until one has finished."""

    def __init__(
        self,
        defaults: Mapping[str, float] | None = None,
        window: int = DEFAULT_RATE_WINDOW,
    ) -> None:
        self.defaults = dict(DEFAULT_BYTES_PER_SECOND if defaults is None else defaults)
        for cls in SIZE_CLASSES:
            if self.defaults.get(cls, 0) <= 0:
                raise ValueError(f"default rate for {cls!r} must be positive")
        self._observed: dict[str, deque[float]] = {
            cls: deque(maxlen=window) for cls in SIZE_CLASSES
        }

    def observe(self, size_class: str, *, work_bytes: float, seconds: float) -> None:
        """Record a finished task. `seconds` is time spent running, not paused. A task
        with no work or no time says nothing about speed and is ignored."""
        check_size_class(size_class)
        if work_bytes <= 0 or seconds <= 0:
            return
        self._observed[size_class].append(work_bytes / seconds)

    def rate(self, size_class: str) -> float:
        check_size_class(size_class)
        seen = self._observed[size_class]
        return sum(seen) / len(seen) if seen else self.defaults[size_class]


@dataclass(frozen=True)
class Sizing:
    """The common sizing block in a task's impact JSON.

    disk_bytes: extra bytes the task keeps on disk until it finishes, before
        replication (an index rebuild holds the new index beside the old one).
    backfill: the task runs a backfill, which takes a buffer of memory on each node.
    Admission reads both; neither may be left out of a stored block.
    """

    size_class: str
    work_bytes: int
    est_seconds: int
    reason: str
    disk_bytes: int = 0
    backfill: bool = False

    def __post_init__(self) -> None:
        check_size_class(self.size_class)

    def to_json(self) -> dict[str, Any]:
        return {
            "size_class": self.size_class,
            "work_bytes": self.work_bytes,
            "est_seconds": self.est_seconds,
            "reason": self.reason,
            "disk_bytes": self.disk_bytes,
            "backfill": self.backfill,
        }

    @classmethod
    def from_json(cls, data: Mapping[str, Any]) -> Sizing:
        return cls(
            size_class=str(data["size_class"]),
            work_bytes=int(data["work_bytes"]),
            est_seconds=int(data["est_seconds"]),
            reason=str(data["reason"]),
            disk_bytes=int(data["disk_bytes"]),
            backfill=bool(data["backfill"]),
        )

    @classmethod
    def from_spec(cls, spec: Mapping[str, Any]) -> Sizing:
        """Read the sizing block out of a task's impact JSON."""
        return cls.from_json(spec["sizing"])


def estimate_seconds(work_bytes: int, size_class: str, rates: RateTable) -> int:
    return max(1, math.ceil(work_bytes / rates.rate(size_class)))


def size_index_rebuild(
    table_bytes: int,
    index_bytes: int,
    *,
    rates: RateTable | None = None,
    thresholds: SizeThresholds | None = None,
) -> Sizing:
    """Size one index rebuild: scan the table, write the index."""
    if table_bytes < 0 or index_bytes < 0:
        raise ValueError("table and index bytes cannot be negative")
    work = table_bytes + index_bytes
    cls = size_class(work, thresholds)
    unit = _unit_for(max(table_bytes, index_bytes))
    return Sizing(
        size_class=cls,
        work_bytes=work,
        est_seconds=estimate_seconds(work, cls, rates or RateTable()),
        reason=(
            f"scans {human_bytes(table_bytes, unit)} table, "
            f"writes {human_bytes(index_bytes, unit)} index"
        ),
        disk_bytes=index_bytes,
        backfill=True,
    )
