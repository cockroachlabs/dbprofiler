"""Local users, roles, session tokens and connection-string secrets."""

import pytest

from jobconsole import auth, secret_refs

PLANTED = "postgresql://example-user:example-password@db.invalid:26257/example-db"


# --- passwords ------------------------------------------------------------------------


def test_a_password_verifies_against_its_own_hash_only():
    stored = auth.hash_password("example-password")
    assert auth.verify_password("example-password", stored)
    assert not auth.verify_password("example-password!", stored)
    assert "example-password" not in stored


def test_the_same_password_hashes_differently_each_time():
    assert auth.hash_password("example-password") != auth.hash_password("example-password")


def test_a_malformed_hash_never_verifies():
    assert not auth.verify_password("x", "plain-text")
    assert not auth.verify_password("x", "scrypt$bad")


def test_an_empty_or_short_password_is_refused():
    with pytest.raises(ValueError):
        auth.hash_password("")
    with pytest.raises(ValueError):
        auth.hash_password("short")


# --- roles ----------------------------------------------------------------------------


def test_roles_are_ordered_viewer_operator_admin():
    assert auth.ROLES == ("viewer", "operator", "admin")


@pytest.mark.parametrize(
    ("action", "viewer", "operator", "admin"),
    [
        ("view", True, True, True),
        ("pause", False, True, True),
        ("approve_gate", False, True, True),
        ("cancel", False, False, True),
        ("create_run", False, False, True),
        ("approve_plan", False, False, True),
        ("manage_clusters", False, False, True),
        ("manage_users", False, False, True),
    ],
)
def test_who_may_do_what(action, viewer, operator, admin):
    assert auth.allowed("viewer", action) is viewer
    assert auth.allowed("operator", action) is operator
    assert auth.allowed("admin", action) is admin


def test_an_unknown_action_or_role_is_never_allowed():
    assert not auth.allowed("admin", "drop_everything")
    assert not auth.allowed("root", "view")


# --- tokens ---------------------------------------------------------------------------


def test_a_token_is_long_random_and_stored_only_as_a_hash():
    a, b = auth.new_token(), auth.new_token()
    assert a != b and len(a) >= 40
    assert auth.token_hash(a) == auth.token_hash(a)
    assert auth.token_hash(a) != a


# --- secrets --------------------------------------------------------------------------


def test_an_env_secret_reads_a_jobconsole_variable(monkeypatch):
    monkeypatch.setenv("JOBCONSOLE_TARGET_EXAMPLE", PLANTED)
    assert secret_refs.resolve("env:JOBCONSOLE_TARGET_EXAMPLE") == PLANTED


def test_an_env_secret_outside_the_jobconsole_prefix_is_refused(monkeypatch):
    monkeypatch.setenv("HOME_SECRET", PLANTED)
    with pytest.raises(secret_refs.SecretError) as e:
        secret_refs.resolve("env:HOME_SECRET")
    assert "JOBCONSOLE_" in str(e.value)


def test_a_file_secret_reads_the_file_and_strips_the_newline(tmp_path):
    path = tmp_path / "target-url"
    path.write_text(PLANTED + "\n")
    assert secret_refs.resolve(f"file:{path}") == PLANTED


def test_a_relative_file_secret_is_refused():
    with pytest.raises(secret_refs.SecretError):
        secret_refs.resolve("file:target-url")


@pytest.mark.parametrize(
    "ref", ["env:JOBCONSOLE_MISSING_X", "vault:x", PLANTED, "file:/nonexistent/x"]
)
def test_an_unusable_secret_ref_says_why_without_echoing_a_value(ref, monkeypatch):
    monkeypatch.delenv("JOBCONSOLE_MISSING_X", raising=False)
    with pytest.raises(secret_refs.SecretError) as e:
        secret_refs.resolve(ref)
    assert "example-password" not in str(e.value)


def test_a_ref_that_is_itself_a_connection_string_is_refused_at_registration():
    with pytest.raises(secret_refs.SecretError) as e:
        secret_refs.check_ref(PLANTED)
    assert "example-password" not in str(e.value)
    secret_refs.check_ref("env:JOBCONSOLE_TARGET_EXAMPLE")
    secret_refs.check_ref("file:/run/secrets/target-url")
