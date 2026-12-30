"""Where a cluster's connection string is kept.

The control database stores only a reference, never the string. v1 understands two:

- env:JOBCONSOLE_<NAME>  an environment variable of the console's process. Only names
                         under JOBCONSOLE_ are read, so a reference cannot point at an
                         unrelated secret of the host.
- file:/absolute/path    a file holding the string, such as a mounted container secret.

Errors name the reference, never a value.
"""

from __future__ import annotations

import os
from pathlib import Path

ENV_PREFIX = "JOBCONSOLE_"


class SecretError(ValueError):
    """A reference that cannot be used. The message never contains a secret."""


def check_ref(ref: str) -> None:
    """Refuse anything but a well-formed reference, before it is stored."""
    kind, _, name = ref.partition(":")
    if kind == "env":
        if not name.startswith(ENV_PREFIX) or not name.replace("_", "").isalnum():
            raise SecretError(f"an env: reference must name a variable starting {ENV_PREFIX}")
        return
    if kind == "file":
        if not Path(name).is_absolute():
            raise SecretError("a file: reference must be an absolute path")
        return
    # Never echo it: it may be the connection string itself.
    raise SecretError(
        "a secret reference is env:JOBCONSOLE_<NAME> or file:/absolute/path; "
        "never the connection string itself"
    )


def resolve(ref: str) -> str:
    check_ref(ref)
    kind, _, name = ref.partition(":")
    if kind == "env":
        value = os.environ.get(name)
        if not value:
            raise SecretError(f"environment variable {name} is not set")
        return value
    try:
        value = Path(name).read_text().strip()
    except OSError as e:
        raise SecretError(f"secret file {name} cannot be read ({type(e).__name__})") from None
    if not value:
        raise SecretError(f"secret file {name} is empty")
    return value
