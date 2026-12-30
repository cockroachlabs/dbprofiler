"""Fixtures for the service, API and CLI tests. The fakes live in fakes.py, which
tests import by name (tests/unit is on pytest's pythonpath)."""

import pytest
from fakes import PLANTED, FakeRepo


@pytest.fixture
def repo() -> FakeRepo:
    return FakeRepo()


@pytest.fixture
def planted_secret(monkeypatch):
    monkeypatch.setenv("JOBCONSOLE_TARGET_EXAMPLE", PLANTED)
    return "env:JOBCONSOLE_TARGET_EXAMPLE"
