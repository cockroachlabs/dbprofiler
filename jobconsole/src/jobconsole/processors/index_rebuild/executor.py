"""Index-rebuild executor: the steps of one table task.

A table task rebuilds the table's indexes one after another. Its steps are named
"<n>:<step>" for the n-th index (from 1), with "stats_off" before them and
"stats_restore" after them when the plan turns the table's automatic statistics off:

    stats_off, 1:check, 1:create_copy, ... 1:drop_old, 2:check, ... stats_restore

Rebuilding one index is six steps, each its own function and each safe to run again:

1. check        the index is as planned, nothing else is changing the table, disk is free
2. create_copy  CREATE INDEX <name>__rb with the same definition and visibility
3. verify       the copy matches the planned definition
4. hide_old     the original goes NOT VISIBLE, then one health window
5. swap         <name> -> <name>__rb_old and <name>__rb -> <name>, in one transaction
6. drop_old     DROP INDEX <name>__rb_old. If that is refused (a unique index declared
                in CREATE TABLE, or one a foreign key points at), DROP INDEX ... CASCADE
                in a transaction that commits only if every foreign key on the table
                survived and now resolves to the copy; otherwise leave it hidden for a
                person

Every step begins by reading where the task stands from the catalog (observe()), and
does nothing if its change already happened. What tells the phases apart is the
original index's ID, recorded in the plan: the copy always gets a new one. So a crash
at any point, followed by running every step again from the start, finishes the job
and never builds a second copy.

Each step opens its own connection through the `connect` callable and closes it when
the step ends, so the swap's session setting never leaks into other work.
"""

from __future__ import annotations

import enum
import random
import threading
import time
from collections.abc import Callable, Mapping, Sequence
from dataclasses import dataclass, replace
from typing import Any

import psycopg

from jobconsole import sql
from jobconsole.processors.base import RestoreIncomplete, StepError, StepResult
from jobconsole.processors.index_rebuild.planner import AUTO_STATS_OPTION, KIND

REBUILD_STEPS = ("check", "create_copy", "verify", "hide_old", "swap", "drop_old")
STATS_OFF = "stats_off"
STATS_RESTORE = "stats_restore"
# Job states after which a job will not change again.
FINISHED_JOB_STATES = ("succeeded", "failed", "canceled", "revert-failed")
SWAP_ATTEMPTS = 8


class Phase(enum.Enum):
    ORIGINAL = "original"  # the original index, no copy yet
    BUILDING = "building"  # the copy's schema change is in flight
    COPIED = "copied"  # the copy is public beside the original
    SWAPPED = "swapped"  # the copy has the name; the original is <name>__rb_old
    DONE = "done"  # only the copy remains, under the original name


@dataclass(frozen=True)
class IndexRow:
    index_id: int
    name: str
    visibility: float
    create_statement: str


@dataclass(frozen=True)
class Observed:
    phase: Phase
    original: IndexRow | None  # the index with the planned ID, under whatever name
    current: IndexRow | None  # the copy: <name>__rb before the swap, <name> after
    other_changes: tuple[str, ...]  # schema changes on the table that are not ours


def step_name(n: int, step: str) -> str:
    """The name of a rebuild step of the n-th index of a table task (from 1)."""
    return f"{n}:{step}"


def parse_step(step: str) -> tuple[int | None, str]:
    """(index number, rebuild step) for "<n>:<step>"; (None, step) for a table step."""
    number, sep, name = step.partition(":")
    if not sep:
        return None, step
    if not number.isdigit():
        raise ValueError(f"not a step name: {step!r}")
    return int(number), name


def index_view(spec: Mapping[str, Any], n: int) -> dict[str, Any]:
    """What the rebuild steps of the n-th index read: the table's fields, plus that
    index, its copy name and its old name."""
    table = {k: v for k, v in spec.items() if k not in ("indexes", "auto_stats", "sizing")}
    entry = spec["indexes"][n - 1]
    return table | {
        "index": entry["index"],
        "copy_name": entry["copy_name"],
        "old_name": entry["old_name"],
    }


def _index_rows(rows: Sequence[Sequence[Any]]) -> list[IndexRow]:
    return [
        IndexRow(index_id=int(r[0]), name=r[1], visibility=float(r[3]), create_statement=r[4])
        for r in rows
        if r[2] != "primary"
    ]


def observe_rows(
    spec: Mapping[str, Any],
    index_rows: Sequence[Sequence[Any]],
    change_rows: Sequence[Sequence[Any]],
) -> Observed:
    """Where a rebuild stands, from table_indexes and schema_changes rows."""
    name = spec["index"]["name"]
    copy, old = spec["copy_name"], spec["old_name"]
    rows = _index_rows(index_rows)
    by_name = {r.name: r for r in rows}
    original = next((r for r in rows if r.index_id == spec["index"]["index_id"]), None)

    ours = [c for c in change_rows if c[1] == copy]
    others = tuple(
        f"{c[0].lower()} {c[1]} ({c[2].lower()}, {c[3].lower()})"
        for c in change_rows
        # A build also adds a temporary index with a placeholder name; it is ours only
        # while our copy is the one building.
        if c[1] != copy and not (ours and str(c[1]).startswith("crdb_internal_index_"))
    )
    table = spec["table"]

    if original is None:
        current = by_name.get(name)
        if current is None:
            raise StepError(f"index {name} on {table} no longer exists")
        return Observed(Phase.DONE, None, current, others)
    if original.name == name:
        if copy in by_name:
            return Observed(Phase.COPIED, original, by_name[copy], others)
        if ours:
            return Observed(Phase.BUILDING, original, None, others)
        return Observed(Phase.ORIGINAL, original, None, others)
    if original.name == old:
        current = by_name.get(name)
        if current is None:
            raise StepError(f"{old} on {table} exists but nothing carries the name {name}")
        return Observed(Phase.SWAPPED, original, current, others)
    raise StepError(f"index {name} on {table} was renamed to {original.name} outside the console")


def _option(options: str, key: str) -> str | None:
    for item in (options or "").split(","):
        k, _, v = item.partition("=")
        if k.strip() == key:
            return v.strip().lower()
    return None


class IndexRebuildExecutor:
    kind = KIND

    def __init__(
        self,
        connect: Callable[[], psycopg.Connection],
        *,
        disk_free_floor: float = 0.20,
    ) -> None:
        self._connect = connect
        self.disk_free_floor = disk_free_floor

    # --- the protocol ----------------------------------------------------------------

    def steps(self, spec: Mapping[str, Any]) -> tuple[str, ...]:
        rebuilds = tuple(
            step_name(n, step) for n in range(1, len(spec["indexes"]) + 1) for step in REBUILD_STEPS
        )
        if spec["auto_stats"]["turn_off"]:
            return (STATS_OFF, *rebuilds, STATS_RESTORE)
        return rebuilds

    def run_step(self, spec: Mapping[str, Any], step: str) -> StepResult:
        if step not in self.steps(spec):
            raise ValueError(f"{spec['table']} has no step {step!r}")
        n, name = parse_step(step)
        with self._connect() as conn:
            self._check_database(conn, spec)
            if n is None:
                return getattr(self, f"_{name}")(conn, spec)
            view = index_view(spec, n)
            result: StepResult = getattr(self, f"_{name}")(conn, view)
            last = n == len(spec["indexes"])
            return replace(
                result,
                note=f"{sql.display_ident(view['index']['name'])}: {result.note}",
                # Past the table's last build, the rest is light: give back the slot.
                release_slot=result.hold_for_health_window and last,
            )

    def running_jobs(self, spec: Mapping[str, Any]) -> tuple[int, ...]:
        """IDs of the unfinished schema-change jobs building any of the table's copies."""
        with self._connect() as conn:
            found: list[int] = []
            for n in range(1, len(spec["indexes"]) + 1):
                found += self._copy_jobs(conn, index_view(spec, n), unfinished_only=True)
            return tuple(dict.fromkeys(found))

    def restore(self, spec: Mapping[str, Any]) -> list[str]:
        """Undo what changes behaviour, for stop, cancel and failure: make every hidden
        original visible again, then put the table's statistics setting back if this
        task turned it off. Carries on past a failure, then raises RestoreIncomplete
        naming what is left. Returns what it did."""
        done: list[str] = []
        left: list[str] = []
        with self._connect() as conn:
            self._check_database(conn, spec)
            for n in range(1, len(spec["indexes"]) + 1):
                view = index_view(spec, n)
                try:
                    done += self._restore_visibility(conn, view)
                except Exception:  # noqa: BLE001 - try the rest, then report
                    left.append(f"visibility of {sql.display_ident(view['index']['name'])}")
            if spec["auto_stats"]["turn_off"]:
                try:
                    result = self._stats_restore(conn, spec)
                except Exception:  # noqa: BLE001 - reported below
                    left.append("auto stats")
                else:
                    if result.note.startswith("restored"):
                        done.append(result.note)
        if left:
            raise RestoreIncomplete(left, done)
        return done

    # --- helpers ---------------------------------------------------------------------

    @staticmethod
    def _table(spec: Mapping[str, Any]) -> sql.TableName:
        return (spec["database"], spec["schema"], spec["table_name"])

    @staticmethod
    def _check_database(conn: psycopg.Connection, spec: Mapping[str, Any]) -> None:
        current = conn.execute(sql.SQL_CURRENT_DATABASE).fetchone()[0]
        if current != spec["database"]:
            raise StepError(
                f"connected to database {current}, but the task is for {spec['database']}"
            )

    def _observe(self, conn: psycopg.Connection, spec: Mapping[str, Any]) -> Observed:
        table_id = spec["table_id"]
        indexes = conn.execute(sql.SQL_EXEC_TABLE_INDEXES, (table_id,)).fetchall()
        changes = conn.execute(sql.SQL_EXEC_SCHEMA_CHANGES, (table_id,)).fetchall()
        return observe_rows(spec, indexes, changes)

    def _copy_jobs(
        self, conn: psycopg.Connection, spec: Mapping[str, Any], *, unfinished_only: bool
    ) -> tuple[int, ...]:
        copy = sql.display_ident(spec["copy_name"])
        # Descriptions name the table fully qualified, as the planner displays it.
        marker = f"INDEX {copy} ON {spec['table']} "
        found = []
        for job_id, description, status in conn.execute(sql.SQL_EXEC_INDEX_JOBS, (copy,)):
            if marker not in description + " ":
                continue
            if unfinished_only and status in FINISHED_JOB_STATES:
                continue
            found.append(int(job_id))
        return tuple(found)

    def _not_yet(self, observed: Observed, step: str) -> StepResult:
        if observed.phase is Phase.BUILDING:
            return StepResult(done=False, note=f"{step}: waiting for the copy to finish building")
        raise StepError(f"{step}: the copy does not exist; create_copy has not finished")

    def _planned(self, spec: Mapping[str, Any]) -> sql.IndexDefinition:
        return sql.parse_create_index(spec["index"]["create_statement"])

    # --- step 1: check ---------------------------------------------------------------

    def _check(self, conn: psycopg.Connection, spec: Mapping[str, Any]) -> StepResult:
        observed = self._observe(conn, spec)
        if observed.phase is not Phase.ORIGINAL:
            return StepResult(done=True, note=f"check: already past ({observed.phase.value})")
        if observed.original is None:  # not reachable in this phase
            raise StepError("the original index is missing")
        live = sql.parse_create_index(observed.original.create_statement)
        planned = self._planned(spec)
        if live.name != planned.name or not live.same_shape(planned):
            raise StepError(
                f"check: the definition of {planned.name} changed since the plan: "
                f"{observed.original.create_statement}"
            )
        if observed.other_changes:
            return StepResult(
                done=False,
                note="check: waiting for another schema change on the table: "
                + "; ".join(observed.other_changes),
            )
        low = []
        for node_id, store_id, capacity, available in conn.execute(sql.SQL_EXEC_STORE_SPACE):
            if capacity and available / capacity < self.disk_free_floor:
                low.append(f"store {store_id} on node {node_id} at {available / capacity:.0%} free")
        if low:
            return StepResult(
                done=False,
                note=f"check: waiting for disk above the {self.disk_free_floor:.0%} floor: "
                + "; ".join(low),
            )
        return StepResult(done=True, note="check: index as planned, table quiet, disk free")

    # --- step 2: create the copy -----------------------------------------------------

    def _create_copy(self, conn: psycopg.Connection, spec: Mapping[str, Any]) -> StepResult:
        observed = self._observe(conn, spec)
        if observed.phase is Phase.BUILDING:
            return StepResult(
                done=False,
                note="create_copy: the copy is already building",
                job_ids=self._copy_jobs(conn, spec, unfinished_only=True),
            )
        if observed.phase is not Phase.ORIGINAL:
            return StepResult(done=True, note=f"create_copy: already done ({observed.phase.value})")
        statement = sql.create_index_copy(
            self._planned(spec), database=spec["database"], copy_name=spec["copy_name"]
        )
        # Waits until the schema-change job finishes. The job survives this session:
        # if the console dies here, the next run finds it building and waits on it.
        conn.execute(statement)
        jobs = self._copy_jobs(conn, spec, unfinished_only=False)
        return StepResult(done=True, note="create_copy: built", job_ids=jobs[:1])

    # --- step 3: verify --------------------------------------------------------------

    def _verify(self, conn: psycopg.Connection, spec: Mapping[str, Any]) -> StepResult:
        observed = self._observe(conn, spec)
        if observed.phase in (Phase.ORIGINAL, Phase.BUILDING):
            return self._not_yet(observed, "verify")
        if observed.current is None:  # not reachable in this phase
            raise StepError("the copy is missing")
        copy = sql.parse_create_index(observed.current.create_statement)
        planned = self._planned(spec)
        if not copy.same_shape(planned) or (
            observed.current.visibility != float(spec["index"]["visibility"])
        ):
            raise StepError(
                f"verify: {observed.current.name} differs from the planned definition: "
                f"{observed.current.create_statement}"
            )
        return StepResult(done=True, note=f"verify: {observed.current.name} matches the plan")

    # --- step 4: hide the old index --------------------------------------------------

    def _hide_old(self, conn: psycopg.Connection, spec: Mapping[str, Any]) -> StepResult:
        observed = self._observe(conn, spec)
        if observed.phase in (Phase.ORIGINAL, Phase.BUILDING):
            return self._not_yet(observed, "hide_old")
        if observed.phase is not Phase.COPIED:
            return StepResult(done=True, note=f"hide_old: already past ({observed.phase.value})")
        if float(spec["index"]["visibility"]) == 0.0:
            return StepResult(done=True, note="hide_old: the index was never visible")
        if observed.original is None:  # not reachable in this phase
            raise StepError("the original index is missing")
        if observed.original.visibility != 0.0:
            conn.execute(sql.alter_index_visibility(self._table(spec), spec["index"]["name"], 0.0))
        # Hold one window even when re-run after a crash: the first hold may not have
        # finished, and holding twice costs only time.
        return StepResult(
            done=True, note="hide_old: original not visible", hold_for_health_window=True
        )

    # --- step 5: swap ----------------------------------------------------------------

    def _swap(self, conn: psycopg.Connection, spec: Mapping[str, Any]) -> StepResult:
        observed = self._observe(conn, spec)
        hinted = bool(spec["index"].get("hinted_by_app"))
        if observed.phase in (Phase.ORIGINAL, Phase.BUILDING):
            return self._not_yet(observed, "swap")
        if observed.phase is Phase.COPIED:
            with self._connect() as session:
                swap_names(
                    session,
                    self._table(spec),
                    spec["index"]["name"],
                    copy=spec["copy_name"],
                    old=spec["old_name"],
                )
            note = "swap: names swapped in one transaction"
        else:
            note = f"swap: already done ({observed.phase.value})"
        # Hints ignore NOT VISIBLE, so a hinted index keeps its old copy through one
        # healthy window after the swap, in case the new one must be swapped back.
        return StepResult(done=True, note=note, hold_for_health_window=hinted)

    # --- step 6: drop the old index --------------------------------------------------

    def _drop_old(self, conn: psycopg.Connection, spec: Mapping[str, Any]) -> StepResult:
        observed = self._observe(conn, spec)
        if observed.phase is Phase.DONE:
            return StepResult(done=True, note="drop_old: already done")
        if observed.phase is not Phase.SWAPPED:
            raise StepError(f"drop_old: the swap has not happened ({observed.phase.value})")
        old = spec["old_name"]
        try:
            conn.execute(sql.drop_index(self._table(spec), old))
        except psycopg.errors.DependentObjectsStillExist as e:
            refused = (str(e).splitlines() or ["in use"])[0]
        else:
            return StepResult(done=True, note=f"drop_old: dropped {old}")
        # A unique index declared in CREATE TABLE, or one a foreign key points at, can
        # only go with CASCADE. The copy is in place, so the keys can move to it.
        with self._connect() as session:
            outcome = drop_keeping_foreign_keys(
                session,
                self._table(spec),
                old,
                table_id=spec["table_id"],
                index_id=spec["index"]["index_id"],
            )
        if outcome.dropped:
            moved = len(outcome.moved)
            keys = f"; {moved} foreign key{'' if moved == 1 else 's'} moved to the copy"
            return StepResult(
                done=True, note=f"drop_old: dropped {old}, CASCADE needed ({refused}){keys}"
            )
        why = (
            f"a CASCADE would also drop {', '.join(outcome.blocked_by)}"
            if outcome.blocked_by
            else f"a CASCADE would lose foreign key {', '.join(outcome.lost)}"
        )
        return StepResult(
            done=True,
            note=f"drop_old: {old} is still in use ({refused}); {why}; left not visible",
            manual_action=(
                f"{old} on {spec['table']} is not visible and still in use ({refused}), and "
                f"{why}, so it was not dropped. Check what depends on it, then drop it by hand."
            ),
        )

    # --- restore on stop -------------------------------------------------------------

    def _restore_visibility(self, conn: psycopg.Connection, spec: Mapping[str, Any]) -> list[str]:
        """Give the original index (found by its planned ID, under whatever name) its
        planned visibility. An original that is gone needs nothing: dropped since the
        plan, or already replaced by its copy."""
        rows = _index_rows(conn.execute(sql.SQL_EXEC_TABLE_INDEXES, (spec["table_id"],)).fetchall())
        original = next((r for r in rows if r.index_id == spec["index"]["index_id"]), None)
        wanted = float(spec["index"]["visibility"])
        if original is None or original.visibility == wanted:
            return []
        conn.execute(sql.alter_index_visibility(self._table(spec), original.name, wanted))
        return [f"restored visibility {wanted:.2f} on {original.name}"]

    # --- automatic statistics ------------------------------------------------------------

    def _table_option(self, conn: psycopg.Connection, spec: Mapping[str, Any]) -> str | None:
        row = conn.execute(sql.SQL_EXEC_TABLE_OPTIONS, (spec["table_id"],)).fetchone()
        return _option(row[0] if row else "", AUTO_STATS_OPTION)

    def _stats_off(self, conn: psycopg.Connection, spec: Mapping[str, Any]) -> StepResult:
        if self._table_option(conn, spec) == "false":
            return StepResult(done=True, note="stats_off: already off")
        conn.execute(sql.set_table_auto_stats(self._table(spec), False))
        return StepResult(done=True, note="stats_off: automatic statistics off for the table")

    def _stats_restore(self, conn: psycopg.Connection, spec: Mapping[str, Any]) -> StepResult:
        target = spec["auto_stats"]["restore"]
        current = self._table_option(conn, spec)
        if (target == "reset" and current is None) or current == target:
            return StepResult(done=True, note="stats_restore: already as it was")
        if target == "reset":
            conn.execute(sql.reset_table_auto_stats(self._table(spec)))
        elif target in ("true", "false"):
            conn.execute(sql.set_table_auto_stats(self._table(spec), target == "true"))
        else:
            raise StepError(f"stats_restore: unknown original form {target!r}")
        return StepResult(done=True, note=f"restored {AUTO_STATS_OPTION} ({target})")


@dataclass(frozen=True)
class CascadeOutcome:
    dropped: bool
    moved: tuple[str, ...] = ()  # foreign keys now served by another index
    lost: tuple[str, ...] = ()  # foreign keys the CASCADE would have dropped or stranded
    blocked_by: tuple[str, ...] = ()  # views and functions naming the index


def _fk_rows(session: psycopg.Connection, table_id: int) -> dict[tuple[int, str], tuple[int, str]]:
    """(referencing table id, constraint) -> (index id it resolves to, display name)."""
    found = {}
    for ref_id, constraint, index_id, db, schema, name in session.execute(
        sql.SQL_EXEC_INBOUND_FKS, (table_id,)
    ):
        where = ".".join(sql.display_ident(p) for p in (db, schema, name)) if name else str(ref_id)
        found[(int(ref_id), constraint)] = (
            int(index_id),
            f"{where}.{sql.display_ident(constraint)}",
        )
    return found


def drop_keeping_foreign_keys(
    session: psycopg.Connection, table: sql.TableName, index: str, *, table_id: int, index_id: int
) -> CascadeOutcome:
    """DROP INDEX ... CASCADE, committed only if it loses nothing.

    In one transaction: refuse if a view or function names the index (CASCADE would drop
    it); list the foreign keys pointing at the table; drop with CASCADE; list them again.
    The second read already sees the drop. Every key must still be there and must no
    longer resolve to the dropped index, or the transaction is rolled back and nothing
    changes. CockroachDB keeps a key and moves it to another unique index on the same
    columns when there is one, which the rebuilt copy is.

    `session` must be an autocommit connection used for nothing else, as for swap_names().
    Retries serialization failures, which a busy cluster gives at COMMIT.
    """
    session.execute(sql.SQL_SWAP_SESSION_SETUP)
    for attempt in range(SWAP_ATTEMPTS):
        # The checks read catalog tables that span every descriptor, so two of these
        # transactions at once invalidate each other. Run one at a time in this process.
        with _CASCADE_LOCK:
            session.execute(sql.SQL_BEGIN_SERIALIZABLE)
            try:
                return _drop_keeping_foreign_keys_once(
                    session, table, index, table_id=table_id, index_id=index_id
                )
            except psycopg.errors.SerializationFailure:
                _rollback(session)
                if attempt == SWAP_ATTEMPTS - 1:
                    raise
            except BaseException:
                _rollback(session)
                raise
        time.sleep(_retry_delay(attempt))
    raise AssertionError("unreachable")  # pragma: no cover


def _drop_keeping_foreign_keys_once(
    session: psycopg.Connection, table: sql.TableName, index: str, *, table_id: int, index_id: int
) -> CascadeOutcome:
    """One attempt, inside the transaction drop_keeping_foreign_keys() opened."""
    dependents = session.execute(sql.SQL_EXEC_INDEX_DEPENDENTS, (table_id, index_id)).fetchall()
    if dependents:
        unnamed = [r[0] for r in dependents if r[3] is None]
        functions = {
            r[0]: r[1:]
            for r in (session.execute(sql.SQL_FUNCTION_NAMES) if unnamed else ())
            if r[0] in unnamed
        }
        session.execute(sql.SQL_ROLLBACK)
        named = [
            (dep_id, *(functions.get(dep_id, (db, schema, name))))
            if name is None
            else (dep_id, db, schema, name)
            for dep_id, db, schema, name in dependents
        ]
        return CascadeOutcome(
            dropped=False,
            blocked_by=tuple(
                ".".join(sql.display_ident(p) for p in (db, schema, name))
                if name
                else f"view or function {dep_id}"
                for dep_id, db, schema, name in named
            ),
        )
    before = _fk_rows(session, table_id)
    session.execute(sql.drop_index_cascade(table, index))
    after = _fk_rows(session, table_id)
    lost = tuple(
        shown for key, (_, shown) in before.items() if key not in after or after[key][0] == index_id
    )
    if lost:
        session.execute(sql.SQL_ROLLBACK)
        return CascadeOutcome(dropped=False, lost=lost)
    session.execute(sql.SQL_COMMIT)
    return CascadeOutcome(
        dropped=True,
        moved=tuple(shown for key, (i, shown) in before.items() if i == index_id),
    )


_CASCADE_LOCK = threading.Lock()


def _retry_delay(attempt: int) -> float:
    """Seconds before retrying a serialization failure: exponential up to 5 s, with
    jitter so that tasks that conflicted once do not collide again in step. Eight
    attempts span about 20 s, long enough for a burst of concurrent DDL to pass."""
    return min(0.2 * 2**attempt, 5.0) * random.uniform(0.5, 1.5)  # noqa: S311 - jitter, not security


def _rollback(session: psycopg.Connection) -> None:
    """End the session's transaction if one is still open. A failed COMMIT has already
    ended it, and with autocommit_before_ddl off CockroachDB answers a ROLLBACK then with
    NoActiveSqlTransaction, which would hide the error that matters."""
    if session.info.transaction_status != psycopg.pq.TransactionStatus.IDLE:
        session.execute(sql.SQL_ROLLBACK)


def swap_names(
    session: psycopg.Connection, table: sql.TableName, name: str, *, copy: str, old: str
) -> None:
    """Rename name -> old and copy -> name in one serializable transaction.

    `session` must be an autocommit connection used for nothing else: the swap turns
    off autocommit_before_ddl for the whole session, so the two renames commit
    together. Retries serialization failures.
    """
    session.execute(sql.SQL_SWAP_SESSION_SETUP)
    for attempt in range(SWAP_ATTEMPTS):
        session.execute(sql.SQL_BEGIN_SERIALIZABLE)
        try:
            session.execute(sql.rename_index(table, name, old))
            session.execute(sql.rename_index(table, copy, name))
            session.execute(sql.SQL_COMMIT)
            return
        except psycopg.errors.SerializationFailure:
            _rollback(session)
            if attempt == SWAP_ATTEMPTS - 1:
                raise
            time.sleep(_retry_delay(attempt))
        except BaseException:
            _rollback(session)
            raise
