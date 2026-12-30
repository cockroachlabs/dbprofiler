"""The SQL review guard.

Two checks, both run by the unit suite:

- find_inline_sql(): no module except sql.py writes a SQL statement. A query built
  somewhere else is a query a reviewer reading sql.py cannot see.
- audit_constants(): what a statement in sql.py may say. It may never count rows or
  change a cluster setting; it may control only jobs the console started, by bound
  ID; and it may create statistics only from the one constant an approved plan uses.
"""

from __future__ import annotations

import ast
import re
from types import ModuleType

# Modules allowed to contain statement text: sql.py holds the statements, and this
# module holds the patterns that describe them.
SQL_HOME_MODULES = ("sql.py", "safety.py")

JOB_CONTROL_CONSTANTS = ("SQL_PAUSE_OWN_JOB", "SQL_RESUME_OWN_JOB", "SQL_CANCEL_OWN_JOB")
CREATE_STATISTICS_CONSTANTS = ("SQL_CREATE_STATISTICS_TASK",)

_STATEMENT_START = re.compile(
    r"^\s*(SELECT|INSERT|UPSERT|UPDATE|DELETE|CREATE|ALTER|DROP|TRUNCATE|SET|RESET|SHOW"
    r"|BEGIN|COMMIT|ROLLBACK|WITH|IMPORT|PAUSE|RESUME|CANCEL|GRANT|REVOKE|ANALYZE)\s+\S",
    re.IGNORECASE,
)
_COUNT = re.compile(r"\bcount\s*\(", re.IGNORECASE)
_CLUSTER_SETTING = re.compile(r"\bSET\s+CLUSTER\s+SETTING\b", re.IGNORECASE)
_JOB_CONTROL = re.compile(r"\b(PAUSE|RESUME|CANCEL)\s+JOBS?\b", re.IGNORECASE)
_JOB_CONTROL_BY_ID = re.compile(r"^(PAUSE|RESUME|CANCEL) JOB %s$")
_CREATE_STATISTICS = re.compile(r"\bCREATE\s+STATISTICS\b", re.IGNORECASE)


def _docstring_nodes(tree: ast.AST) -> set[int]:
    found = set()
    for node in ast.walk(tree):
        if isinstance(node, ast.Module | ast.ClassDef | ast.FunctionDef | ast.AsyncFunctionDef):
            body = node.body
            if (
                body
                and isinstance(body[0], ast.Expr)
                and isinstance(body[0].value, ast.Constant)
                and isinstance(body[0].value.value, str)
            ):
                found.add(id(body[0].value))
    return found


def find_inline_sql(source: str) -> list[tuple[int, str]]:
    """Return (line, text) for every string literal that starts like a SQL statement.

    Docstrings are prose and are skipped. Pieces of f-strings are string literals too,
    so a statement assembled with an f-string is found.
    """
    tree = ast.parse(source)
    docstrings = _docstring_nodes(tree)
    found = []
    for node in ast.walk(tree):
        if (
            isinstance(node, ast.Constant)
            and isinstance(node.value, str)
            and id(node) not in docstrings
            and _STATEMENT_START.match(node.value)
        ):
            found.append((node.lineno, node.value.strip()))
    return sorted(found)


def module_constants(module: ModuleType) -> dict[str, str]:
    """The public, upper-case string constants a module defines."""
    return {
        name: value
        for name, value in vars(module).items()
        if isinstance(value, str) and name.isupper() and not name.startswith("_")
    }


def audit_constants(constants: dict[str, str]) -> list[str]:
    """Return one line per rule a statement breaks. An empty list means it passes."""
    problems = []
    for name, text in sorted(constants.items()):
        if not name.startswith("SQL_"):
            problems.append(f"{name}: statement constants must be named SQL_*")
        if _COUNT.search(text):
            problems.append(f"{name}: never count rows; size comes from span statistics")
        if _CLUSTER_SETTING.search(text):
            problems.append(f"{name}: never change a cluster setting")
        if _JOB_CONTROL.search(text):
            if name not in JOB_CONTROL_CONSTANTS:
                problems.append(f"{name}: job control belongs only in {JOB_CONTROL_CONSTANTS}")
            elif not _JOB_CONTROL_BY_ID.match(text):
                problems.append(f"{name}: control one job, by a bound ID the console recorded")
        if _CREATE_STATISTICS.search(text) and name not in CREATE_STATISTICS_CONSTANTS:
            problems.append(f"{name}: statistics are created only by an approved plan task")
    return problems
