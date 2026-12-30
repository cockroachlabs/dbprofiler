"""Local users, their roles, and sign-in tokens. v1 has local users only; SSO is later.

Roles, from least to most: viewers watch; operators pause, resume and hold work and
approve gates; admins also register clusters, run preflight, create and approve runs,
cancel work and manage users.

Passwords are kept as scrypt hashes. A sign-in token is random, handed to the client
once, and stored only as its SHA-256, so the control database never holds a usable one.
"""

from __future__ import annotations

import base64
import hashlib
import hmac
import secrets

ROLES = ("viewer", "operator", "admin")

# The least role each action needs.
ACTIONS = {
    "view": "viewer",
    "pause": "operator",
    "approve_gate": "operator",
    "cancel": "admin",
    "create_run": "admin",
    "approve_plan": "admin",
    "change_thresholds": "admin",
    "manage_clusters": "admin",
    "manage_users": "admin",
}

MIN_PASSWORD_LENGTH = 12
_SCRYPT = {"n": 2**14, "r": 8, "p": 1}


def check_role(role: str) -> None:
    if role not in ROLES:
        raise ValueError(f"unknown role {role!r}; expected one of {ROLES}")


def allowed(role: str, action: str) -> bool:
    need = ACTIONS.get(action)
    if need is None or role not in ROLES:
        return False
    return ROLES.index(role) >= ROLES.index(need)


def _b64(raw: bytes) -> str:
    return base64.b64encode(raw).decode("ascii")


def hash_password(password: str) -> str:
    if len(password) < MIN_PASSWORD_LENGTH:
        raise ValueError(f"a password needs at least {MIN_PASSWORD_LENGTH} characters")
    salt = secrets.token_bytes(16)
    digest = hashlib.scrypt(password.encode(), salt=salt, **_SCRYPT)
    return f"scrypt${_SCRYPT['n']}${_SCRYPT['r']}${_SCRYPT['p']}${_b64(salt)}${_b64(digest)}"


def verify_password(password: str, stored: str) -> bool:
    try:
        scheme, n, r, p, salt, digest = stored.split("$")
        if scheme != "scrypt":
            return False
        expected = base64.b64decode(digest)
        got = hashlib.scrypt(
            password.encode(), salt=base64.b64decode(salt), n=int(n), r=int(r), p=int(p)
        )
    except (ValueError, TypeError):
        return False
    return hmac.compare_digest(got, expected)


def new_token() -> str:
    return secrets.token_urlsafe(32)


def token_hash(token: str) -> str:
    return hashlib.sha256(token.encode()).hexdigest()
