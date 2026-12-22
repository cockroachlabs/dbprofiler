"""The metrics queries against a real CockroachDB: every field the health rules need
is present under the name the parser expects."""

import dataclasses

from jobconsole.health import metrics


def test_a_live_snapshot_has_every_field(connect):
    snap = metrics.read_snapshot(connect(), timeout_seconds=5)
    assert snap.status == "ok", snap.error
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
