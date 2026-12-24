"""Sizing: size classes, the sizing block the controller reads, and learned rates."""

import pytest

from jobconsole import sizing

MB = 1_000_000
GB = 1_000_000_000

# --- Index-rebuild classes at the spec's thresholds --------------------------


@pytest.mark.parametrize(
    "work_bytes,expected",
    [
        (0, "small"),
        (100 * MB - 1, "small"),
        (100 * MB, "medium"),
        (1 * GB - 1, "medium"),
        (1 * GB, "large"),
        (25 * GB, "large"),
        (25 * GB + 1, "huge"),
        (10_000 * GB, "huge"),
    ],
)
def test_class_boundaries_on_both_sides(work_bytes, expected):
    assert sizing.size_class(work_bytes) == expected


def test_thresholds_are_tunable_per_run():
    tight = sizing.SizeThresholds(small_below=10 * MB, medium_below=50 * MB, large_up_to=1 * GB)
    assert sizing.size_class(20 * MB, tight) == "medium"
    assert sizing.size_class(50 * MB, tight) == "large"
    assert sizing.size_class(1 * GB + 1, tight) == "huge"


def test_thresholds_must_increase():
    with pytest.raises(ValueError):
        sizing.SizeThresholds(small_below=1 * GB, medium_below=100 * MB, large_up_to=25 * GB)


def test_negative_bytes_are_refused():
    with pytest.raises(ValueError):
        sizing.size_class(-1)


# --- The sizing block --------------------------------------------------------


def test_index_rebuild_block_matches_the_spec_example():
    block = sizing.size_index_rebuild(table_bytes=11_500_000_000, index_bytes=900_000_000)
    assert block.size_class == "large"
    assert block.work_bytes == 12_400_000_000
    assert block.reason == "scans 11.5 GB table, writes 0.9 GB index"


def test_estimated_seconds_come_from_the_class_rate():
    rates = sizing.RateTable(
        defaults={"small": 1 * MB, "medium": 2 * MB, "large": 4 * MB, "huge": 8 * MB}
    )
    block = sizing.size_index_rebuild(table_bytes=1 * GB, index_bytes=200 * MB, rates=rates)
    assert block.size_class == "large"
    assert block.est_seconds == 300  # 1.2 GB at 4 MB/s


def test_estimated_seconds_round_up_and_are_at_least_one():
    rates = sizing.RateTable(defaults=dict.fromkeys(sizing.SIZE_CLASSES, 3 * MB))
    assert sizing.size_index_rebuild(10 * MB, 0, rates=rates).est_seconds == 4  # 3.33 s
    assert sizing.size_index_rebuild(0, 0, rates=rates).est_seconds == 1


def test_block_json_is_the_spec_shape_and_round_trips():
    block = sizing.size_index_rebuild(table_bytes=11_500_000_000, index_bytes=900_000_000)
    data = block.to_json()
    assert set(data) == {
        "size_class",
        "work_bytes",
        "est_seconds",
        "reason",
        "disk_bytes",
        "backfill",
    }
    assert isinstance(data["work_bytes"], int) and isinstance(data["est_seconds"], int)
    assert isinstance(data["disk_bytes"], int) and isinstance(data["backfill"], bool)
    assert sizing.Sizing.from_json(data) == block


def test_an_index_rebuild_keeps_the_new_index_on_disk_and_is_a_backfill():
    # Admission needs both, and reads them from the sizing block only: the extra disk a
    # task adds until it finishes (before replication) and whether it runs a backfill.
    block = sizing.size_index_rebuild(table_bytes=11_500_000_000, index_bytes=900_000_000)
    assert block.disk_bytes == 900_000_000
    assert block.backfill is True


def test_a_block_without_disk_bytes_is_refused():
    # Admission would otherwise judge free disk on a task that claims to add nothing.
    with pytest.raises(KeyError):
        sizing.Sizing.from_json(
            {"size_class": "small", "work_bytes": 1, "est_seconds": 1, "reason": ""}
        )


def test_controller_reads_only_the_sizing_block():
    spec = {
        "kind": "index_rebuild",
        "table_bytes": 1,
        "sizing": {
            "size_class": "medium",
            "work_bytes": 500 * MB,
            "est_seconds": 10,
            "reason": "r",
            "disk_bytes": 0,
            "backfill": False,
        },
    }
    assert sizing.Sizing.from_spec(spec).size_class == "medium"


def test_a_block_with_an_unknown_class_is_refused():
    with pytest.raises(ValueError):
        sizing.Sizing.from_json(
            {
                "size_class": "giant",
                "work_bytes": 1,
                "est_seconds": 1,
                "reason": "",
                "disk_bytes": 0,
                "backfill": False,
            }
        )


@pytest.mark.parametrize(
    "n,text",
    [
        (0, "0 B"),
        (999, "999 B"),
        (1_500, "1.5 kB"),
        (100 * MB, "100.0 MB"),
        (900 * MB, "900.0 MB"),
        (1 * GB, "1.0 GB"),
        (2_500 * GB, "2.5 TB"),
    ],
)
def test_bytes_are_shown_in_decimal_units(n, text):
    assert sizing.human_bytes(n) == text


def test_small_index_reason_uses_fitting_units():
    block = sizing.size_index_rebuild(table_bytes=40 * MB, index_bytes=2_500_000)
    assert block.size_class == "small"
    assert block.reason == "scans 40.0 MB table, writes 2.5 MB index"


# --- Rates learned from finished tasks ---------------------------------------


def test_a_class_with_no_finished_task_uses_the_default():
    rates = sizing.RateTable()
    assert rates.rate("large") == sizing.DEFAULT_BYTES_PER_SECOND["large"]


def test_rates_are_a_simple_moving_average_of_the_last_n_tasks():
    rates = sizing.RateTable(window=3)
    for work, secs in [(100 * MB, 10), (200 * MB, 10), (300 * MB, 10), (600 * MB, 10)]:
        rates.observe("medium", work_bytes=work, seconds=secs)
    # The first task (10 MB/s) has left the window: mean of 20, 30, 60 MB/s.
    assert rates.rate("medium") == pytest.approx(110 * MB / 3)


def test_rates_are_kept_per_class():
    rates = sizing.RateTable()
    rates.observe("small", work_bytes=10 * MB, seconds=1)
    assert rates.rate("small") == pytest.approx(10 * MB)
    assert rates.rate("huge") == sizing.DEFAULT_BYTES_PER_SECOND["huge"]


def test_learned_rates_change_new_estimates():
    rates = sizing.RateTable()
    rates.observe("large", work_bytes=10 * GB, seconds=1000)  # 10 MB/s
    block = sizing.size_index_rebuild(table_bytes=2 * GB, index_bytes=0, rates=rates)
    assert block.est_seconds == 200


@pytest.mark.parametrize("work,secs", [(0, 10), (10 * MB, 0), (-1, 10), (10 * MB, -5)])
def test_a_finished_task_with_no_work_or_no_time_teaches_nothing(work, secs):
    rates = sizing.RateTable()
    rates.observe("small", work_bytes=work, seconds=secs)
    assert rates.rate("small") == sizing.DEFAULT_BYTES_PER_SECOND["small"]


def test_an_unknown_class_is_refused():
    rates = sizing.RateTable()
    with pytest.raises(ValueError):
        rates.observe("giant", work_bytes=1, seconds=1)
    with pytest.raises(ValueError):
        rates.rate("giant")
