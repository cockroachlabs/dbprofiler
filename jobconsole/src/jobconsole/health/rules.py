"""Health rules: turn a metrics snapshot into a level and a one-line reason.

Levels, from best to worst:

- green: admit new work and let lanes grow.
- hold: start nothing new; running work continues.
- pause: pause running work, heaviest first.
- stop: a node is down or a disk is under its floor. Pause everything and wait.

The thresholds are the table in the design spec. Some rows compare against a baseline
taken from the first quiet window: no console work, outside any blackout, and nothing
over an absolute limit. Until that baseline exists the level is at least hold.

assess() judges one reading with no memory. HealthRules adds the two rules that need
memory: a pause takes two distinct bad readings in a row, and the baseline is learned
from quiet readings before the run starts. Missing information (a stale row, a metrics
query that failed, a metric a node did not report) gives hold, never green.

The re-check, resume and stop sequence after a pause belongs to the controller.
"""

from __future__ import annotations

import math
import statistics
from collections.abc import Mapping
from dataclasses import dataclass, replace
from typing import Any, Literal

from jobconsole.health.metrics import STALE_AFTER_SECONDS, NodeSample, Snapshot

Level = Literal["green", "hold", "pause", "stop"]
LEVELS: tuple[Level, ...] = ("green", "hold", "pause", "stop")


def _rank(level: Level) -> int:
    return LEVELS.index(level)


@dataclass(frozen=True)
class Thresholds:
    """Per-run thresholds. Defaults are the design spec's table."""

    cpu_hold: float = 0.80
    cpu_pause: float = 0.90
    memory_hold: float = 0.80
    memory_pause: float = 0.90
    # Disk I/O: admission.io.overload, admission control's own L0 score. It is the
    # larger of L0 files / admission.l0_file_count_overload_threshold and L0 sublevels /
    # admission.l0_sub_level_count_overload_threshold (4000 and 20 in v25.4), with the
    # sublevel count bounded by L0 size, and 1.0 is where it starts throttling writes.
    # Raw L0 counts are shown for context but not judged: the score already weighs them.
    io_hold: float = 0.5
    io_pause: float = 1.0
    # Throughput: pause when the query rate falls under this share of baseline while
    # P99 is over its hold limit.
    throughput_pause_share: float = 0.70
    contention_hold_factor: float = 2.0
    contention_pause_factor: float = 3.0
    contention_pause_share: float = 0.05
    # A contention rate under this is noise, whatever the baseline: from a baseline of
    # zero, one contended transaction would otherwise be "infinitely" over it.
    contention_min_per_s: float = 1.0
    p99_limit_seconds: float | None = None
    p99_limit_factor: float = 1.5
    p99_limit_margin_seconds: float = 0.020
    p99_hold_share: float = 0.80
    disk_free_floor: float = 0.20
    # Nodes the cluster should have, from preflight. None: trust what nodes report.
    expected_nodes: int | None = None
    baseline_window_seconds: float = 600.0


# What an operator may change while a run goes on, and the range each must stay in: a
# typo cannot turn a guard off. Every other threshold is fixed for the run.
TUNABLE: dict[str, tuple[float, float]] = {
    "p99_limit_seconds": (0.005, 0.500),
    "cpu_hold": (0.50, 0.95),
    "cpu_pause": (0.60, 0.98),
    "memory_hold": (0.50, 0.90),
    "memory_pause": (0.60, 0.95),
    "io_hold": (0.10, 1.00),
    "io_pause": (0.20, 2.00),
}


def with_overrides(base: Thresholds, overrides: Mapping[str, Any]) -> Thresholds:
    """base with an operator's overrides. Raises ValueError naming the first one refused:
    one that cannot be changed, is not a number, is out of range, or puts a hold line at
    or over its pause line."""
    changes: dict[str, float] = {}
    for key, value in overrides.items():
        if key not in TUNABLE:
            raise ValueError(f"{key} cannot be changed; these can: {', '.join(TUNABLE)}")
        if isinstance(value, bool) or not isinstance(value, int | float):
            raise ValueError(f"{key} must be a number")
        low, high = TUNABLE[key]
        if not low <= value <= high:
            raise ValueError(f"{key} must be between {low:g} and {high:g}")
        changes[key] = float(value)
    t = replace(base, **changes)
    for metric in ("cpu", "memory", "io"):
        if getattr(t, f"{metric}_hold") >= getattr(t, f"{metric}_pause"):
            raise ValueError(f"{metric}_hold must be under {metric}_pause")
    return t


@dataclass(frozen=True)
class Baseline:
    """Normal behaviour: worst-node P99 and cluster-wide rates."""

    p99_seconds: float
    qps: float
    contended_per_s: float

    def p99_limit(self, policy: Thresholds) -> float:
        if policy.p99_limit_seconds is not None:
            return policy.p99_limit_seconds
        return max(
            self.p99_seconds * policy.p99_limit_factor,
            self.p99_seconds + policy.p99_limit_margin_seconds,
        )


@dataclass(frozen=True)
class Finding:
    level: Level
    metric: str
    reason: str


@dataclass(frozen=True)
class Verdict:
    level: Level
    reason: str
    findings: tuple[Finding, ...] = ()


def _pct(fraction: float) -> str:
    return f"{fraction * 100:.0f}%"


def _ms(seconds: float) -> str:
    return f"{seconds * 1000:.0f} ms"


def _error_kind(error: str) -> str:
    """The exception class name from a snapshot error, and nothing the server wrote:
    server text can carry a host, a user or worse."""
    head = error.split(":", 1)[0].strip()
    return head if head.isidentifier() else "error"


def _over(value: float, hold: float, pause: float) -> Level:
    if value > pause:
        return "pause"
    if value > hold:
        return "hold"
    return "green"


def _fresh_nodes(snap: Snapshot) -> list[NodeSample]:
    """Nodes whose numbers can be judged: the snapshot decides which are stale or not
    reporting yet, and those are never judged on what they show."""
    return [n for n in snap.nodes if n.node_id not in snap.stale_nodes]


def _absolute_findings(snap: Snapshot, policy: Thresholds) -> list[Finding]:
    """Findings that need no baseline: liveness, disk floor, staleness, CPU, memory,
    disk I/O and missing metrics."""
    found: list[Finding] = []
    if snap.status == "unavailable":
        found.append(Finding("hold", "metrics", f"Metrics unavailable ({_error_kind(snap.error)})"))
        return found

    fresh = _fresh_nodes(snap)
    for n in snap.nodes:
        if n.node_id not in snap.stale_nodes:
            continue
        if n.age_seconds > STALE_AFTER_SECONDS:
            text = f"Metrics stale: node {n.node_id} last refreshed {n.age_seconds:.0f} s ago"
        else:
            text = f"Metrics not reporting yet: node {n.node_id} has no first metrics pass"
        found.append(Finding("hold", "metrics", text))

    reported_live = [int(n.live_nodes) for n in fresh if n.live_nodes is not None]
    expected = policy.expected_nodes
    if expected is None:
        expected = max([len(snap.nodes), *reported_live])
    live = min([len(snap.nodes), *reported_live])
    if live < expected:
        found.append(Finding("stop", "live_nodes", f"Live nodes {live} of {expected} expected"))

    for s in snap.stores:
        where = f"store {s.store_id} (node {s.node_id})"
        if s.age_seconds > STALE_AFTER_SECONDS:
            found.append(
                Finding(
                    "hold",
                    "metrics",
                    f"Metrics stale: {where} last refreshed {s.age_seconds:.0f} s ago",
                )
            )
            continue
        free = s.free_fraction
        if free is None:
            found.append(Finding("hold", "disk", f"Free disk unknown on {where}"))
        elif free < policy.disk_free_floor:
            found.append(
                Finding(
                    "stop",
                    "disk",
                    f"Free disk {_pct(free)} on {where} under the "
                    f"{_pct(policy.disk_free_floor)} floor",
                )
            )
        if s.io_overload is None:
            found.append(Finding("hold", "io", f"I/O overload unknown on {where}"))
        else:
            score = s.io_overload
            source = f" (L0 {s.l0_sublevels:.0f} sublevels)" if s.l0_sublevels is not None else ""
            if score >= policy.io_pause:
                found.append(
                    Finding(
                        "pause",
                        "io",
                        f"I/O overload {score:.2f} on {where}{source} at or over "
                        f"the pause limit of {policy.io_pause:.2f}",
                    )
                )
            elif score > policy.io_hold:
                found.append(
                    Finding(
                        "hold",
                        "io",
                        f"I/O overload {score:.2f} on {where}{source} over the "
                        f"{policy.io_hold:.2f} hold limit",
                    )
                )

    for n in fresh:
        node = f"node {n.node_id}"
        for metric, label, value, hold, pause in (
            (
                "cpu",
                "Host CPU" if n.cpu_source == "host" else "CPU",
                n.cpu_fraction,
                policy.cpu_hold,
                policy.cpu_pause,
            ),
            ("memory", "Memory", n.memory_fraction, policy.memory_hold, policy.memory_pause),
        ):
            if value is None:
                found.append(Finding("hold", metric, f"{label} unknown on {node}"))
                continue
            level = _over(value, hold, pause)
            if level != "green":
                limit = pause if level == "pause" else hold
                found.append(
                    Finding(
                        level,
                        metric,
                        f"{label} {_pct(value)} on {node} over the {_pct(limit)} {level} limit",
                    )
                )
        if n.p99_seconds is None:
            found.append(Finding("hold", "p99", f"P99 unknown on {node}"))
    return found


def _baseline_wait(policy: Thresholds, seconds_left: float | None) -> str:
    """What the run is waiting for before it has a baseline, as the operator reads it."""
    minutes = policy.baseline_window_seconds / 60
    text = f"Collecting {minutes:g} minutes of metrics for a baseline"
    if seconds_left is None:
        return text
    if math.isinf(seconds_left):
        return f"{text} (waiting for normal load)"
    return f"{text} (about {max(1, math.ceil(seconds_left / 60))} min left)"


def _baseline_findings(
    snap: Snapshot,
    rates: Mapping[str, float],
    baseline: Baseline | None,
    policy: Thresholds,
    baseline_seconds_left: float | None = None,
) -> list[Finding]:
    """Findings that compare against the baseline or the P99 limit."""
    if snap.status == "unavailable":
        return []
    found: list[Finding] = []
    if baseline is None:
        found.append(Finding("hold", "baseline", _baseline_wait(policy, baseline_seconds_left)))
        if policy.p99_limit_seconds is None:
            return found

    fresh = _fresh_nodes(snap)
    limit = baseline.p99_limit(policy) if baseline is not None else policy.p99_limit_seconds
    assert limit is not None  # noqa: S101 - set above when there is no baseline
    p99_hold = limit * policy.p99_hold_share
    p99_elevated = False
    for n in fresh:
        if n.p99_seconds is None:
            continue
        if n.p99_seconds > limit:
            p99_elevated = True
            found.append(
                Finding(
                    "pause",
                    "p99",
                    f"P99 {_ms(n.p99_seconds)} on node {n.node_id} over the {_ms(limit)} limit",
                )
            )
        elif n.p99_seconds > p99_hold:
            p99_elevated = True
            found.append(
                Finding(
                    "hold",
                    "p99",
                    f"P99 {_ms(n.p99_seconds)} on node {n.node_id} over the {_ms(p99_hold)} "
                    f"hold limit ({_pct(policy.p99_hold_share)} of {_ms(limit)})",
                )
            )

    # Rates are judged only when every fresh node contributed one: a sum over some of
    # the nodes would look like a drop in throughput.
    with_rate = int(rates.get("nodes_with_rate", 0))
    if baseline is None or with_rate == 0 or with_rate < len(fresh):
        return found
    qps = float(rates["qps"])
    contended = float(rates["contended_per_s"])

    floor = baseline.qps * policy.throughput_pause_share
    if p99_elevated and qps < floor:
        found.append(
            Finding(
                "pause",
                "throughput",
                f"Throughput {qps:.0f} qps under {floor:.0f} qps "
                f"({_pct(policy.throughput_pause_share)} of baseline) while P99 is elevated",
            )
        )

    hold_at = baseline.contended_per_s * policy.contention_hold_factor
    pause_at = baseline.contended_per_s * policy.contention_pause_factor
    share = contended / qps if qps > 0 else 1.0
    if contended >= policy.contention_min_per_s:
        if contended > pause_at and share > policy.contention_pause_share:
            found.append(
                Finding(
                    "pause",
                    "contention",
                    f"Contention {contended:.1f}/s over {pause_at:.1f}/s "
                    f"({policy.contention_pause_factor:g}x baseline) and {share * 100:.1f}% of "
                    f"queries over {_pct(policy.contention_pause_share)}",
                )
            )
        elif contended > hold_at:
            found.append(
                Finding(
                    "hold",
                    "contention",
                    f"Contention {contended:.1f}/s over {hold_at:.1f}/s "
                    f"({policy.contention_hold_factor:g}x baseline)",
                )
            )
    return found


def _verdict(findings: list[Finding]) -> Verdict:
    if not findings:
        return Verdict("green", "Healthy")
    ordered = tuple(sorted(findings, key=lambda f: -_rank(f.level)))
    worst = ordered[0]
    reason = worst.reason
    if len(ordered) > 1:
        reason += f" (+{len(ordered) - 1} more)"
    return Verdict(worst.level, reason, ordered)


def assess(
    snap: Snapshot,
    rates: Mapping[str, float],
    baseline: Baseline | None,
    policy: Thresholds,
    *,
    baseline_seconds_left: float | None = None,
) -> Verdict:
    """Judge one reading. A pause here is a pause-level reading; HealthRules decides
    whether it is the second in a row. baseline_seconds_left, while there is no
    baseline, is how long the quiet window still needs."""
    return _verdict(
        _absolute_findings(snap, policy)
        + _baseline_findings(snap, rates, baseline, policy, baseline_seconds_left)
    )


def _complete_rates(snap: Snapshot, rates: Mapping[str, float]) -> bool:
    with_rate = int(rates.get("nodes_with_rate", 0))
    return with_rate > 0 and with_rate == len(snap.nodes)


class BaselineWindow:
    """Learns the baseline from the first window of consecutive quiet readings.

    A reading is quiet when the snapshot is fresh and complete, every node has a rate,
    the console runs nothing, no blackout is on, and no absolute limit is crossed. Any
    other reading restarts the window. The first baseline found is kept.
    """

    def __init__(self, policy: Thresholds) -> None:
        self.policy = policy
        self.baseline: Baseline | None = None
        self._readings: list[tuple[float, float, float, float]] = []

    def add(
        self,
        ts: float,
        snap: Snapshot,
        rates: Mapping[str, float],
        *,
        in_blackout: bool,
        console_active: bool,
    ) -> Baseline | None:
        if self.baseline is not None:
            return self.baseline
        p99s = [n.p99_seconds for n in snap.nodes if n.p99_seconds is not None]
        quiet = (
            not in_blackout
            and not console_active
            and snap.status == "ok"
            and _complete_rates(snap, rates)
            and len(p99s) == len(snap.nodes)
            and not _absolute_findings(snap, self.policy)
        )
        if not quiet:
            self._readings.clear()
            return None
        self._readings.append((ts, max(p99s), float(rates["qps"]), float(rates["contended_per_s"])))
        if ts - self._readings[0][0] < self.policy.baseline_window_seconds:
            return None
        _, p99, qps, contended = zip(*self._readings, strict=True)
        self.baseline = Baseline(
            p99_seconds=statistics.median(p99),
            qps=statistics.median(qps),
            contended_per_s=statistics.median(contended),
        )
        self._readings.clear()
        return self.baseline

    def seconds_left(self) -> float:
        """How long the window still needs: 0 once there is a baseline, infinity while
        no quiet reading has been taken since the window last restarted."""
        if self.baseline is not None:
            return 0.0
        if not self._readings:
            return math.inf
        covered = self._readings[-1][0] - self._readings[0][0]
        return max(0.0, self.policy.baseline_window_seconds - covered)


class HealthRules:
    """assess() with memory: the two-reading rule for pause, and the baseline."""

    PAUSE_READINGS = 2

    def __init__(self, policy: Thresholds, baseline: Baseline | None = None) -> None:
        self.policy = policy
        self._window = BaselineWindow(policy)
        self._window.baseline = baseline
        self._bad_readings = 0
        self._last_counted: float | None = None

    @property
    def baseline(self) -> Baseline | None:
        return self._window.baseline

    def restore_baseline(self, baseline: Baseline) -> None:
        """Start from a baseline learned earlier in the run; a learned one is kept."""
        if self._window.baseline is None:
            self._window.baseline = baseline

    def set_policy(self, policy: Thresholds) -> None:
        """New thresholds from the next reading on. The baseline is kept."""
        self.policy = policy
        self._window.policy = policy

    def observe_quiet(
        self,
        ts: float,
        snap: Snapshot,
        rates: Mapping[str, float],
        *,
        in_blackout: bool,
        console_active: bool,
    ) -> Baseline | None:
        return self._window.add(
            ts, snap, rates, in_blackout=in_blackout, console_active=console_active
        )

    def evaluate(self, snap: Snapshot, rates: Mapping[str, float]) -> Verdict:
        verdict = assess(
            snap,
            rates,
            self.baseline,
            self.policy,
            baseline_seconds_left=self._window.seconds_left(),
        )
        if verdict.level != "pause":
            self._bad_readings = 0
            self._last_counted = None
            return verdict
        # A node refreshes its row every 10 s. Sampling the same row twice is one
        # reading, so count a bad reading only when some node has refreshed.
        key = max((n.updated_epoch for n in snap.nodes), default=None)
        if key is not None and key != self._last_counted:
            self._bad_readings += 1
            self._last_counted = key
        if self._bad_readings >= self.PAUSE_READINGS:
            return verdict
        return Verdict(
            "hold",
            f"{verdict.reason} (reading {self._bad_readings} of {self.PAUSE_READINGS} "
            "before a pause)",
            verdict.findings,
        )
