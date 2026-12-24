"""The planner's catalog queries against a real CockroachDB."""

import time
import uuid

from jobconsole.processors.index_rebuild import planner


def test_read_catalog_and_plan(connect):
    conn = connect()
    t = f"plan_{uuid.uuid4().hex[:8]}"
    conn.execute(
        f"CREATE TABLE {t} (id INT PRIMARY KEY, a INT, b STRING, c INT, "
        f"INDEX {t}_a_idx (a) STORING (b), UNIQUE INDEX {t}_c_key (c), "
        f"INDEX {t}_b_idx (b) WHERE a > 0)"
    )
    conn.execute(
        f"INSERT INTO {t} SELECT i, i, 'v' || i::STRING, i FROM generate_series(1, 500) AS i"
    )
    conn.execute(f"SELECT b FROM {t}@{t}_a_idx WHERE a = 1")

    # Statement statistics are recorded a moment after the statement finishes.
    deadline = time.monotonic() + 15
    while True:
        catalog = planner.read_catalog(conn)
        if (t, f"{t}_a_idx") in catalog.hinted or time.monotonic() > deadline:
            break
        time.sleep(0.5)
    result = planner.plan(catalog)

    [mine] = [x for x in result.tasks if x.spec["table_name"] == t]  # one task per table
    assert mine.spec["table_bytes"] > 0
    by_index = {e["index"]["name"]: e["index"] for e in mine.spec["indexes"]}
    assert sorted(by_index) == sorted([f"{t}_a_idx", f"{t}_c_key", f"{t}_b_idx"])
    a = by_index[f"{t}_a_idx"]
    assert a["bytes"] > 0
    assert a["storing"] == ["b"]
    assert a["hinted_by_app"] is True
    assert by_index[f"{t}_c_key"]["unique"] is True
    assert by_index[f"{t}_b_idx"]["partial"] is True
    assert by_index[f"{t}_b_idx"]["hinted_by_app"] is False
    assert catalog.cluster_auto_stats is True
    # The text renders and names every task.
    text = planner.render_plan(result)
    for name in by_index:
        assert name in text


def test_foreign_keys_and_views_that_name_an_index_are_read(connect):
    conn = connect()
    p = f"plan_fk_{uuid.uuid4().hex[:8]}"
    conn.execute(
        f"CREATE TABLE {p} (id INT PRIMARY KEY, code INT, v INT, w INT, "
        f"CONSTRAINT {p}_code_key UNIQUE (code), INDEX {p}_v_idx (v), INDEX {p}_w_idx (w))"
    )
    conn.execute(f"CREATE TABLE {p}_child (id INT PRIMARY KEY, code INT REFERENCES {p} (code))")
    conn.execute(f"CREATE VIEW {p}_view AS SELECT v FROM {p}@{p}_v_idx")
    conn.execute(
        f"CREATE FUNCTION {p}_fn() RETURNS INT LANGUAGE SQL AS "
        f"'SELECT w FROM {p}@{{FORCE_INDEX={p}_w_idx}} LIMIT 1'"
    )
    # A view on the table that names no index blocks nothing.
    conn.execute(f"CREATE VIEW {p}_plain AS SELECT code FROM {p}")

    result = planner.plan(planner.read_catalog(conn))

    [mine] = [x for x in result.tasks if x.spec["table_name"] == p]
    by_index = {e["index"]["name"]: e for e in mine.spec["indexes"]}
    assert sorted(by_index) == [f"{p}_code_key"]
    database = conn.execute("SELECT current_database()").fetchone()[0]
    assert by_index[f"{p}_code_key"]["referenced_by"] == [
        {"table": f"{database}.public.{p}_child", "constraint": f"{p}_child_code_fkey"}
    ]
    [v] = [w for w in result.warnings if f"{p}_v_idx" in w]
    assert f"{p}_view" in v
    [f] = [w for w in result.warnings if f"{p}_w_idx" in w]
    assert f"{p}_fn" in f
