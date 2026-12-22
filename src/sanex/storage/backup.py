"""Verified SQLite backups and automatic recovery after confirmed loss or corruption."""

import os
import sqlite3
import tempfile
import time
from collections import defaultdict
from contextlib import closing
from pathlib import Path
from uuid import UUID, uuid4

from sanelib.protocol import RecoveryNotice

from ..exceptions import ActivityStorageError
from . import database as storage
from .atomic import atomic_move, atomic_write_bytes, fsync_directory
from .checkpoint import isolate_deliveries, load_checkpoint, read_delivery, write_issue
from .database import (
    APPLICATION_ID,
    ActivityDatabase,
    CorruptDatabase,
    check_integrity,
    check_path,
    handle_sqlite_errors,
)


def _read_identity(connection: sqlite3.Connection) -> str | None:
    row = connection.execute("SELECT ident FROM installation WHERE singleton=1").fetchone()
    return row[0] if row else None

def _is_supported_copy(connection: sqlite3.Connection, installation: str) -> bool:
    return (
        connection.execute("PRAGMA application_id").fetchone() == (APPLICATION_ID,)
        and 1 <= connection.execute("PRAGMA user_version").fetchone()[0] <= len(storage.MIGRATIONS)
        and connection.execute("SELECT 1 FROM sqlite_schema WHERE name='installation'").fetchone() is not None
        and _read_identity(connection) == installation
    )

def _check_queue(connection: sqlite3.Connection, *, isolate: bool) -> None:
    damaged: dict[int, list[tuple[str, str]]] = defaultdict(list)

    for table, fields, condition in (
        ("activity", "revision,finished", "finished=1"),
        ("enforcement_failure", "NULL,NULL", "1"),
    ):
        rows = connection.execute(
            f"SELECT uid,ident,CAST(payload AS BLOB),{fields} FROM {table} WHERE {condition} AND delivery!='blocked'",
        )

        for uid, ident, payload, revision, finished in rows:
            try:
                read_delivery(ident, payload, revision, finished)

            except CorruptDatabase:

                if not isolate:
                    raise

                damaged[uid].append((table, ident))

    for uid, records in damaged.items():
        isolate_deliveries(connection, uid, records)

def _validate_records(connection: sqlite3.Connection, *, isolate: bool = False) -> None:

    for (uid,) in connection.execute("SELECT uid FROM account_state"):
        load_checkpoint(connection, uid)

    _check_queue(connection, isolate=isolate)

def copy_verified(connection: sqlite3.Connection, target: Path, *, installation: str | None = None) -> None:
    """Publish a checked, standalone SQLite copy, including outstanding WAL changes."""
    check_path(target)
    descriptor, name = tempfile.mkstemp(dir=target.parent, prefix=".copy-")
    temporary = Path(name)
    try:

        with closing(sqlite3.connect(temporary, autocommit=True)) as output:
            output.execute("PRAGMA trusted_schema = OFF")
            connection.backup(output, pages=64)

            if output.execute("PRAGMA journal_mode = DELETE").fetchone() != ("delete",):
                raise ActivityStorageError("Cannot create standalone backup")

            check_integrity(output)

            if installation is not None:

                if not _is_supported_copy(output, installation):
                    raise ActivityStorageError("Unexpected accounting backup identity or schema")

                _validate_records(output)

        os.fsync(descriptor)
        atomic_move(temporary, target)

    finally:
        os.close(descriptor)
        temporary.unlink(missing_ok=True)

def _before_migration(connection: sqlite3.Connection, path: Path) -> None:
    # Old rows are checked by the migration, not the current release's model.
    copy_verified(connection, path.with_suffix(".before-migration"))

def _open_copy(path: Path) -> sqlite3.Connection:

    # Even a restore needs writable access: SQLite must first undo an interrupted refresh.
    for suffix in ("", "-journal", "-wal", "-shm"):
        check_path(path.with_name(f"{path.name}{suffix}"))

    return sqlite3.connect(f"{path.absolute().as_uri()}?mode=rw", uri=True, autocommit=True)

def _refresh_copy(path: Path, backup: Path, installation: str) -> bool:
    """Update an existing copy in a single rollback-journal transaction."""
    check_path(backup)

    if not backup.exists():
        return False

    with closing(_open_copy(backup)) as output:
        output.execute("PRAGMA trusted_schema = OFF")
        output.execute("PRAGMA synchronous = FULL")
        check_integrity(output)

        if (
            not _is_supported_copy(output, installation)
            or output.execute("PRAGMA user_version").fetchone() != (len(storage.MIGRATIONS),)
            or output.execute("PRAGMA journal_mode").fetchone() != ("delete",)
        ):
            return False

        output.execute("ATTACH DATABASE ? AS live", (f"{path.absolute().as_uri()}?mode=ro",))
        # A deferred transaction pins one read snapshot of the WAL throughout the refresh.
        output.execute("BEGIN")
        schema = "SELECT type,name,sql FROM {}.sqlite_schema ORDER BY type,name"
        definition = output.execute(schema.format("main")).fetchall()
        tables = ("installation", "account_state", "activity", "enforcement_failure")

        if (
            output.execute("PRAGMA live.application_id").fetchone() != (APPLICATION_ID,)
            or output.execute("PRAGMA live.user_version").fetchone() != (len(storage.MIGRATIONS),)
            or definition != output.execute(schema.format("live")).fetchall()
            or {name for kind, name, _ in definition if kind == "table"} != set(tables)
            or output.execute("SELECT ident FROM live.installation WHERE singleton=1").fetchone() != (installation,)
        ):
            return False

        for table in tables:
            columns = output.execute("SELECT name,pk FROM pragma_table_info(?, 'main')", (table,)).fetchall()

            if not all(name.isidentifier() for name, _ in columns):
                raise ActivityStorageError("Unexpected accounting column")

            # Correlated key lookups avoid temporary files proportional to the offline queue.
            keys = " AND ".join(f"src.{name}=dst.{name}" for name, primary in columns if primary)
            matches = " AND ".join(f"src.{name} IS dst.{name}" for name, _ in columns)
            output.execute(f"""
                DELETE FROM main.{table} AS dst
                WHERE NOT EXISTS (SELECT 1 FROM live.{table} AS src WHERE {keys})
            """)
            output.execute(f"""
                INSERT OR REPLACE INTO main.{table}
                SELECT * FROM live.{table} AS src
                WHERE NOT EXISTS (SELECT 1 FROM main.{table} AS dst WHERE {matches})
            """)

        check_integrity(output)
        _validate_records(output)
        output.execute("COMMIT")
        return True

def backup_database(path: Path) -> None:
    """Copy via a dedicated read connection without sharing the writer across threads."""
    check_path(path)
    marker = path.with_suffix(".installed")
    check_path(marker)
    installation = marker.read_text()
    backup = path.with_suffix(".backup")

    try:

        with handle_sqlite_errors():

            if _refresh_copy(path, backup, installation):
                return

    except CorruptDatabase:
        # Rebuild a damaged copy, but never publish a corrupt source.
        pass

    with handle_sqlite_errors():
        source = sqlite3.connect(f"{path.absolute().as_uri()}?mode=ro", uri=True, autocommit=True)

        with closing(source):
            source.execute("PRAGMA trusted_schema = OFF")
            copy_verified(source, backup, installation=installation)

def _quarantine(path: Path) -> None:
    suffix = uuid4().hex

    for tail in ("-journal", "-wal", "-shm", ""):
        source = path.with_name(f"{path.name}{tail}")
        check_path(source)

        if source.exists():
            source.replace(source.with_name(f"{source.name}.corrupt-{suffix}"))

    fsync_directory(path.parent)

def _restore_backup(backup: Path, path: Path, installation: str, uids: tuple[int, ...]) -> bool:
    check_path(backup)

    if not backup.exists() or not backup.stat().st_size:
        return False

    try:

        with handle_sqlite_errors():

            with closing(_open_copy(backup)) as source:
                source.execute("PRAGMA trusted_schema = OFF")
                check_integrity(source)

                if not _is_supported_copy(source, installation):
                    return False

                copy_verified(source, path)

    except CorruptDatabase:
        return False

    # Only the migrated copy can be validated against current models. A migration
    # or I/O error is not evidence of data corruption and must stop startup.
    with closing(ActivityDatabase.open(path, standalone=True, backup=_before_migration)) as candidate:
        try:
            _validate_records(candidate.connection, isolate=True)

        except CorruptDatabase:
            return False

        _resume(candidate, installation, uids, restored=True)

    return True

def _resume(database: ActivityDatabase, installation: str, uids: tuple[int, ...], *, restored: bool) -> None:

    with database.transaction() as connection:

        if not restored:
            connection.execute("INSERT INTO installation(singleton,ident) VALUES(1,?)", (installation,))

        else:
            owners = connection.execute("SELECT uid FROM account_state").fetchall()

            for (uid,) in owners:
                state = load_checkpoint(connection, uid)

                for run in (*state.sess_runs, *state.prc_runs):

                    # A process below the local threshold may already be known to Sanea.
                    connection.execute("""
                        UPDATE activity SET
                            recovery_boundary=COALESCE(recovery_boundary, ?),
                            recovery_revision=COALESCE(recovery_revision, revision),
                            delivery=?
                        WHERE uid=? AND ident=? AND delivery!='blocked'
                    """, (len(run.segments), "pending" if run.reported else "local", uid, f"{run.run_ident}"))

        for uid in uids:
            state = load_checkpoint(connection, uid)
            write_issue(connection, uid, RecoveryNotice(
                ident=uuid4(), reason="restored" if restored else "reset", timestamp=int(time.time()),
                last_observed_at=state.observed_at if state is not None else None,
            ))

def recover_database(path: Path, uids: tuple[int, ...]) -> ActivityDatabase:
    """Recover the journal first. Never reset on a lock, I/O error or unknown schema."""
    marker = path.with_suffix(".installed")
    check_path(marker)
    check_path(path)
    installation = f"{UUID(marker.read_text())}" if marker.exists() else None
    database = None
    try:

        if installation is not None and (not path.exists() or not path.stat().st_size):
            raise CorruptDatabase("Lost accounting database")

        database = ActivityDatabase.open(path, backup=_before_migration)
        current = _read_identity(database.connection)

        if installation is not None and installation != current:
            raise ActivityStorageError("Accounting database belongs to another installation")

        if current is None:
            current = f"{uuid4()}"

            with database.transaction() as connection:
                connection.execute("INSERT INTO installation(singleton,ident) VALUES(1,?)", (current,))

        if installation is None:
            atomic_write_bytes(marker, current.encode())

        for uid in uids:
            load_checkpoint(database.connection, uid)

        with database.transaction() as connection:
            _check_queue(connection, isolate=True)

        return database

    except CorruptDatabase:

        if database is not None:
            database.close()

        if installation is None:
            raise

    except BaseException:

        if database is not None:
            database.close()

        raise

    _quarantine(path)

    # Publish a recovered file only after reconciliation flags and notices are durable.
    # A crash during preparation leaves the external marker and backup for retry.
    with tempfile.TemporaryDirectory(dir=path.parent, prefix=".restore-") as directory:
        temporary = Path(directory) / path.name

        if not _restore_backup(path.with_suffix(".backup"), temporary, installation, uids):
            temporary = temporary.with_suffix(".reset")

            with closing(ActivityDatabase.open(temporary, standalone=True)) as candidate:
                _resume(candidate, installation, uids, restored=False)

        with temporary.open("rb") as stream:
            os.fsync(stream.fileno())

        atomic_move(temporary, path)

    return ActivityDatabase.open(path)
