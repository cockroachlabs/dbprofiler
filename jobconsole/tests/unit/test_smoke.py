"""The package imports and reports a version."""

import jobconsole


def test_version_is_a_nonempty_string():
    assert isinstance(jobconsole.VERSION, str)
    assert jobconsole.VERSION
