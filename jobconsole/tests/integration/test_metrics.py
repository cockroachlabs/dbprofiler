"""The metrics queries against a real CockroachDB: every field the health rules need
is present under the name the parser expects."""

import dataclasses
import time

from jobconsole.health import metrics


def _settled_snapshot(conn, wait_seconds=30):
    """A node that just started reports all-zero metrics until its first metrics pass,
    and the snapshot calls it stale until then. CI starts the cluster seconds before
    this runs, so wait for that pass rather than assert on the placeholder row."""
    deadline = time.monotonic() + wait_seconds
    while True:
        snap = metrics.read_snapshot(conn, timeout_seconds=5)
        if snap.status != "stale" or time.monotonic() > deadline:
            return snap
        time.sleep(1)


def test_a_live_snapshot_has_every_field(connect):
    snap = _settled_snapshot(connect())
    assert snap.status == "ok", (snap.error, snap.stale_nodes)
    assert snap.nodes and snap.stores
    for node in snap.nodes:
        missing = [f.name for f in dataclasses.fields(node) if getattr(node, f.name) is None]
        assert missing == [], f"node {node.node_id} lacks {missing}"
        assert 0 <= node.age_seconds <= metrics.STALE_AFTER_SECONDS
        assert 0 < node.memory_fraction < 1
    for store in snap.stores:
        missing = [f.name for f in dataclasses.fields(store) if getattr(store, f.name) is None]
        assert missing == [], f"store {store.store_id} lacks {missing}"
        assert 0 < store.free_fraction <= 1
