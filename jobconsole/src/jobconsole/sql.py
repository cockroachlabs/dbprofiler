"""Every SQL statement the Job Console issues, as a named constant.

A reviewer who wants to know what this tool can do to a cluster reads this one file.
The unit suite (tests/unit/test_safety.py) fails if a statement appears anywhere else
under src/jobconsole/, and audits each constant here with jobconsole.safety.

Values are always bound parameters (%s). Identifiers that cannot be parameters, such
as table and index names, go through quote_ident() and nothing else.
"""

from __future__ import annotations


def quote_ident(name: str) -> str:
    """Quote one SQL identifier: wrap it in double quotes and double any inside it."""
    if not name:
        raise ValueError("an identifier cannot be empty")
    if "\x00" in name:
        raise ValueError("an identifier cannot contain a NUL byte")
    return '"' + name.replace('"', '""') + '"'


# --- Jobs the console started ---------------------------------------------------------
# Only ever called with a job ID the console recorded when it started the job. Jobs
# the console did not start are observed and never controlled.

SQL_PAUSE_OWN_JOB = "PAUSE JOB %s"
SQL_RESUME_OWN_JOB = "RESUME JOB %s"
SQL_CANCEL_OWN_JOB = "CANCEL JOB %s"
