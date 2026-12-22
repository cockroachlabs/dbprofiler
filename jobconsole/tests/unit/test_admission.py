"""Admission: whether one ready task may start now, and if not, why."""

from datetime import UTC, datetime

import pytest

from jobconsole.controller import admission as ad
from jobconsole.health.metrics import StoreSample
from jobconsole.sizing import GB, MB, Sizing

MiB = 1024 * 1024
NOW = datetime(2026, 12, 22, 12, 0, tzinfo=UTC).timestamp()


def _store(store_id, capacity, available, node_id=None):
    return StoreSample(
        node_id=node_id or store_id,
        store_id=store_id,
        age_seconds=1.0,
        io_overload=0.0,
        l0_sublevels=0.0,
        capacity_bytes=capacity,
        available_bytes=available,
    )


# Three stores of 100 GB, each 50 GB free.
STORES = (_store(1, 100 * GB, 50 * GB), _store(2, 100 * GB, 50 * GB), _store(3, 100 * GB, 50 * GB))
POLICY = ad.AdmissionPolicy(
    disk_free_floor=0.20,
    replication_factor=3,
    node_memory_bytes=8 * GB,
    backfill_buffer_bytes=512 * MiB,
    memory_share=0.25,
)


def _sizing(disk_bytes=1 * GB, est_seconds=600, backfill=True, size_class="large"):
    return Sizing(
        size_class=size_class,
        work_bytes=10 * GB,
        est_seconds=est_seconds,
        reason="r",
        disk_bytes=disk_bytes,
        backfill=backfill,
    )


def _check(sizing=None, keys=("table:110",), load=None, blackouts=(), stores=STORES, policy=POLICY):
    return ad.check(
        sizing or _sizing(),
        keys,
        now=NOW,
        stores=stores,
        load=load or ad.Load(),
        policy=policy,
        blackouts=blackouts,
    )


def test_a_task_that_fits_everywhere_is_admitted():
    decision = _check()
    assert decision.admitted
    assert decision.reasons == ()


# --- disk -----------------------------------------------------------------------------


def test_disk_is_judged_with_replication_spread_over_the_stores():
    # 30 GB new index x RF 3 = 90 GB, 30 GB per store: 50 -> 20 GB free, exactly the floor.
    assert _check(_sizing(disk_bytes=30 * GB)).admitted
    # One byte more puts every store under 20%.
    decision = _check(_sizing(disk_bytes=30 * GB + 3))
    assert not decision.admitted
    assert decision.reasons[0].startswith("Disk: store 1 (node 1) would fall to 20% free")
    assert "under the 20% floor" in decision.reasons[0]


def test_disk_counts_what_running_tasks_will_still_add():
    # Running tasks will still write 60 GB (replicated): 20 GB per store, leaving 30 GB.
    # A new 4 GB index adds 4 GB per store: 26 GB free, still over the floor.
    load = ad.Load(pending_disk_bytes=60 * GB)
    assert _check(_sizing(disk_bytes=4 * GB), load=load).admitted
    # A 11 GB index adds 11 GB per store: 19 GB free, under it.
    assert not _check(_sizing(disk_bytes=11 * GB), load=load).admitted


def test_the_fullest_store_decides():
    stores = (_store(1, 100 * GB, 50 * GB), _store(2, 100 * GB, 22 * GB))
    decision = _check(_sizing(disk_bytes=2 * GB), stores=stores)  # 3 GB per store
    assert not decision.admitted
    assert "store 2 (node 2) would fall to 19% free" in decision.reasons[0]


def test_unknown_disk_space_refuses_a_task_that_writes():
    stores = (_store(1, None, None),)
    decision = _check(stores=stores)
    assert not decision.admitted
    assert decision.reasons == ("Disk: free space unknown on store 1 (node 1)",)
    assert not _check(stores=()).admitted


def test_a_task_that_writes_nothing_skips_the_disk_check():
    stores = (_store(1, None, None),)
    assert _check(_sizing(disk_bytes=0, backfill=False), stores=stores).admitted


# --- memory ---------------------------------------------------------------------------


def test_running_backfills_times_their_buffer_stay_under_a_share_of_node_memory():
    # 25% of 8 GB is 2 GB: three 512 MiB buffers (1.61 GB) fit, a fourth (2.15 GB) does not.
    assert _check(load=ad.Load(running_backfills=2)).admitted
    decision = _check(load=ad.Load(running_backfills=3))
    assert not decision.admitted
    assert decision.reasons == (
        "Memory: 4 backfills x 536.9 MB buffer = 2.1 GB over 25% of 8.0 GB node memory (2.0 GB)",
    )


def test_a_task_without_a_backfill_takes_no_buffer():
    assert _check(_sizing(backfill=False), load=ad.Load(running_backfills=10)).admitted


def test_unknown_node_memory_refuses_a_backfill():
    policy = ad.AdmissionPolicy(node_memory_bytes=None)
    decision = _check(policy=policy)
    assert not decision.admitted
    assert decision.reasons == ("Memory: node memory unknown; preflight has not recorded it",)


# --- blackouts ------------------------------------------------------------------------


def test_a_task_must_end_before_the_next_blackout():
    backup = ad.Blackout(start=NOW + 3600, end=NOW + 7200, label="full backup")
    assert _check(_sizing(est_seconds=3600), blackouts=[backup]).admitted
    decision = _check(_sizing(est_seconds=3601), blackouts=[backup])
    assert not decision.admitted
    assert decision.reasons == (
        "Blackout: estimated 60 min would run into full backup at 2026-12-22 13:00 UTC",
    )


def test_nothing_starts_inside_a_blackout():
    hours = ad.Blackout(start=NOW - 60, end=NOW + 60, label="business hours")
    decision = _check(_sizing(est_seconds=1), blackouts=[hours])
    assert not decision.admitted
    assert decision.reasons == ("Blackout: business hours until 2026-12-22 12:01 UTC",)


def test_a_finished_blackout_is_ignored():
    past = ad.Blackout(start=NOW - 7200, end=NOW - 3600, label="full backup")
    assert _check(blackouts=[past]).admitted


def test_a_blackout_must_end_after_it_starts():
    with pytest.raises(ValueError):
        ad.Blackout(start=NOW, end=NOW, label="x")


# --- resource keys --------------------------------------------------------------------


def test_a_held_resource_key_refuses_the_task():
    load = ad.Load(held_keys={"table:110": "rebuild orders_status_idx"})
    decision = _check(load=load)
    assert not decision.admitted
    assert decision.reasons == ("Resource: table:110 is held by rebuild orders_status_idx",)
    assert _check(keys=("table:111",), load=load).admitted


def test_a_schema_change_the_console_did_not_start_locks_its_table():
    rows = [
        (110, "orders", "INDEX", "orders_total_idx", "BACKFILLING"),
        (110, "orders", "INDEX", "crdb_internal_index_5_name_placeholder", "DELETE_ONLY"),
        (120, "items", "COLUMN", "note", "WRITE_ONLY"),
    ]
    locks = ad.foreign_locks(rows, own_keys=())
    assert set(locks) == {"table:110", "table:120"}
    decision = _check(load=ad.Load(foreign_keys=locks))
    assert not decision.admitted
    assert decision.reasons == (
        "Resource: table:110 is locked by a schema change the console did not start "
        "(index orders_total_idx on orders, backfilling)",
    )


def test_the_consoles_own_schema_change_is_not_a_foreign_lock():
    rows = [(110, "orders", "INDEX", "orders_status_idx__rb", "BACKFILLING")]
    # table:110 is held by a task the console is running: that build is its own.
    assert ad.foreign_locks(rows, own_keys=("table:110",)) == {}


def test_every_failed_check_gives_its_own_reason():
    load = ad.Load(running_backfills=3, held_keys={"table:110": "t"})
    decision = _check(_sizing(disk_bytes=40 * GB), load=load)
    assert [r.split(":")[0] for r in decision.reasons] == ["Disk", "Memory", "Resource"]


def test_a_store_size_rounds_in_decimal_units():
    stores = (_store(1, 1000 * MB, 300 * MB),)
    decision = _check(_sizing(disk_bytes=40 * MB), stores=stores)
    assert decision.reasons[0].startswith("Disk: store 1 (node 1) would fall to 18% free")
