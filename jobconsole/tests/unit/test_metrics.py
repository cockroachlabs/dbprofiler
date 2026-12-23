"""Parsing cluster metrics read over SQL, from recorded rows with synthetic values."""

import json
from dataclasses import replace
from pathlib import Path

import psycopg
import pytest

from jobconsole.health import metrics

FIXTURES = Path(__file__).resolve().parents[1] / "fixtures"


def rows(name):
    return json.loads((FIXTURES / name).read_text())


@pytest.fixture
def nodes():
    return metrics.parse_node_rows(rows("kv_node_status.json"))


@pytest.fixture
def stores():
    return metrics.parse_store_rows(rows("kv_store_status.json"))


def test_node_units_are_converted(nodes):
    n1 = nodes[0]
    assert n1.node_id == 1
    assert n1.cpu_fraction == pytest.approx(0.31)
    assert n1.memory_fraction == pytest.approx(2147483648 / 17179869184)
    assert n1.p99_seconds == pytest.approx(0.045)
    assert n1.rtt_seconds == pytest.approx(0.0008)


def test_process_cpu_is_used_when_the_node_reports_it(nodes):
    # Host CPU covers every process on the machine, so it is only a stand-in.
    assert nodes[0].cpu_fraction == pytest.approx(0.31)
    assert nodes[0].host_cpu_fraction == pytest.approx(0.48)
    assert nodes[0].cpu_source == "process"


def test_a_zero_process_cpu_falls_back_to_host_cpu():
    # A node on macOS reports its own CPU as exactly 0 while the host's is real.
    row = rows("kv_node_status.json")[1] | {"cpu": 0.0, "host_cpu": 0.55}
    (node,) = metrics.parse_node_rows([row])
    assert node.cpu_fraction == pytest.approx(0.55)
    assert node.cpu_source == "host"


def test_zero_on_both_stays_zero():
    row = rows("kv_node_status.json")[1] | {"cpu": 0.0, "host_cpu": 0.0}
    (node,) = metrics.parse_node_rows([row])
    assert node.cpu_fraction == 0.0
    assert node.cpu_source == "process"


def test_a_missing_metric_is_none_not_an_error(nodes):
    n3 = nodes[2]
    assert n3.cpu_fraction is None
    assert n3.rtt_seconds is None


def test_store_free_fraction(stores):
    assert stores[1].free_fraction == pytest.approx(120 / 500)
    assert stores[1].io_overload == pytest.approx(0.4)
    assert stores[1].l0_sublevels == 9


def test_a_row_older_than_30s_makes_the_snapshot_stale(nodes, stores):
    snap = metrics.Snapshot.from_samples(nodes, stores)
    assert snap.status == "stale"
    assert snap.stale_nodes == (3,)


def test_fresh_rows_make_an_ok_snapshot(nodes, stores):
    snap = metrics.Snapshot.from_samples(nodes[:2], stores[:2])
    assert snap.status == "ok"
    assert snap.stale_nodes == ()


def test_a_node_that_has_not_reported_yet_counts_as_stale(nodes, stores):
    # A node publishes its first status row with every metric at zero, before its
    # first real metrics pass. Zero total memory is the tell: no node has none.
    fresh = replace(nodes[0], cpu_fraction=0.0, rss_bytes=0.0, total_mem_bytes=0.0)
    snap = metrics.Snapshot.from_samples([fresh, nodes[1]], stores[:2])
    assert snap.status == "stale"
    assert snap.stale_nodes == (1,)


def test_no_rows_is_unavailable():
    assert metrics.Snapshot.from_samples([], []).status == "unavailable"


def test_rates_come_from_counter_deltas_over_node_time(nodes):
    before = nodes[0]
    after = replace(before, updated_epoch=1010.0, query_count=52000, contended_count=170)
    assert metrics.node_rates(before, after) == pytest.approx(
        {"qps": 200.0, "contended_per_s": 5.0}
    )


def test_no_refresh_since_last_read_gives_no_rate(nodes):
    assert metrics.node_rates(nodes[0], nodes[0]) is None


def test_a_counter_reset_gives_no_rate(nodes):
    before = nodes[0]
    after = replace(before, updated_epoch=1010.0, query_count=10)
    assert metrics.node_rates(before, after) is None


def test_cluster_rates_sum_nodes_with_a_rate(nodes, stores):
    before = metrics.Snapshot.from_samples(nodes, stores)
    later = [
        replace(nodes[0], updated_epoch=1010.0, query_count=51000, contended_count=120),
        replace(nodes[1], updated_epoch=1011.0, query_count=62000, contended_count=90),
        nodes[2],  # stale: no new reading, no rate
    ]
    after = metrics.Snapshot.from_samples(later, stores)
    assert metrics.cluster_rates(before, after) == pytest.approx(
        {"qps": 200.0, "contended_per_s": 1.0, "nodes_with_rate": 2}
    )


class _TimingOut:
    """A connection whose every statement hits the statement timeout."""

    def execute(self, *args, **kwargs):
        raise psycopg.errors.QueryCanceled("canceling statement due to statement timeout")


def test_a_timeout_reads_as_unavailable():
    snap = metrics.read_snapshot(_TimingOut(), timeout_seconds=5)
    assert snap.status == "unavailable"
    assert "timeout" in snap.error


def test_p50_is_read_in_seconds(nodes):
    assert nodes[0].p50_seconds == pytest.approx(0.004)
    assert nodes[2].p50_seconds is None


# --- chart samples --------------------------------------------------------------------


def test_chart_metrics_give_one_row_per_fresh_node_with_the_chart_keys(nodes, stores):
    before = metrics.Snapshot.from_samples(nodes[:2], stores[:2])
    later = [
        replace(nodes[0], updated_epoch=1030.0, query_count=53000),
        replace(nodes[1], updated_epoch=1031.0, query_count=61600),
    ]
    after = metrics.Snapshot.from_samples(later, stores[:2])
    rows = metrics.chart_metrics(before, after)
    assert sorted(rows) == [1, 2]
    assert rows[1] == pytest.approx(
        {
            "qps": 100.0,
            "p50_seconds": 0.004,
            "p99_seconds": 0.045,
            "cpu_fraction": 0.31,
            "memory_fraction": 2147483648 / 17179869184,
            "io_overload": 0.05,
            "disk_free_fraction": 300 / 500,
        }
    )
    assert rows[2]["qps"] == pytest.approx(20.0)


def test_chart_metrics_leave_out_stale_and_unreported_nodes(nodes, stores):
    # A stale row repeats old numbers and an unreported one is all zeros: either would
    # draw a reading that never happened.
    blank = replace(nodes[1], cpu_fraction=0.0, rss_bytes=0.0, total_mem_bytes=0.0)
    snap = metrics.Snapshot.from_samples([nodes[0], blank, nodes[2]], stores)
    assert sorted(metrics.chart_metrics(None, snap)) == [1]


def test_chart_metrics_without_a_rate_or_a_value_leave_the_key_out(nodes, stores):
    no_p50 = replace(nodes[0], p50_seconds=None)
    snap = metrics.Snapshot.from_samples([no_p50], stores[:1])
    row = metrics.chart_metrics(None, snap)[1]
    assert "qps" not in row  # no earlier reading to take a rate from
    assert "p50_seconds" not in row
    # Same reading twice: the node has not refreshed, so there is no rate either.
    assert "qps" not in metrics.chart_metrics(snap, snap)[1]


def test_chart_metrics_take_the_worst_store_of_a_node(nodes, stores):
    second = replace(stores[0], store_id=9, io_overload=0.7, available_bytes=100e9)
    snap = metrics.Snapshot.from_samples(nodes[:1], [stores[0], second])
    row = metrics.chart_metrics(None, snap)[1]
    assert row["io_overload"] == pytest.approx(0.7)
    assert row["disk_free_fraction"] == pytest.approx(100 / 500)


def test_an_unavailable_snapshot_has_no_chart_metrics():
    assert metrics.chart_metrics(None, metrics.Snapshot.unavailable("Timeout")) == {}
