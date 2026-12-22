"""Offline recovery without loss of registration or accidental quota resets."""

import asyncio
import sqlite3
import stat
import threading
from contextlib import closing
from pathlib import Path
from typing import Any
from unittest.mock import patch
from uuid import uuid4

import pytest
from sanelib.protocol import Actor, RecoveryNotice

from sanex.exceptions import ActivityStorageError
from sanex.model.state import decode_runtime_state
from sanex.storage import database
from sanex.storage.activity import ActivityStore
from sanex.storage.backup import backup_database


@pytest.mark.asyncio
async def test_verified_copy_restores_quota_and_marks_boundary(tmp_path: Path, runtime_payload: dict[str, Any]) -> None:
    state = decode_runtime_state(runtime_payload)
    state.observed_at = 1790845518
    state.break_till = 1790845520

    with closing(ActivityStore.open(tmp_path)) as store:
        store.save(1001, state)
        path = store.database.path
        await store.backup_if_due()
        assert not path.with_suffix(".backup").exists()

        with patch("sanex.storage.activity.time", **{"monotonic.return_value": 1e15}):
            await store.backup_if_due()

    path.write_bytes(b"not a database")

    with closing(ActivityStore.open(tmp_path, uids=(1001,))) as store:
        recovered = store.load_account(1001)
        notice = next(store.iter_pending(1001))
        assert isinstance(notice, RecoveryNotice)
        assert notice.reason == "restored"
        assert notice.last_observed_at == state.observed_at
        assert recovered == state
        run = recovered.sess_runs[0]
        run.interrupt()
        run.advance(1790845700, 5)
        store.save(1001, recovered)
        assert store.get_recovery_point(1001, run.run_ident) == (1, 1, None)
        assert store.replace_restored(1001, run.run_ident, run.revision, run.build_snapshot(), state=recovered)
        assert store.get_recovery_point(1001, run.run_ident) is None

    assert next(tmp_path.glob("activity.sqlite3.corrupt-*")).read_bytes() == b"not a database"

@pytest.mark.parametrize("backup", ["missing", "corrupt", "foreign"])
def test_missing_store_restarts_when_no_copy_is_usable(tmp_path: Path, backup: str) -> None:
    root = tmp_path / "accounts"
    config = tmp_path / "config.json"
    config.write_bytes(b"config")
    key = tmp_path / "pki" / "private.key"
    key.parent.mkdir()
    key.write_bytes(b"synthetic")

    with closing(ActivityStore.open(root)) as store:
        path = store.database.path

    path.unlink()

    if backup == "corrupt":
        path.with_suffix(".backup").write_bytes(b"damaged")

    elif backup == "foreign":

        with closing(ActivityStore.open(tmp_path / "other")) as other:
            path.with_suffix(".backup").write_bytes(other.database.path.read_bytes())

    with closing(ActivityStore.open(root, uids=(1001,))) as reopened:
        assert reopened.load_account(1001) is None
        notice, = reopened.iter_pending(1001)
        assert isinstance(notice, RecoveryNotice)
        assert notice.reason == "reset"

    assert config.read_bytes() == b"config"
    assert key.read_bytes() == b"synthetic"

def test_failed_replacement_preserves_foreign_backup(tmp_path: Path) -> None:

    with closing(ActivityStore.open(tmp_path / "other")) as other:
        backup_database(other.database.path)
        other.database.path.with_suffix(".backup").replace(tmp_path / "activity.backup")

    with closing(ActivityStore.open(tmp_path)) as store:
        path = store.database.path
        previous = path.with_suffix(".backup").read_bytes()

        with patch("sanex.storage.backup.atomic_move", side_effect=OSError("no space")):

            with pytest.raises(OSError, match="no space"):
                backup_database(path)

    assert path.with_suffix(".backup").read_bytes() == previous
    assert not list(tmp_path.glob(".copy-*"))

def test_newer_schema_does_not_trigger_reset(tmp_path: Path) -> None:

    with closing(ActivityStore.open(tmp_path)) as store:
        path = store.database.path
        backup_database(path)
        store.database.connection.execute("PRAGMA user_version=9999")

    current = path.read_bytes()

    with pytest.raises(ActivityStorageError, match="Unsupported accounting schema"):
        ActivityStore.open(tmp_path)

    assert path.read_bytes() == current
    assert not list(tmp_path.glob("*.corrupt-*"))

def test_repeated_recovery_keeps_first_offline_boundary_and_requeues_acknowledged_runs(
    tmp_path: Path, runtime_payload: dict[str, Any],
) -> None:
    state = decode_runtime_state(runtime_payload)
    session = state.sess_runs[0]
    state.prc_runs[0].reported = False

    with closing(ActivityStore.open(tmp_path)) as store:
        store.save(1001, state)
        store.acknowledge(1001, session.run_ident, session.revision)
        assert not tuple(store.iter_pending(1001))
        path = store.database.path
        backup_database(path)

    path.unlink()

    with closing(ActivityStore.open(tmp_path, uids=(1001,))) as store:
        assert store.restored_runs(1001) == [session.build_snapshot(), state.prc_runs[0].build_snapshot()]
        assert len(tuple(store.iter_pending(1001))) == 1
        recovered = store.load_account(1001)
        run = recovered.sess_runs[0]
        run.interrupt()
        run.advance(1790845700, 5)
        store.save(1001, recovered)
        backup_database(path)

    path.unlink()

    with closing(ActivityStore.open(tmp_path, uids=(1001,))) as store:
        assert store.load_account(1001) == recovered
        assert store.get_recovery_point(1001, run.run_ident) == (1, 1, None)
        assert store.get_recovery_point(1001, state.prc_runs[0].run_ident) == (1, 1, None)

def test_failed_recovery_is_retried_before_publishing_new_state(tmp_path: Path) -> None:

    with closing(ActivityStore.open(tmp_path)) as store:
        path = store.database.path
        backup_database(path)

    path.unlink()

    with patch("sanex.storage.backup.write_issue", side_effect=OSError("no space")):

        with pytest.raises(ActivityStorageError, match="Cannot prepare the accounting database"):
            ActivityStore.open(tmp_path, uids=(1001,))

    assert not path.exists()

    with closing(ActivityStore.open(tmp_path, uids=(1001,))) as store:
        notice, = store.iter_pending(1001)
        assert notice.reason == "restored"

def test_invalid_snapshot_cannot_replace_verified_backup(tmp_path: Path, runtime_payload: dict[str, Any]) -> None:

    with closing(ActivityStore.open(tmp_path)) as store:
        path = store.database.path
        store.save(1001, decode_runtime_state(runtime_payload))
        backup_database(path)
        previous = path.with_suffix(".backup").read_bytes()
        store.database.connection.execute("UPDATE activity SET revision=999")

        with pytest.raises(ActivityStorageError, match="Unexpected active record key"):
            backup_database(path)

        assert path.with_suffix(".backup").read_bytes() == previous

def test_backup_includes_uncheckpointed_wal_without_sidecars(tmp_path: Path, runtime_payload: dict[str, Any]) -> None:
    state = decode_runtime_state(runtime_payload)

    with closing(ActivityStore.open(tmp_path)) as store:
        path = store.database.path
        connection = store.database.connection
        assert connection.execute("PRAGMA page_size").fetchone() == (1024,)
        assert connection.execute("PRAGMA journal_mode").fetchone() == ("wal",)
        assert connection.execute("PRAGMA synchronous").fetchone() == (2,)
        assert connection.execute("PRAGMA wal_autocheckpoint").fetchone() == (64,)
        connection.execute("PRAGMA wal_checkpoint(TRUNCATE)")
        before = path.read_bytes()
        store.save(1001, state)
        assert path.read_bytes() == before

        for suffix in ("-wal", "-shm"):
            sidecar = path.with_name(f"{path.name}{suffix}")
            assert sidecar.stat().st_size > 0
            assert stat.S_IMODE(sidecar.stat().st_mode) == 0o600

        backup_database(path)
        backup = path.with_suffix(".backup")

        with closing(sqlite3.connect(backup)) as copy:
            assert copy.execute("PRAGMA journal_mode").fetchone() == ("delete",)
            assert copy.execute("PRAGMA integrity_check").fetchone() == ("ok",)
            assert copy.execute("SELECT COUNT(*) FROM activity").fetchone() == (2,)

    assert not list(tmp_path.glob("activity.backup-*"))
    assert not list(tmp_path.glob(".copy-*"))
    path.unlink()

    for _ in range(2):

        with closing(ActivityStore.open(tmp_path, uids=(1001,))) as store:
            assert store.load_account(1001) == state
            assert store.database.connection.execute("PRAGMA journal_mode").fetchone() == ("wal",)

    assert not list(tmp_path.glob("activity.backup-*"))

def add_synthetic_column(connection: sqlite3.Connection) -> None:
    connection.execute("ALTER TABLE account_state ADD COLUMN synthetic INTEGER")

def test_restore_upgrades_supported_backup_without_modifying_it(
    tmp_path: Path, runtime_payload: dict[str, Any], monkeypatch: pytest.MonkeyPatch,
) -> None:
    state = decode_runtime_state(runtime_payload)

    with closing(ActivityStore.open(tmp_path)) as store:
        store.save(1001, state)
        path = store.database.path
        backup_database(path)
        original = path.with_suffix(".backup").read_bytes()

    path.unlink()
    monkeypatch.setattr(database, "MIGRATIONS", (*database.MIGRATIONS, add_synthetic_column))

    with closing(ActivityStore.open(tmp_path, uids=(1001,))) as store:
        assert store.load_account(1001) == state
        assert store.database.connection.execute("SELECT synthetic FROM account_state").fetchall() == [(None,)]

    assert path.with_suffix(".backup").read_bytes() == original

@pytest.mark.asyncio
async def test_cancellation_waits_for_the_backup_writer(tmp_path: Path) -> None:
    started = asyncio.Event()
    release = threading.Event()
    loop = asyncio.get_running_loop()

    def copy(path: Path) -> None:
        loop.call_soon_threadsafe(started.set)
        assert release.wait(5)
        backup_database(path)

    with closing(ActivityStore.open(tmp_path)) as store, patch(
        "sanex.storage.activity.time", **{"monotonic.return_value": 1e15},
    ), patch("sanex.storage.activity.backup_database", copy):
        task = asyncio.create_task(store.backup_if_due())
        await asyncio.wait_for(started.wait(), 5)
        task.cancel()
        try:
            await asyncio.sleep(0)
            assert not task.done()

        finally:
            release.set()

        with pytest.raises(asyncio.CancelledError, match=r"^$"):
            await task

        assert store.database.path.with_suffix(".backup").is_file()

def test_bad_deliveries_do_not_roll_back_quotas_or_prevent_backups(
    tmp_path: Path, runtime_payload: dict[str, Any],
) -> None:
    state = decode_runtime_state(runtime_payload)

    with closing(ActivityStore.open(tmp_path)) as store:
        store.save(1001, state)
        path = store.database.path
        backup_database(path)
        state.occurrences[0].sessions[0].spent += 50
        ending = state.prc_runs.pop().finish(1790845519, Actor.USER)
        state.wnds.clear()
        state.pending.extend([ending, RecoveryNotice(ident=uuid4(), reason="restored", timestamp=1790845519)])
        store.save(1001, state)
        store.database.connection.execute("UPDATE enforcement_failure SET payload='{'")
        store.database.connection.execute("UPDATE activity SET revision=999 WHERE finished=1")

    for _ in range(2):

        with closing(ActivityStore.open(tmp_path, uids=(1001,))) as store:
            assert store.load_account(1001) == state
            notice, session = store.iter_pending(1001)
            assert isinstance(notice, RecoveryNotice)
            assert notice.reason == "corrupt"
            assert session == state.sess_runs[0].build_snapshot()
            assert store.database.connection.execute(
                "SELECT COUNT(*) FROM activity WHERE delivery='blocked'",
            ).fetchone() == (1,)
            backup_database(path)

    path.unlink()

    with closing(ActivityStore.open(tmp_path, uids=(1001,))) as store:
        assert store.load_account(1001) == state

def test_refreshes_verified_backup_in_place_and_removes_delivered_rows(
    tmp_path: Path, runtime_payload: dict[str, Any],
) -> None:
    state = decode_runtime_state(runtime_payload)
    issue = RecoveryNotice(ident=uuid4(), reason="restored", timestamp=1790845519)
    state.pending.append(issue)

    with closing(ActivityStore.open(tmp_path)) as store:
        path = store.database.path
        store.save(1001, state)
        backup_database(path)
        backup = path.with_suffix(".backup")
        previous = backup.stat()
        assert store.acknowledge(1001, issue.ident, issue.revision)
        state.occurrences[0].sessions[0].spent += 50
        state.sess_runs[0].advance(1790845356, 5)
        store.save(1001, state)
        store.save(1002, state)
        backup_database(path)

        assert backup.stat().st_ino == previous.st_ino
        assert not list(tmp_path.glob("activity.backup-*"))

    path.unlink()

    with closing(ActivityStore.open(tmp_path)) as restored:
        assert restored.load_account(1001) == restored.load_account(1002) == state
        assert restored.get_record(1001, issue.ident) is None

def test_restores_quota_even_when_one_issue_in_backup_is_damaged(
    tmp_path: Path, runtime_payload: dict[str, Any],
) -> None:
    state = decode_runtime_state(runtime_payload)
    state.pending.append(RecoveryNotice(ident=uuid4(), reason="restored", timestamp=1790845519))

    with closing(ActivityStore.open(tmp_path)) as store:
        store.save(1001, state)
        path = store.database.path
        backup_database(path)

    backup = path.with_suffix(".backup")

    with closing(sqlite3.connect(backup, autocommit=True)) as copy:
        copy.execute("UPDATE enforcement_failure SET payload='{'")

    damaged = backup.read_bytes()
    path.unlink()

    with closing(ActivityStore.open(tmp_path, uids=(1001,))) as restored:
        assert restored.load_account(1001) == state
        assert {notice.reason for notice in restored.iter_pending(1001)} == {"corrupt", "restored"}

    assert backup.read_bytes() == damaged

def test_backup_rejects_replaced_journal(tmp_path: Path) -> None:

    with closing(ActivityStore.open(tmp_path)) as store:
        path = store.database.path
        backup_database(path)
        path.with_suffix(".backup-journal").symlink_to(path)

        with pytest.raises(ActivityStorageError, match="Unsafe link"):
            backup_database(path)

@pytest.mark.parametrize("table", ["account_state", "activity"])
def test_invalid_checkpoint_encoding_restores_verified_copy(
    tmp_path: Path, runtime_payload: dict[str, Any], table: str,
) -> None:
    state = decode_runtime_state(runtime_payload)

    with closing(ActivityStore.open(tmp_path)) as store:
        store.save(1001, state)
        backup_database(store.database.path)
        store.database.connection.execute(f"UPDATE {table} SET payload=CAST(x'FF' AS TEXT)")

    with closing(ActivityStore.open(tmp_path, uids=(1001,))) as restored:
        assert restored.load_account(1001) == state
        notice, = restored.iter_pending(1001)
        assert isinstance(notice, RecoveryNotice)
        assert notice.reason == "restored"

def test_invalid_checkpoint_stops_copy_upgrade_without_reset(
    tmp_path: Path, runtime_payload: dict[str, Any], monkeypatch: pytest.MonkeyPatch,
) -> None:

    with closing(ActivityStore.open(tmp_path)) as store:
        store.save(1001, decode_runtime_state(runtime_payload))
        path = store.database.path
        backup_database(path)

    monkeypatch.setattr(database, "MIGRATIONS", (*database.MIGRATIONS, add_synthetic_column))
    backup = path.with_suffix(".backup")

    with closing(sqlite3.connect(backup, autocommit=True)) as copy:
        copy.execute("UPDATE account_state SET payload='{'")

    original = backup.read_bytes()
    path.unlink()

    with pytest.raises(ActivityStorageError, match="Invalid migrated checkpoint for UID 1001"):
        ActivityStore.open(tmp_path, uids=(1001,))

    assert not path.exists()
    assert backup.read_bytes() == original
