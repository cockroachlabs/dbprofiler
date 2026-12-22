"""The Job Console must stay out of dbprofiler's way.

dbprofiler's CI runs `python -m unittest` from the repository root. unittest only
descends into directories that are packages, so as long as no directory between the
root and these tests has an __init__.py, root discovery never sees them.
"""

import ast
from pathlib import Path

CONSOLE = Path(__file__).resolve().parents[2]
SRC = CONSOLE / "src" / "jobconsole"


def test_console_and_tests_are_not_packages():
    offenders = [CONSOLE / "__init__.py"]
    offenders += list((CONSOLE / "tests").rglob("__init__.py"))
    assert [p for p in offenders if p.exists()] == []


def test_source_never_imports_dbprofiler():
    for path in SRC.rglob("*.py"):
        tree = ast.parse(path.read_text(), filename=str(path))
        for node in ast.walk(tree):
            if isinstance(node, ast.Import):
                names = [alias.name for alias in node.names]
            elif isinstance(node, ast.ImportFrom):
                names = [node.module or ""]
            else:
                continue
            assert not any(n.split(".")[0] == "dbprofiler" for n in names), path
