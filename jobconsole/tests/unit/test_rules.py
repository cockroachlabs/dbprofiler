"""Health rules: from a metrics snapshot to green, hold, pause or stop, with a reason."""

from dataclasses import replace

import pytest

from jobconsole.health import rules
from jobconsole.health.metrics import NodeSample, Snapshot, StoreSample

GIB = 1024**3


def node(node_id=1, **overrides):
    base = NodeSample(
        node_id=node_id,
        updated_epoch=1000.0,
        age_seconds=3.0,
        cpu_fraction=0.30,
        rss_bytes=4 * GIB,
        total_mem_bytes=16 * GIB,
        query_count=50000,
        contended_count=100,
        p99_seconds=0.040,
        rtt_seconds=0.001,
        live_nodes=3,
    )
    return replace(base, **overrides)


def store(store_id=1, node_id=1, **overrides):
    base = StoreSample(
        node_id=node_id,
        store_id=store_id,
        age_seconds=3.0,
        io_overload=0.1,
        l0_sublevels=2,
        capacity_bytes=1000 * GIB,
        available_bytes=600 * GIB,
    )
    return replace(base, **overrides)


def snapshot(nodes=None, stores=None):
    nodes = nodes if nodes is not None else [node(1), node(2), node(3)]
    stores = stores if stores is not None else [store(i, i) for i in (1, 2, 3)]
    return Snapshot.from_samples(nodes, stores)


def with_node2(**overrides):
    return snapshot(nodes=[node(1), node(2, **overrides), node(3)])


def with_store2(**overrides):
    return snapshot(stores=[store(1, 1), store(2, 2, **overrides), store(3, 3)])


BASELINE = rules.Baseline(p99_seconds=0.050, qps=1000.0, contended_per_s=10.0)
HEALTHY_RATES = {"qps": 1000.0, "contended_per_s": 10.0, "nodes_with_rate": 3}
POLICY = rules.Thresholds(expected_nodes=3)


def assess(snap=None, rates=None, baseline=BASELINE, policy=POLICY):
    return rules.assess(
        snap if snap is not None else snapshot(),
        rates if rates is not None else HEALTHY_RATES,
        baseline,
        policy,
    )


# --- P99 limit ---------------------------------------------------------------


def test_p99_limit_is_one_and_a_half_times_baseline_when_that_is_higher():
    assert rules.Baseline(0.100, 1, 0).p99_limit(rules.Thresholds()) == pytest.approx(0.150)


def test_p99_limit_is_baseline_plus_20ms_when_that_is_higher():
    assert rules.Baseline(0.010, 1, 0).p99_limit(rules.Thresholds()) == pytest.approx(0.030)


def test_p99_limit_crossover_at_40ms():
    assert rules.Baseline(0.040, 1, 0).p99_limit(rules.Thresholds()) == pytest.approx(0.060)


def test_p99_limit_set_directly_wins():
    policy = rules.Thresholds(p99_limit_seconds=0.250)
    assert rules.Baseline(0.100, 1, 0).p99_limit(policy) == pytest.approx(0.250)


# --- Healthy -----------------------------------------------------------------


def test_a_healthy_cluster_is_green():
    verdict = assess()
    assert verdict.level == "green"
    assert verdict.findings == ()
    assert verdict.reason == "Healthy"


# --- The threshold table, at hold and at pause -------------------------------
# Each row: a snapshot change, the rates, the expected level, and words the reason
# must contain (metric, value and limit). Values sit just past each threshold; the
# rows marked green sit just inside it.

P99_LIMIT = 0.075  # max(1.5 x 50 ms, 50 ms + 20 ms)

THRESHOLD_TABLE = [
    # CPU, any node
    ("cpu inside hold", with_node2(cpu_fraction=0.80), HEALTHY_RATES, "green", ()),
    (
        "cpu hold",
        with_node2(cpu_fraction=0.81),
        HEALTHY_RATES,
        "hold",
        ("CPU", "81%", "80%", "node 2"),
    ),
    ("cpu inside pause", with_node2(cpu_fraction=0.90), HEALTHY_RATES, "hold", ("CPU", "90%")),
    (
        "cpu pause",
        with_node2(cpu_fraction=0.91),
        HEALTHY_RATES,
        "pause",
        ("CPU", "91%", "90%", "node 2"),
    ),
    # Memory, any node
    ("memory inside hold", with_node2(rss_bytes=0.80 * 16 * GIB), HEALTHY_RATES, "green", ()),
    (
        "memory hold",
        with_node2(rss_bytes=0.81 * 16 * GIB),
        HEALTHY_RATES,
        "hold",
        ("Memory", "81%", "80%", "node 2"),
    ),
    (
        "memory pause",
        with_node2(rss_bytes=0.91 * 16 * GIB),
        HEALTHY_RATES,
        "pause",
        ("Memory", "91%", "90%", "node 2"),
    ),
    # Disk I/O: admission.io.overload, CockroachDB's own L0 score
    ("io inside hold", with_store2(io_overload=0.5), HEALTHY_RATES, "green", ()),
    (
        "io hold",
        with_store2(io_overload=0.51),
        HEALTHY_RATES,
        "hold",
        ("I/O overload", "0.51", "0.50", "store 2"),
    ),
    ("io inside pause", with_store2(io_overload=0.99), HEALTHY_RATES, "hold", ("I/O overload",)),
    (
        "io pause",
        with_store2(io_overload=1.0),
        HEALTHY_RATES,
        "pause",
        ("I/O overload", "1.00", "store 2"),
    ),
    (
        "io reason shows L0 for context",
        with_store2(io_overload=0.6, l0_sublevels=12),
        HEALTHY_RATES,
        "hold",
        ("I/O overload 0.60", "L0 12 sublevels"),
    ),
    # Many sublevels in a small L0: CockroachDB's own score bounds the count by L0 size,
    # so a raw count over 20 is not overload unless admission.io.overload says so.
    (
        "raw l0 is not judged",
        with_store2(io_overload=0.2, l0_sublevels=30),
        HEALTHY_RATES,
        "green",
        (),
    ),
    # Throughput: below 70% of baseline while P99 is elevated (pause only)
    (
        "qps drop alone",
        snapshot(),
        {**HEALTHY_RATES, "qps": 690.0},
        "green",
        (),
    ),
    (
        "qps drop with p99 elevated",
        with_node2(p99_seconds=0.061),
        {**HEALTHY_RATES, "qps": 690.0},
        "pause",
        ("Throughput", "690", "700", "P99"),
    ),
    (
        "qps at 70% with p99 elevated",
        with_node2(p99_seconds=0.061),
        {**HEALTHY_RATES, "qps": 700.0},
        "hold",  # only the P99 hold row
        ("P99",),
    ),
    # Contention: hold above 2x baseline; pause above 3x baseline and 5% of queries
    ("contention inside hold", snapshot(), {**HEALTHY_RATES, "contended_per_s": 20.0}, "green", ()),
    (
        "contention hold",
        snapshot(),
        {**HEALTHY_RATES, "contended_per_s": 21.0},
        "hold",
        ("Contention", "21.0/s", "20.0/s"),
    ),
    (
        "contention 3x but under 5%",
        snapshot(),
        {**HEALTHY_RATES, "contended_per_s": 49.0},
        "hold",
        ("Contention",),
    ),
    (
        "contention pause",
        snapshot(),
        {**HEALTHY_RATES, "contended_per_s": 51.0},
        "pause",
        ("Contention", "51.0/s", "30.0/s", "5%"),
    ),
    # P99 latency against the limit (75 ms here)
    ("p99 inside hold", with_node2(p99_seconds=0.060), HEALTHY_RATES, "green", ()),
    (
        "p99 hold",
        with_node2(p99_seconds=0.061),
        HEALTHY_RATES,
        "hold",
        ("P99", "61 ms", "60 ms", "node 2"),
    ),
    ("p99 inside pause", with_node2(p99_seconds=0.075), HEALTHY_RATES, "hold", ("P99",)),
    (
        "p99 pause",
        with_node2(p99_seconds=0.076),
        HEALTHY_RATES,
        "pause",
        ("P99", "76 ms", "75 ms", "node 2"),
    ),
]


@pytest.mark.parametrize(
    "snap,rates,level,words",
    [row[1:] for row in THRESHOLD_TABLE],
    ids=[row[0] for row in THRESHOLD_TABLE],
)
def test_threshold_table(snap, rates, level, words):
    verdict = assess(snap, rates)
    assert verdict.level == level, verdict.reason
    for word in words:
        assert word in verdict.reason


def test_a_host_cpu_stand_in_is_named_in_the_reason():
    snap = with_node2(cpu_fraction=0.85, host_cpu_fraction=0.85, cpu_source="host")
    verdict = assess(snap, HEALTHY_RATES)
    assert verdict.level == "hold"
    assert "Host CPU 85% on node 2" in verdict.reason


def test_contention_from_a_zero_baseline_needs_more_than_noise():
    quiet = rules.Baseline(p99_seconds=0.050, qps=1000.0, contended_per_s=0.0)
    assert assess(rates={**HEALTHY_RATES, "contended_per_s": 0.5}, baseline=quiet).level == "green"
    assert assess(rates={**HEALTHY_RATES, "contended_per_s": 1.5}, baseline=quiet).level == "hold"


def test_throughput_is_not_judged_when_some_nodes_have_no_rate():
    # Two of three nodes summed would look like a 33% drop.
    rates = {"qps": 660.0, "contended_per_s": 6.0, "nodes_with_rate": 2}
    assert assess(with_node2(p99_seconds=0.061), rates).level == "hold"


def test_no_rates_yet_skips_the_rate_rules():
    rates = {"qps": 0.0, "contended_per_s": 0.0, "nodes_with_rate": 0}
    assert assess(rates=rates).level == "green"


def test_round_trip_time_is_logged_not_judged():
    assert assess(with_node2(rtt_seconds=5.0)).level == "green"


# --- Stop --------------------------------------------------------------------


def test_a_dead_node_stops():
    snap = snapshot(nodes=[node(1, live_nodes=2), node(2, live_nodes=2)])
    verdict = assess(snap)
    assert verdict.level == "stop"
    assert "Live nodes 2 of 3" in verdict.reason


def test_a_missing_node_row_stops_even_when_liveness_has_not_noticed():
    verdict = assess(snapshot(nodes=[node(1), node(2)]))
    assert verdict.level == "stop"
    assert "2 of 3" in verdict.reason


def test_disk_under_the_floor_stops():
    verdict = assess(with_store2(available_bytes=190 * GIB))
    assert verdict.level == "stop"
    for word in ("Free disk", "19%", "20%", "store 2"):
        assert word in verdict.reason


def test_disk_at_the_floor_is_not_a_stop():
    assert assess(with_store2(available_bytes=200 * GIB)).level == "green"


def test_stop_outranks_everything():
    snap = snapshot(
        nodes=[node(1, cpu_fraction=0.99), node(2), node(3)],
        stores=[store(1, 1), store(2, 2, available_bytes=10 * GIB), store(3, 3)],
    )
    verdict = assess(snap)
    assert verdict.level == "stop"
    assert verdict.reason.startswith("Free disk")
    assert {f.level for f in verdict.findings} == {"stop", "pause"}


# --- Missing information gives hold ------------------------------------------


def test_unavailable_metrics_hold():
    verdict = assess(Snapshot.unavailable("QueryCanceled: canceling statement due to timeout"))
    assert verdict.level == "hold"
    assert "Metrics unavailable" in verdict.reason
    assert "QueryCanceled" in verdict.reason


def test_an_unavailable_reason_does_not_echo_server_text():
    planted = "OperationalError: password authentication failed: example-password"
    verdict = assess(Snapshot.unavailable(planted))
    assert "example-password" not in verdict.reason
    assert all("example-password" not in f.reason for f in verdict.findings)


def test_a_stale_row_holds():
    snap = snapshot(nodes=[node(1), node(2), node(3, age_seconds=45.0)])
    verdict = assess(snap)
    assert verdict.level == "hold"
    assert "stale" in verdict.reason
    assert "node 3" in verdict.reason
    assert "45 s" in verdict.reason


def test_a_stale_row_does_not_hide_a_pause_on_fresh_nodes():
    snap = snapshot(nodes=[node(1, cpu_fraction=0.95), node(2), node(3, age_seconds=45.0)])
    assert assess(snap).level == "pause"


def test_a_stale_row_is_not_judged_on_its_old_numbers():
    snap = snapshot(nodes=[node(1), node(2), node(3, age_seconds=45.0, cpu_fraction=0.99)])
    assert assess(snap).level == "hold"


def test_a_node_not_reporting_yet_holds_and_is_not_judged():
    # A just-started node publishes one row with every metric at zero, live_nodes too.
    zeros = dict(
        cpu_fraction=0.0,
        rss_bytes=0.0,
        total_mem_bytes=0.0,
        query_count=0.0,
        contended_count=0.0,
        p99_seconds=0.0,
        rtt_seconds=0.0,
        live_nodes=0.0,
    )
    verdict = assess(snapshot(nodes=[node(1), node(2), node(3, **zeros)]))
    assert verdict.level == "hold"
    assert "node 3" in verdict.reason
    assert "not reporting" in verdict.reason


def test_a_missing_metric_on_a_fresh_node_holds():
    verdict = assess(with_node2(cpu_fraction=None))
    assert verdict.level == "hold"
    assert "CPU" in verdict.reason and "node 2" in verdict.reason


def test_unknown_io_overload_holds_even_with_l0_reported():
    verdict = assess(with_store2(io_overload=None, l0_sublevels=2))
    assert verdict.level == "hold"
    assert "I/O overload unknown on store 2" in verdict.reason


def test_no_baseline_holds():
    verdict = assess(baseline=None)
    assert verdict.level == "hold"
    assert "baseline" in verdict.reason


def test_no_baseline_still_stops_on_a_dead_node():
    assert assess(snapshot(nodes=[node(1), node(2)]), baseline=None).level == "stop"


# --- Reasons -----------------------------------------------------------------


def test_every_finding_has_a_one_line_reason():
    snap = snapshot(
        nodes=[node(1, cpu_fraction=0.95, p99_seconds=0.2), node(2, rss_bytes=15 * GIB), node(3)],
        stores=[store(1, 1, io_overload=2.0), store(2, 2), store(3, 3)],
    )
    verdict = assess(snap, {**HEALTHY_RATES, "contended_per_s": 80.0})
    assert len(verdict.findings) >= 5
    for finding in verdict.findings:
        assert finding.reason and "\n" not in finding.reason
    assert "\n" not in verdict.reason


def test_the_reason_leads_with_the_worst_finding():
    snap = snapshot(nodes=[node(1, cpu_fraction=0.85), node(2, cpu_fraction=0.95), node(3)])
    verdict = assess(snap)
    assert verdict.reason.startswith("CPU 95% on node 2")


# --- Two readings in a row before a pause ------------------------------------


def reading(epoch, **node2):
    return snapshot(
        nodes=[
            node(1, updated_epoch=epoch),
            node(2, updated_epoch=epoch, **node2),
            node(3, updated_epoch=epoch),
        ]
    )


def test_one_bad_reading_holds_and_the_second_pauses():
    monitor = rules.HealthRules(POLICY, baseline=BASELINE)
    first = monitor.evaluate(reading(1000, cpu_fraction=0.95), HEALTHY_RATES)
    assert first.level == "hold"
    assert "CPU 95%" in first.reason
    assert "1 of 2" in first.reason
    second = monitor.evaluate(reading(1010, cpu_fraction=0.95), HEALTHY_RATES)
    assert second.level == "pause"


def test_a_good_reading_between_resets_the_count():
    monitor = rules.HealthRules(POLICY, baseline=BASELINE)
    monitor.evaluate(reading(1000, cpu_fraction=0.95), HEALTHY_RATES)
    assert monitor.evaluate(reading(1010), HEALTHY_RATES).level == "green"
    assert monitor.evaluate(reading(1020, cpu_fraction=0.95), HEALTHY_RATES).level == "hold"


def test_a_hold_reading_between_resets_the_count():
    monitor = rules.HealthRules(POLICY, baseline=BASELINE)
    monitor.evaluate(reading(1000, cpu_fraction=0.95), HEALTHY_RATES)
    assert monitor.evaluate(reading(1010, cpu_fraction=0.85), HEALTHY_RATES).level == "hold"
    assert monitor.evaluate(reading(1020, cpu_fraction=0.95), HEALTHY_RATES).level == "hold"


def test_the_same_reading_twice_is_one_reading():
    # Nodes refresh every 10 s; sampling faster sees the same row again.
    monitor = rules.HealthRules(POLICY, baseline=BASELINE)
    monitor.evaluate(reading(1000, cpu_fraction=0.95), HEALTHY_RATES)
    assert monitor.evaluate(reading(1000, cpu_fraction=0.95), HEALTHY_RATES).level == "hold"
    assert monitor.evaluate(reading(1010, cpu_fraction=0.95), HEALTHY_RATES).level == "pause"


def test_stop_needs_only_one_reading():
    monitor = rules.HealthRules(POLICY, baseline=BASELINE)
    snap = snapshot(stores=[store(1, 1, available_bytes=1 * GIB), store(2, 2), store(3, 3)])
    assert monitor.evaluate(snap, HEALTHY_RATES).level == "stop"


def test_pause_persists_while_readings_stay_bad():
    monitor = rules.HealthRules(POLICY, baseline=BASELINE)
    for epoch in (1000, 1010):
        monitor.evaluate(reading(epoch, cpu_fraction=0.95), HEALTHY_RATES)
    assert monitor.evaluate(reading(1020, cpu_fraction=0.95), HEALTHY_RATES).level == "pause"


# --- Baseline from the first quiet window ------------------------------------

WINDOW = rules.Thresholds(expected_nodes=3, baseline_window_seconds=60)


def quiet(epoch, p99=0.040, qps=1000.0, contended=10.0):
    snap = snapshot(nodes=[node(i, updated_epoch=epoch, p99_seconds=p99) for i in (1, 2, 3)])
    return snap, {"qps": qps, "contended_per_s": contended, "nodes_with_rate": 3}


def feed(window, epochs, **kwargs):
    result = None
    for ts in epochs:
        snap, rates = quiet(
            ts, **{k: v for k, v in kwargs.items() if k in ("p99", "qps", "contended")}
        )
        result = window.add(
            ts,
            snap,
            rates,
            in_blackout=kwargs.get("in_blackout", False),
            console_active=kwargs.get("console_active", False),
        )
    return result


def test_baseline_waits_for_a_full_window():
    window = rules.BaselineWindow(WINDOW)
    assert feed(window, range(0, 60, 10)) is None  # 0..50: 50 s covered
    baseline = feed(window, [60])
    assert baseline is not None
    assert baseline.p99_seconds == pytest.approx(0.040)
    assert baseline.qps == pytest.approx(1000.0)
    assert baseline.contended_per_s == pytest.approx(10.0)


def test_baseline_is_the_median_of_the_window_and_uses_the_worst_node_p99():
    # Eight readings 10 s apart span 70 s.
    window = rules.BaselineWindow(replace(WINDOW, baseline_window_seconds=70))
    values = [(0.040, 900.0), (0.050, 1000.0), (0.300, 5000.0), (0.045, 950.0)]
    result = None
    for i, (p99, qps) in enumerate(values * 2):
        snap = snapshot(
            nodes=[node(1, p99_seconds=0.001), node(2, p99_seconds=p99), node(3, p99_seconds=0.001)]
        )
        result = window.add(
            i * 10,
            snap,
            {"qps": qps, "contended_per_s": 1.0, "nodes_with_rate": 3},
            in_blackout=False,
            console_active=False,
        )
    assert result.p99_seconds == pytest.approx(0.0475)
    assert result.qps == pytest.approx(975.0)


def test_a_blackout_restarts_the_window():
    window = rules.BaselineWindow(WINDOW)
    feed(window, range(0, 50, 10))
    assert feed(window, [50], in_blackout=True) is None
    assert feed(window, range(60, 120, 10)) is None  # 60..110: 50 s
    assert feed(window, [120]) is not None


def test_console_work_restarts_the_window():
    window = rules.BaselineWindow(WINDOW)
    feed(window, range(0, 50, 10))
    assert feed(window, [50], console_active=True) is None
    assert feed(window, range(60, 120, 10)) is None


def test_an_unhealthy_reading_restarts_the_window():
    # A baseline taken during an incident would make the incident look normal.
    window = rules.BaselineWindow(WINDOW)
    feed(window, range(0, 50, 10))
    hot = snapshot(nodes=[node(1, cpu_fraction=0.95), node(2), node(3)])
    assert window.add(50, hot, HEALTHY_RATES, in_blackout=False, console_active=False) is None
    assert feed(window, range(60, 120, 10)) is None


def test_a_stale_or_rateless_reading_restarts_the_window():
    window = rules.BaselineWindow(WINDOW)
    feed(window, range(0, 50, 10))
    stale = snapshot(nodes=[node(1), node(2), node(3, age_seconds=45.0)])
    assert window.add(50, stale, HEALTHY_RATES, in_blackout=False, console_active=False) is None
    assert feed(window, range(60, 110, 10)) is None
    rateless = {"qps": 0.0, "contended_per_s": 0.0, "nodes_with_rate": 0}
    snap, _ = quiet(110)
    assert window.add(110, snap, rateless, in_blackout=False, console_active=False) is None
    assert feed(window, range(120, 180, 10)) is None


def test_the_first_baseline_is_kept():
    window = rules.BaselineWindow(WINDOW)
    first = feed(window, range(0, 70, 10))
    later = feed(window, range(70, 200, 10), p99=0.500, qps=1.0)
    assert later == first


def test_health_rules_hold_until_the_baseline_window_completes():
    monitor = rules.HealthRules(WINDOW)
    for ts in range(0, 60, 10):
        snap, rates = quiet(ts)
        monitor.observe_quiet(ts, snap, rates, in_blackout=False, console_active=False)
        assert monitor.evaluate(snap, rates).level == "hold"
    snap, rates = quiet(60)
    monitor.observe_quiet(60, snap, rates, in_blackout=False, console_active=False)
    assert monitor.baseline is not None
    assert monitor.evaluate(snap, rates).level == "green"


def test_the_baseline_hold_counts_down_the_window():
    policy = replace(WINDOW, baseline_window_seconds=600)
    monitor = rules.HealthRules(policy)
    reasons = []
    snap, rates = quiet(0)
    reasons.append(monitor.evaluate(snap, rates).reason)  # no quiet reading yet
    for ts in (10, 310, 595):
        snap, rates = quiet(ts)
        monitor.observe_quiet(ts, snap, rates, in_blackout=False, console_active=False)
        reasons.append(monitor.evaluate(snap, rates).reason)
    assert reasons == [
        "Collecting 10 minutes of metrics for a baseline (waiting for normal load)",
        "Collecting 10 minutes of metrics for a baseline (about 10 min left)",
        "Collecting 10 minutes of metrics for a baseline (about 5 min left)",
        "Collecting 10 minutes of metrics for a baseline (about 1 min left)",
    ]


def test_the_baseline_hold_says_when_the_window_restarted():
    policy = replace(WINDOW, baseline_window_seconds=600)
    monitor = rules.HealthRules(policy)
    for ts in (0, 10, 20):
        snap, rates = quiet(ts)
        monitor.observe_quiet(ts, snap, rates, in_blackout=False, console_active=False)
    snap, rates = quiet(30)
    monitor.observe_quiet(30, snap, rates, in_blackout=True, console_active=False)
    assert monitor.evaluate(snap, rates).reason.endswith("(waiting for normal load)")


def test_assess_alone_names_the_window_without_a_countdown():
    verdict = rules.assess(*quiet(0), None, replace(WINDOW, baseline_window_seconds=600))
    assert verdict.reason == "Collecting 10 minutes of metrics for a baseline"


def test_a_restored_baseline_is_used_at_once_and_never_replaces_one_learned():
    monitor = rules.HealthRules(POLICY)
    assert monitor.baseline is None
    monitor.restore_baseline(BASELINE)
    assert monitor.baseline == BASELINE
    monitor.restore_baseline(rules.Baseline(0.5, 1.0, 0.0))
    assert monitor.baseline == BASELINE


# --- thresholds an operator changes while a run goes on -------------------------------


def test_overrides_replace_only_the_thresholds_named():
    t = rules.with_overrides(rules.Thresholds(), {"p99_limit_seconds": 0.075, "cpu_pause": 0.95})
    assert (t.p99_limit_seconds, t.cpu_pause) == (0.075, 0.95)
    assert t.memory_hold == rules.Thresholds().memory_hold


@pytest.mark.parametrize(
    "overrides, says",
    [
        ({"disk_free_floor": 0.05}, "disk_free_floor cannot be changed"),
        ({"p99_limit_seconds": 2.0}, "p99_limit_seconds must be between"),
        ({"memory_hold": 0.93}, "memory_hold must be between"),
        ({"cpu_hold": 0.92, "cpu_pause": 0.90}, "cpu_hold must be under cpu_pause"),
        ({"io_pause": "high"}, "io_pause must be a number"),
    ],
)
def test_overrides_outside_their_bounds_are_refused_by_name(overrides, says):
    with pytest.raises(ValueError, match=says):
        rules.with_overrides(rules.Thresholds(), overrides)


def test_new_thresholds_apply_to_the_next_reading():
    policy = replace(POLICY, p99_limit_seconds=0.037)
    r = rules.HealthRules(policy, baseline=BASELINE)
    snap = with_node2(p99_seconds=0.060)
    assert r.evaluate(snap, HEALTHY_RATES).level != "green"
    r.set_policy(rules.with_overrides(r.policy, {"p99_limit_seconds": 0.075}))
    assert r.evaluate(snap, HEALTHY_RATES).level == "green"
