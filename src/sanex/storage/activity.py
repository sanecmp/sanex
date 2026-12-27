"""Atomic accounting checkpoints, pending deliveries and revision-aware acknowledgements."""

import asyncio
import fcntl
import os
import time
from collections.abc import Iterable, Iterator, Mapping
from contextlib import contextmanager
from dataclasses import dataclass, field
from pathlib import Path
from typing import Literal, Self
from uuid import UUID, uuid4

from sanelib.protocol import ActivityRecord, ApplicationSnapshot, RecoveryNotice, RunSnapshot, SessionSnapshot

from ..exceptions import ActivityStorageError, StorageError
from ..model.state import ProcessRun, RuntimeState
from .backup import backup_database, recover_database
from .checkpoint import (
    isolate_deliveries,
    load_checkpoint,
    read_delivery,
    read_record,
    write_checkpoint,
    write_issue,
    write_run,
)
from .database import ActivityDatabase, CorruptDatabase, handle_sqlite_errors, prepare_directory
from .paths import DEFAULT_ACCOUNTS_STATE_ROOT


@dataclass(slots=True)
class ActivityStore:
    """One local writer for all UIDs, with a durable row per run or issue."""

    database: ActivityDatabase
    _owner: int | None
    _last_backup: float = field(default_factory=time.monotonic)
    _backed_up_changes: int = 0
    _backup_lock: asyncio.Lock = field(default_factory=asyncio.Lock)

    @classmethod
    def open(cls, accounts_root: Path = DEFAULT_ACCOUNTS_STATE_ROOT, *, uids: tuple[int, ...] = ()) -> Self:
        """Prepare account data before the first observation."""
        try:
            prepare_directory(accounts_root)
            owner = os.open(accounts_root, os.O_RDONLY | os.O_DIRECTORY | os.O_CLOEXEC | os.O_NOFOLLOW)
            try:
                # SQLite serializes commits but cannot stop another daemon replaying stale quotas.
                fcntl.flock(owner, fcntl.LOCK_EX | fcntl.LOCK_NB)

                with handle_sqlite_errors():
                    return cls(recover_database(accounts_root / "activity.sqlite3", uids), owner)

            except BaseException:
                os.close(owner)
                raise

        except BlockingIOError as error:
            raise ActivityStorageError("Accounting directory already in use") from error

        except (OSError, ValueError, StorageError) as error:
            raise ActivityStorageError("Cannot prepare the accounting database") from error

    async def backup_if_due(self) -> None:
        """Publish a checked backup after five active minutes with changed data."""

        async with self._backup_lock:
            changes = self.database.connection.total_changes
            now = time.monotonic()

            if now - self._last_backup >= 300 and changes != self._backed_up_changes:
                await self._publish_backup(now, changes)

    async def seal_recovery(self) -> None:
        """A second restore must not replay observations already sent to Sanea."""
        connection = self.database.connection

        with handle_sqlite_errors():
            required, = connection.execute("SELECT backup_required FROM installation").fetchone()

        if not required:
            return

        async with self._backup_lock:
            await self._publish_backup(time.monotonic(), connection.total_changes)

            with self.database.transaction():
                connection.execute("UPDATE installation SET backup_required=0 WHERE backup_required=?", (required,))

    async def _publish_backup(self, now: float, changes: int) -> None:
        self._last_backup = now
        backup = asyncio.create_task(asyncio.to_thread(backup_database, self.database.path))
        try:
            await asyncio.shield(backup)

        except asyncio.CancelledError:
            # The worker may still publish a file. Keep the directory lock until it has stopped.
            await asyncio.gather(backup, return_exceptions=True)
            raise

        except (OSError, StorageError) as error:
            raise ActivityStorageError("Cannot create accounting backup") from error

        self._backed_up_changes = changes

    def close(self) -> None:
        """Release storage after the final checkpoint."""
        try:
            self.database.close()

        finally:

            if self._owner is not None:
                os.close(self._owner)
                self._owner = None

    def save_checkpoint(self, uid: int, state: RuntimeState) -> RuntimeState:
        """Commit accounting, final runs and failures together; retain all on failure."""

        with self.stage_checkpoints({uid: state}):
            return state

    @contextmanager
    def stage_checkpoints(self, states: Mapping[int, RuntimeState]) -> Iterator[None]:
        """Stage a whole configuration's account changes before committing any of them."""

        with self.database.transaction() as connection:

            for uid, state in states.items():
                write_checkpoint(connection, uid, state)

            yield

        for state in states.values():
            state.pending.clear()

    def save(self, uid: int, state: RuntimeState) -> RuntimeState:
        """Fulfil the state saver contract used before enforcing a limit."""
        return self.save_checkpoint(uid, state)

    def load_account(self, uid: int) -> RuntimeState | None:
        """Retrieve the last persisted account and its active runs."""

        with handle_sqlite_errors():
            return load_checkpoint(self.database.connection, uid)

    def can_flush(self, uids: Iterable[int]) -> bool:
        """Leave recovery and its mandatory backup to a normal synchronization cycle."""
        connection = self.database.connection

        with handle_sqlite_errors():
            required, = connection.execute("SELECT backup_required FROM installation").fetchone()

            if required:
                return False

            pending = False

            for uid in uids:

                if connection.execute("""
                    SELECT 1 FROM activity
                    WHERE uid=? AND delivery!='blocked' AND recovery_boundary IS NOT NULL LIMIT 1
                """, (uid,)).fetchone():
                    return False

                if connection.execute("""
                    SELECT 1 FROM activity WHERE uid=? AND delivery='pending'
                    UNION ALL SELECT 1 FROM enforcement_failure WHERE uid=? AND delivery='pending' LIMIT 1
                """, (uid, uid)).fetchone():
                    pending = True

            return pending

    def iter_pending(self, uid: int) -> Iterator[ActivityRecord]:
        """Yield one payload at a time without retaining a cursor across network I/O."""
        connection = self.database.connection

        for table in ("enforcement_failure", "activity"):
            after = ""
            ready = " AND recovery_boundary IS NULL" if table == "activity" else ""
            fields = "revision,finished" if table == "activity" else "NULL,NULL"

            while True:

                with handle_sqlite_errors():
                    keys = connection.execute(
                        f"SELECT ident FROM {table} WHERE uid=? AND delivery='pending'{ready} "
                        "AND ident>? ORDER BY ident LIMIT 128",
                        (uid, after),
                    ).fetchall()

                if not keys:
                    break

                for (after,) in keys:

                    with handle_sqlite_errors():
                        row = connection.execute(
                            f"SELECT CAST(payload AS BLOB),{fields} FROM {table} "
                            "WHERE uid=? AND ident=? AND delivery='pending'", (uid, after),
                        ).fetchone()

                    if row is None:
                        continue

                    try:
                        record = read_delivery(after, *row)

                    except CorruptDatabase:

                        if row[2] == 0:
                            # A live run is part of the checkpoint, not a disposable queue item.
                            raise

                        with self.database.transaction() as connection:
                            isolate_deliveries(connection, uid, [(table, after)])

                        continue

                    yield record

    def get_record(self, uid: int, ident: UUID) -> ActivityRecord | None:
        """Refresh one run after a remote lookup without trusting an obsolete snapshot."""

        with handle_sqlite_errors():
            row = self.database.connection.execute("""
                SELECT payload FROM activity WHERE uid=? AND ident=?
                UNION ALL SELECT payload FROM enforcement_failure WHERE uid=? AND ident=?
            """, (uid, f"{ident}", uid, f"{ident}")).fetchone()

        return read_record(row[0]) if row else None

    def acknowledge(self, uid: int, ident: UUID, revision: int) -> bool:
        """Accept only the transmitted revision of a run or immutable issue."""
        return bool(self.acknowledge_batch(uid, [(ident, revision)]))

    def acknowledge_batch(self, uid: int, keys: Iterable[tuple[UUID, int]]) -> int:
        """Forget accepted completions and retain active runs without requeueing them."""
        params = [(uid, f"{ident}", revision) for ident, revision in keys]

        with self.database.transaction() as connection:
            changes = connection.total_changes
            connection.executemany("""
                DELETE FROM enforcement_failure WHERE uid=? AND ident=? AND ?=1 AND delivery='pending'
            """, params)
            connection.executemany("""
                DELETE FROM activity WHERE uid=? AND ident=? AND revision=? AND delivery='pending' AND finished=1
            """, params)
            connection.executemany("""
                UPDATE activity SET delivery='local' WHERE uid=? AND ident=? AND revision=? AND delivery='pending'
            """, params)

        return connection.total_changes - changes

    def quarantine(
        self, uid: int, ident: UUID, revision: int, reason: Literal["conflict", "oversize"] = "conflict",
    ) -> bool:
        """Retain a rejected record locally and flag the first failure for the parent."""

        with self.database.transaction() as connection:
            changed = connection.execute("""
                UPDATE activity SET delivery='blocked'
                WHERE uid=? AND ident=? AND revision=? AND (
                    delivery='pending' OR (delivery='local' AND recovery_boundary IS NOT NULL)
                )
            """, (uid, f"{ident}", revision)).rowcount

            if not changed and revision == 1:
                issue = self.get_record(uid, ident)
                changed = connection.execute("""
                    UPDATE enforcement_failure SET delivery='blocked'
                    WHERE uid=? AND ident=? AND delivery='pending'
                """, (uid, f"{ident}")).rowcount

                if isinstance(issue, RecoveryNotice):
                    return bool(changed)

            if changed:
                write_issue(connection, uid, RecoveryNotice(ident=uuid4(), reason=reason, timestamp=int(time.time())))

        return bool(changed)

    def restored_runs(self, uid: int) -> list[RunSnapshot]:
        """Resolve sessions first, so local-only applications can follow a renewed session."""

        with handle_sqlite_errors():
            rows = self.database.connection.execute("""
                SELECT payload FROM activity
                WHERE uid=? AND delivery!='blocked' AND recovery_boundary IS NOT NULL
            """, (uid,))
            records = [read_record(payload) for (payload,) in rows]

        return sorted(
            (item for item in records if isinstance(item, SessionSnapshot | ApplicationSnapshot)),
            key=lambda item: isinstance(item, ApplicationSnapshot),
        )

    def get_recovery_point(self, uid: int, ident: UUID) -> tuple[int, int, UUID | None] | None:
        """Return the segment count and revision at the first unconfirmed restore."""

        with handle_sqlite_errors():
            row = self.database.connection.execute("""
                SELECT recovery_boundary,recovery_revision,recovery_parent FROM activity
                WHERE uid=? AND ident=? AND recovery_boundary IS NOT NULL
            """, (uid, f"{ident}")).fetchone()

        return (row[0], row[1], UUID(row[2]) if row[2] else None) if row else None

    def replace_restored(
        self, uid: int, ident: UUID, revision: int, snapshot: RunSnapshot, *, state: RuntimeState | None = None,
    ) -> bool:
        """Reconcile a restored record only if no observation advanced during the remote lookup."""

        if state is not None:

            for run in (*state.sess_runs, *state.prc_runs):

                if run.run_ident == ident and run.revision != revision:
                    return False

        with self.database.transaction() as connection:
            saved = load_checkpoint(connection, uid) if snapshot.ident != ident else None
            deleted = connection.execute("""
                DELETE FROM activity WHERE uid=? AND ident=? AND revision=? AND finished=? AND delivery!='blocked'
                RETURNING delivery
            """, (uid, f"{ident}", revision, snapshot.finished is not None)).fetchone()

            if deleted is None:
                return False

            if snapshot.ident != ident and self.get_record(uid, snapshot.ident) is not None:
                raise ActivityStorageError("Restored identity is already in use")

            # Look up every restored UUID before changing parent links, but never
            # upload a process still below the reporting threshold.
            write_run(connection, uid, snapshot, reportable=deleted[0] == "pending")

            if snapshot.ident != ident and isinstance(snapshot, SessionSnapshot):
                # Defer the choice until lookup: Sanea may already know a child
                # by its original parent. Include launches completed while offline.
                connection.execute("""
                    UPDATE activity SET recovery_parent=?,
                        recovery_boundary=COALESCE(recovery_boundary, json_array_length(payload,'$.segments')),
                        recovery_revision=COALESCE(recovery_revision, revision)
                    WHERE uid=? AND delivery!='blocked' AND
                        COALESCE(recovery_parent,json_extract(payload,'$.session_ident'))=?
                """, (f"{snapshot.ident}", uid, f"{ident}"))

            if saved is not None:
                _apply_snapshot(saved, ident, snapshot)
                write_checkpoint(connection, uid, saved)

            # This marker survives a crash or a failed copy between lookup and upload.
            connection.execute("UPDATE installation SET backup_required=backup_required+1")

        if state is not None:
            _apply_snapshot(state, ident, snapshot)

        return True

def _apply_snapshot(state: RuntimeState, ident: UUID, snapshot: RunSnapshot) -> None:
    """Apply the confirmed run identity and history without touching quota counters."""

    for run in (*state.sess_runs, *state.prc_runs):

        if run.run_ident == ident:
            run.run_ident = snapshot.ident
            run.started = snapshot.started
            run.observed_at = snapshot.observed_at
            run.revision = snapshot.revision
            run.segments = list(snapshot.segments)
            run.duration = sum(end - start for start, end in run.segments)

            if isinstance(run, ProcessRun) and isinstance(snapshot, ApplicationSnapshot):
                run.session_ident = snapshot.session_ident
                run.application = snapshot.application
