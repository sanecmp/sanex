"""Connection and transaction boundaries for the Sanex-owned SQLite file."""

import os
import sqlite3
import stat
from collections.abc import Callable, Iterator
from contextlib import contextmanager
from dataclasses import dataclass
from functools import partial
from pathlib import Path
from typing import Self

from sqlite_micromigrator import Migrator

from ..exceptions import ActivityStorageError
from .atomic import DEFAULT_FILE_MODE, ensure_private_directory
from .migrations import MIGRATIONS

APPLICATION_ID = int.from_bytes(b"SXAC", "big")
Backup = Callable[[sqlite3.Connection, Path], None]

class CorruptDatabase(ActivityStorageError):
    """SQLite could not recover an existing file or its contents are invalid."""

def check_path(path: Path) -> None:
    """Do not let a privileged connection follow a link to another file."""

    if path.resolve() != path.absolute():
        raise ActivityStorageError("Unsafe link in accounting path")

    if path.exists():
        info = path.stat()

        if not stat.S_ISREG(info.st_mode) or info.st_nlink != 1 or info.st_uid != os.geteuid():
            raise ActivityStorageError("Unsafe accounting file")

def prepare_directory(directory: Path) -> None:
    """Create the private accounting directory without following substituted links."""

    if directory.resolve() != directory.absolute():
        raise ActivityStorageError("Unsafe link in accounting path")

    if directory.exists() and directory.stat().st_uid != os.geteuid():
        raise ActivityStorageError("Unsafe accounting directory")

    ensure_private_directory(directory)

@contextmanager
def handle_sqlite_errors() -> Iterator[None]:
    """Recover only explicit corruption, never contention or I/O errors."""
    try:
        yield

    except sqlite3.Error as error:
        code = getattr(error, "sqlite_errorcode", 0) & 255

        if code in (sqlite3.SQLITE_CORRUPT, sqlite3.SQLITE_NOTADB):
            raise CorruptDatabase("Corrupt accounting database") from error

        raise ActivityStorageError(f"Accounting database error ({code})") from error

def check_integrity(connection: sqlite3.Connection) -> None:
    """Check SQLite page consistency before trusting an existing checkpoint."""

    if connection.execute("PRAGMA quick_check").fetchone() != ("ok",):
        raise CorruptDatabase("Accounting database failed integrity check")

@dataclass(frozen=True, slots=True)
class ActivityDatabase:
    """Own one connection; commit all updates explicitly."""

    path: Path
    connection: sqlite3.Connection

    @classmethod
    def open(cls, path: Path, *, backup: Backup | None = None, standalone: bool = False) -> Self:
        """Create a private database or migrate a recognized existing file."""
        check_path(path)

        prepare_directory(path.parent)

        for suffix in ("-journal", "-wal", "-shm"):
            check_path(path.with_name(f"{path.name}{suffix}"))

        created = not path.exists()
        flags = os.O_RDWR | os.O_CLOEXEC | os.O_NOFOLLOW

        if created:
            flags |= os.O_CREAT | os.O_EXCL

        descriptor = os.open(path, flags, DEFAULT_FILE_MODE)
        try:
            os.fchmod(descriptor, DEFAULT_FILE_MODE)

        finally:
            os.close(descriptor)

        with handle_sqlite_errors():
            connection = sqlite3.connect(f"{path.absolute().as_uri()}?mode=rw", uri=True, autocommit=True)
            database = cls(path, connection)
            try:
                connection.execute("PRAGMA trusted_schema = OFF")
                connection.execute("PRAGMA foreign_keys = ON")
                connection.execute("PRAGMA synchronous = FULL")
                database.migrate(backup=backup, standalone=standalone)

            except BaseException:
                connection.close()
                raise

        return database

    def close(self) -> None:
        """Release the SQLite connection."""
        self.connection.close()

    @contextmanager
    def transaction(self) -> Iterator[sqlite3.Connection]:
        """Roll back all writes on any failed operation, including cancellation."""
        connection = self.connection

        with handle_sqlite_errors():
            connection.execute("BEGIN IMMEDIATE")
            try:
                yield connection
                connection.execute("COMMIT")

            except BaseException:

                if connection.in_transaction:
                    connection.execute("ROLLBACK")

                raise

    def migrate(self, *, backup: Backup | None = None, standalone: bool = False) -> None:
        """Reject foreign or newer files; advance schema and version together."""
        connection = self.connection
        identity = connection.execute("PRAGMA application_id").fetchone()[0]
        version = connection.execute("PRAGMA user_version").fetchone()[0]
        empty = not (identity or version or connection.execute("SELECT 1 FROM sqlite_schema LIMIT 1").fetchone())

        if not empty and identity != APPLICATION_ID:
            raise ActivityStorageError("Unknown accounting database")

        if not empty and not 1 <= version <= len(MIGRATIONS):
            raise ActivityStorageError("Unsupported accounting schema")

        if empty:
            # Small checkpoints write whole pages to the WAL. Set the size before
            # enabling WAL, without rebuilding existing databases or restored copies.
            connection.execute("PRAGMA page_size = 1024")

        else:
            check_integrity(connection)

        if version < len(MIGRATIONS) and not empty:

            if backup is None:
                raise ActivityStorageError("Schema change requires a verified backup")

            backup(connection, self.path)

        journal = "delete" if standalone else "wal"

        if connection.execute(f"PRAGMA journal_mode = {journal}").fetchone() != (journal,):
            raise ActivityStorageError("Accounting journal mode unavailable")

        if not standalone:
            connection.execute("PRAGMA wal_autocheckpoint = 64")

        if version == len(MIGRATIONS):
            return

        with self.transaction():
            migrator = Migrator(connection.cursor())

            if migrator.current_version != version:
                raise ActivityStorageError("Accounting schema changed during preparation")

            connection.execute(f"PRAGMA application_id = {APPLICATION_ID}")

            for change in MIGRATIONS:
                migrator(partial(change, connection))

            if connection.execute("PRAGMA user_version").fetchone() != (len(MIGRATIONS),):
                raise ActivityStorageError("Incomplete accounting migration")

            if not empty:
                # The checkpoint reader depends on this module and can only parse the final schema.
                from .checkpoint import load_checkpoint  # noqa: PLC0415

                for (uid,) in connection.execute("SELECT uid FROM account_state"):
                    try:
                        load_checkpoint(connection, uid)

                    except CorruptDatabase as error:
                        # A conversion failure must roll back, not trigger automatic recovery.
                        raise ActivityStorageError(f"Invalid migrated checkpoint for UID {uid}") from error

            check_integrity(connection)
