"""Swim lanes: one per size class, each with a cap and a current concurrency."""

import pytest

from jobconsole.controller import lanes as ln

MIN = 60.0


def test_caps_are_the_spec_defaults_and_lanes_start_at_half():
    lanes = ln.Lanes()
    assert lanes.caps == {"huge": 1, "large": 2, "medium": 4, "small": 8}
    # Half, rounded up, so a lane with a cap of one can still run.
    assert lanes.current == {"huge": 1, "large": 1, "medium": 2, "small": 4}


def test_free_slots_are_current_concurrency_minus_running():
    lanes = ln.Lanes()
    assert lanes.free_slots("medium", running=0) == 2
    assert lanes.free_slots("medium", running=1) == 1
    assert lanes.free_slots("medium", running=5) == 0


def test_a_lane_grows_by_one_after_ten_green_minutes_to_the_most_queued_lane():
    lanes = ln.Lanes()
    queued = {"large": 900.0, "medium": 300.0, "small": 60.0}
    assert lanes.observe(0.0, "green", queued) is None
    assert lanes.observe(9 * MIN + 59, "green", queued) is None
    assert lanes.observe(10 * MIN, "green", queued) == "large"
    assert lanes.current["large"] == 2
    # The next slot needs another ten green minutes.
    assert lanes.observe(15 * MIN, "green", queued) is None
    # large is at its cap of 2, so the next most queued lane gets the slot.
    assert lanes.observe(20 * MIN, "green", queued) == "medium"
    assert lanes.current == {"huge": 1, "large": 2, "medium": 3, "small": 4}


def test_growth_skips_a_lane_at_its_cap_and_lanes_with_nothing_queued():
    lanes = ln.Lanes()
    lanes.observe(0.0, "green", {})
    # huge is at its cap of 1; small has nothing queued.
    assert lanes.observe(10 * MIN, "green", {"huge": 5000.0, "medium": 10.0}) == "medium"
    assert lanes.current["huge"] == 1 and lanes.current["medium"] == 3


def test_any_reading_that_is_not_green_restarts_the_ten_minutes():
    lanes = ln.Lanes()
    queued = {"small": 100.0}
    lanes.observe(0.0, "green", queued)
    lanes.observe(9 * MIN, "hold", queued)
    lanes.observe(10 * MIN, "green", queued)
    assert lanes.observe(19 * MIN, "green", queued) is None
    assert lanes.observe(20 * MIN, "green", queued) == "small"


def test_halving_on_a_pause_rounds_down_so_the_heavy_lanes_can_empty():
    lanes = ln.Lanes()
    lanes.current.update({"huge": 1, "large": 2, "medium": 4, "small": 8})
    lanes.halve()
    assert lanes.current == {"huge": 0, "large": 1, "medium": 2, "small": 4}


def test_halving_restarts_the_growth_clock():
    lanes = ln.Lanes()
    queued = {"small": 100.0}
    lanes.observe(0.0, "green", queued)
    lanes.halve()
    assert lanes.observe(10 * MIN, "green", queued) is None


def test_pause_order_is_huge_then_large_and_small_and_medium_finish():
    lanes = ln.Lanes()
    lanes.current.update({"huge": 1, "large": 2, "medium": 4, "small": 8})
    running = {"huge": ["h1"], "large": ["l1", "l2"], "medium": ["m1", "m2", "m3"], "small": ["s"]}
    lanes.halve()
    # huge drops to 0 and large to 1: the huge task, then one large task, are paused.
    # Medium and small go over their halved lanes only until running tasks finish.
    assert lanes.to_pause(running) == ["h1", "l2"]


def test_nothing_is_paused_when_every_lane_fits():
    lanes = ln.Lanes()
    assert lanes.to_pause({"huge": ["h1"], "large": ["l1"]}) == []


def test_resuming_paused_tasks_makes_room_up_to_the_cap():
    lanes = ln.Lanes()
    lanes.halve()
    assert lanes.current["huge"] == 0
    lanes.make_room("huge", 1)
    lanes.make_room("large", 5)
    assert lanes.current["huge"] == 1
    assert lanes.current["large"] == 2  # never past the cap


def test_a_live_cap_change_bounds_current_concurrency():
    lanes = ln.Lanes()
    lanes.set_cap("small", 2)
    assert lanes.caps["small"] == 2 and lanes.current["small"] == 2
    lanes.set_cap("small", 10)
    assert lanes.current["small"] == 2  # raising a cap does not add slots by itself


def test_bad_caps_are_refused():
    with pytest.raises(ValueError):
        ln.Lanes({"huge": 1, "large": 2, "medium": 4})  # small missing
    with pytest.raises(ValueError):
        ln.Lanes({"huge": -1, "large": 2, "medium": 4, "small": 8})
    with pytest.raises(ValueError):
        ln.Lanes().set_cap("giant", 1)
