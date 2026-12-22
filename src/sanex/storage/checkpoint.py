"""Translate live runs and account-specific quota state to one SQLite checkpoint."""

import json
import logging
import time
from sqlite3 import Connection
from uuid import uuid4

from pydantic import TypeAdapter, ValidationError
from sanelib.protocol import (
    ActivityRecord,
    ApplicationSnapshot,
    EnforcementFailure,
    RecoveryNotice,
    RunSnapshot,
    SessionSnapshot,
)

from ..exceptions import ActivityStorageError, RuntimeStateError
from ..model.state import RuntimeState, parse_runtime_state
from .database import CorruptDatabase

_RECORD = TypeAdapter(ActivityRecord)
logger = logging.getLogger(__name__)
_HISTORY = {"segments", "revision", "started", "observed_at", "duration"}
_EXCLUDE = {
    "pending": True,
    "sess_runs": {"__all__": _HISTORY},
    "prc_runs": {"__all__": _HISTORY | {"session_ident", "application", "exe", "prc_name", "observed_via"}},
}

def read_record(payload: str | bytes) -> ActivityRecord:
    """Validate stored bytes before sending a record to the authenticated server."""
    try:
        return _RECORD.validate_json(payload)

    except ValidationError as error:
        raise CorruptDatabase("Invalid activity record") from error

def read_delivery(ident: str, payload: bytes, revision: int | None, finished: int | None) -> ActivityRecord:
    """Reject valid JSON stored under the wrong key or in the wrong queue."""
    record = read_record(payload)

    if f"{record.ident}" != ident:
        raise CorruptDatabase("Unexpected delivery key")

    if revision is None:

        if not isinstance(record, EnforcementFailure | RecoveryNotice):
            raise CorruptDatabase("Unexpected issue record")

    elif (
        not isinstance(record, SessionSnapshot | ApplicationSnapshot)
        or (record.finished is not None) != finished or record.revision != revision
    ):
        raise CorruptDatabase("Unexpected activity record")

    return record

def isolate_deliveries(connection: Connection, uid: int, damaged: list[tuple[str, str]]) -> None:
    """Keep damaged rows for diagnosis without letting them roll back healthy quotas."""

    for table, ident in damaged:
        connection.execute(f"UPDATE {table} SET delivery='blocked' WHERE uid=? AND ident=?", (uid, ident))

    write_issue(connection, uid, RecoveryNotice(ident=uuid4(), reason="corrupt", timestamp=int(time.time())))
    logger.error("Isolated %d damaged activity record(s) for UID %d", len(damaged), uid)

def load_checkpoint(connection: Connection, uid: int) -> RuntimeState | None:
    """Restore histories from the same rows that are sent to Sanea."""
    # Validate text ourselves: SQLite's automatic UTF-8 conversion reports a generic I/O error.
    row = connection.execute("SELECT CAST(payload AS BLOB) FROM account_state WHERE uid=?", (uid,)).fetchone()

    if row is None:
        return None

    snapshots = {}
    rows = connection.execute(
        "SELECT ident,revision,CAST(payload AS BLOB) FROM activity WHERE uid=? AND finished=0", (uid,),
    )

    for ident, revision, payload in rows:
        snapshot = read_record(payload)

        if f"{snapshot.ident}" != ident or snapshot.revision != revision:
            raise CorruptDatabase("Unexpected active record key")

        snapshots[ident] = snapshot

    try:
        values = json.loads(row[0].decode("utf-8"))

        for group, expected in (("sess_runs", SessionSnapshot), ("prc_runs", ApplicationSnapshot)):

            for run in values[group]:
                snapshot = snapshots.pop(run["run_ident"])

                if not isinstance(snapshot, expected) or snapshot.finished is not None:
                    raise CorruptDatabase("Unexpected activity kind")

                run.update(snapshot.model_dump(mode="json", exclude={"ident", "kind", "finished", "actor"}))
                run["duration"] = sum(end - start for start, end in snapshot.segments)

        if snapshots:
            raise CorruptDatabase("Unreferenced active runs")

        return parse_runtime_state(json.dumps(values))

    except (ValueError, KeyError, TypeError, RuntimeStateError) as error:
        raise CorruptDatabase("Invalid runtime checkpoint") from error

def write_run(connection: Connection, uid: int, record: RunSnapshot, *, reportable: bool = True) -> None:
    """Keep acknowledged runs local until they advance, and blocked runs isolated."""
    ident = f"{record.ident}"
    delivery = "pending" if reportable else "local"
    payload = record.model_dump_json(exclude_none=True)

    if record.finished is None:
        # Updating indexed columns rewrites their WAL pages even when the values
        # stay the same. Most observations only advance an existing run.
        updated = connection.execute("""
            UPDATE activity SET revision=?, payload=?
            WHERE uid=? AND ident=? AND revision<? AND finished=0 AND delivery IN (?, 'blocked')
        """, (record.revision, payload, uid, ident, record.revision, delivery))

        if updated.rowcount:
            return

    connection.execute("""
        INSERT INTO activity(uid,ident,revision,finished,delivery,payload) VALUES(?,?,?,?,?,?)
        ON CONFLICT(uid,ident) DO UPDATE SET
            revision=excluded.revision, finished=excluded.finished, payload=excluded.payload,
            delivery=CASE WHEN activity.delivery='blocked' THEN 'blocked' ELSE excluded.delivery END
        WHERE activity.revision < excluded.revision
    """, (uid, ident, record.revision, record.finished is not None, delivery, payload))

def write_issue(connection: Connection, uid: int, record: EnforcementFailure | RecoveryNotice) -> None:
    """Queue each issue only once, including retries of the initial import."""
    connection.execute("""
        INSERT INTO enforcement_failure(uid,ident,delivery,payload) VALUES(?,?,'pending',?)
        ON CONFLICT(uid,ident) DO NOTHING
    """, (uid, f"{record.ident}", record.model_dump_json()))

def write_checkpoint(connection: Connection, uid: int, state: RuntimeState) -> None:
    """Save quota state and references without duplicating segment history."""
    connection.execute("""
        INSERT INTO account_state(uid,payload) VALUES(?,?)
        ON CONFLICT(uid) DO UPDATE SET payload=excluded.payload WHERE payload != excluded.payload
    """, (uid, state.model_dump_json(exclude=_EXCLUDE, exclude_defaults=True)))

    for record in state.pending:

        if isinstance(record, (SessionSnapshot, ApplicationSnapshot)):

            if record.finished is None:
                raise ActivityStorageError("Pending run must be finished")

            write_run(connection, uid, record)

        else:
            write_issue(connection, uid, record)

    active = dict(connection.execute("SELECT ident,revision FROM activity WHERE uid=? AND finished=0", (uid,)))

    for run in (*state.sess_runs, *state.prc_runs):
        previous = active.pop(f"{run.run_ident}", None)

        if previous is not None and run.revision < previous:
            raise ActivityStorageError("Stale run in accounting checkpoint")

        if run.revision != previous:
            write_run(connection, uid, run.build_snapshot(), reportable=run.reported)

    # A launch below the reporting threshold may vanish without any final snapshot.
    connection.executemany("DELETE FROM activity WHERE uid=? AND ident=? AND finished=0",
                           ((uid, ident) for ident in active))
