"""The SQL review guard: what it rejects, proven on planted input, then applied to the
real source tree."""

from pathlib import Path

import pytest

from jobconsole import safety, sql

SRC = Path(safety.__file__).resolve().parent


# --- inline SQL outside sql.py -------------------------------------------------------


def test_finds_a_query_written_inline():
    source = 'def f(conn):\n    conn.execute("SELECT id FROM t WHERE x = %s", (1,))\n'
    assert safety.find_inline_sql(source) == [(2, "SELECT id FROM t WHERE x = %s")]


def test_finds_inline_sql_in_lower_case_and_after_whitespace():
    source = 'q = """\n    alter table t set (x = 1)\n"""\n'
    assert len(safety.find_inline_sql(source)) == 1


def test_finds_sql_built_with_an_f_string():
    source = 'def f(t):\n    return f"DROP INDEX {t}"\n'
    assert len(safety.find_inline_sql(source)) == 1


def test_ignores_docstrings_and_prose():
    source = (
        '"""Select the next task. Create nothing."""\n'
        "def f():\n"
        '    """Set the lane."""\n'
        '    return "selected"\n'
    )
    assert safety.find_inline_sql(source) == []


@pytest.mark.parametrize("path", sorted(SRC.rglob("*.py")), ids=lambda p: p.name)
def test_no_module_but_sql_py_writes_sql(path):
    if path.name in safety.SQL_HOME_MODULES:
        pytest.skip("this module is where SQL lives")
    assert safety.find_inline_sql(path.read_text()) == []


# --- what a statement may say --------------------------------------------------------


@pytest.mark.parametrize(
    "text",
    [
        "SELECT count(*) FROM t",
        "select COUNT ( 1 ) from t",
        "SET CLUSTER SETTING sql.stats.automatic_collection.enabled = false",
        "set   cluster\nsetting x = 1",
    ],
)
def test_rejects_forbidden_statements(text):
    assert safety.audit_constants({"SQL_PLANTED": text}) != []


def test_job_control_only_in_its_own_constants():
    assert safety.audit_constants({"SQL_PLANTED": "PAUSE JOB %s"}) != []
    assert safety.audit_constants({"SQL_PAUSE_OWN_JOB": "PAUSE JOB %s"}) == []


def test_job_control_only_by_bound_id():
    planted = {"SQL_PAUSE_OWN_JOB": "PAUSE JOBS (SELECT job_id FROM [SHOW JOBS])"}
    assert safety.audit_constants(planted) != []


def test_create_statistics_only_in_its_own_constant():
    assert safety.audit_constants({"SQL_PLANTED": "CREATE STATISTICS s FROM t"}) != []


def test_every_statement_constant_is_named_sql():
    assert safety.audit_constants({"QUERY": "SELECT 1"}) != []


def test_the_real_constants_pass():
    assert safety.audit_constants(safety.module_constants(sql)) == []


def test_the_real_module_has_the_job_control_constants():
    names = safety.module_constants(sql)
    assert set(safety.JOB_CONTROL_CONSTANTS) <= set(names)


# --- identifiers ---------------------------------------------------------------------


@pytest.mark.parametrize(
    ("name", "quoted"),
    [
        ("orders", '"orders"'),
        ("Orders", '"Orders"'),
        ('we"ird', '"we""ird"'),
        ("idx__rb", '"idx__rb"'),
    ],
)
def test_quote_ident(name, quoted):
    assert sql.quote_ident(name) == quoted


@pytest.mark.parametrize("bad", ["", "a\x00b"])
def test_quote_ident_rejects_what_cannot_be_an_identifier(bad):
    with pytest.raises(ValueError):
        sql.quote_ident(bad)
