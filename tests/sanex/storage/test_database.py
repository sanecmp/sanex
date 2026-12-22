"""Accounting database ownership and failure boundaries."""

import sqlite3
import stat
import subprocess
import sys
from contextlib import closing
from pathlib import Path

import pytest

from sanex.exceptions import ActivityStorageError
from sanex.storage import database
from sanex.storage.database import ActivityDatabase


def test_private_reopen_and_migration_after_verified_backup(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    path = tmp_path / "private" / "state.db"

    with closing(ActivityDatabase.open(path)) as opened:
        initial_version = opened.connection.execute("PRAGMA user_version").fetchone()[0]

    assert stat.S_IMODE(path.stat().st_mode) == 0o600
    assert stat.S_IMODE(path.parent.stat().st_mode) == 0o700
    versions = []

    def make_backup(connection: sqlite3.Connection, source: Path) -> None:
        assert source == path
        versions.append(connection.execute("PRAGMA user_version").fetchone()[0])

    def add_field(connection: sqlite3.Connection) -> None:
        connection.execute("ALTER TABLE account_state ADD COLUMN synthetic INTEGER")

    monkeypatch.setattr(database, "MIGRATIONS", (*database.MIGRATIONS, add_field))

    with pytest.raises(ActivityStorageError, match="requires a verified backup"):
        ActivityDatabase.open(path)

    with closing(ActivityDatabase.open(path, backup=make_backup)) as updated:
        assert updated.connection.execute("PRAGMA user_version").fetchone() == (initial_version + 1,)

    with closing(ActivityDatabase.open(path)) as reopened:
        assert reopened.connection.execute("SELECT synthetic FROM account_state").fetchall() == []

    assert versions == [initial_version]

@pytest.mark.parametrize(
    ("pragma", "message"), [("application_id = 88", "Unknown"), ("user_version = 9999", "Unsupported")],
)
def test_newer_or_unrecognized_file_remains_intact(tmp_path: Path, pragma: str, message: str) -> None:
    path = tmp_path / "state.db"

    with closing(ActivityDatabase.open(path)) as opened:
        opened.connection.execute(f"PRAGMA {pragma}")

    original = path.read_bytes()

    with pytest.raises(ActivityStorageError, match=message):
        ActivityDatabase.open(path)

    assert path.read_bytes() == original

@pytest.mark.parametrize("linked", ["state.db", "state.db-journal"])
def test_accounting_path_does_not_follow_links(tmp_path: Path, linked: str) -> None:
    other = tmp_path / "sensitive"
    other.write_bytes(b"untouched")
    (tmp_path / linked).symlink_to(other)

    with pytest.raises(ActivityStorageError, match="Unsafe link"):
        ActivityDatabase.open(tmp_path / "state.db")

    assert other.read_bytes() == b"untouched"

@pytest.mark.parametrize("commit", [False, True])
def test_abrupt_exit_keeps_schema_and_data_together(tmp_path: Path, commit: bool) -> None:
    path = tmp_path / "state.db"

    with closing(ActivityDatabase.open(path)) as opened:
        version = opened.connection.execute("PRAGMA user_version").fetchone()[0]

    result = subprocess.run([sys.executable, "-c", """
import os
import sys
from pathlib import Path
from sanex.storage.database import ActivityDatabase

database = ActivityDatabase.open(Path(sys.argv[1]))

with database.transaction() as connection:
    connection.execute("CREATE TABLE probe (value INTEGER)")
    connection.execute("INSERT INTO probe VALUES (123)")
    connection.execute("PRAGMA user_version = 991")

    if sys.argv[2] == "False":
        os._exit(47)

os._exit(48)
""", path, f"{commit}"])

    assert result.returncode == (48 if commit else 47)

    with closing(sqlite3.connect(path)) as connection:
        assert connection.execute("PRAGMA integrity_check").fetchone() == ("ok",)
        assert connection.execute("PRAGMA user_version").fetchone() == (991 if commit else version,)
        assert bool(connection.execute("SELECT 1 FROM sqlite_schema WHERE name='probe'").fetchone()) == commit
