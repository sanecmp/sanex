"""Atomic quota and run checkpoints and late acknowledgement handling."""

import stat
from collections.abc import Iterator
from pathlib import Path
from typing import Any
from uuid import uuid4

import pytest
from sanelib.protocol import Actor, RecoveryNotice

from sanex.accounting.runtime import AccountRuntime
from sanex.exceptions import ActivityStorageError
from sanex.model.state import decode_runtime_state
from sanex.storage.activity import ActivityStore


@pytest.fixture
def store(tmp_path: Path) -> Iterator[ActivityStore]:
    storage = ActivityStore.open(tmp_path / "accounts")
    try:
        yield storage

    finally:
        storage.close()

def test_save_keeps_histories_separate_and_respects_threshold(
    store: ActivityStore, runtime_payload: dict[str, Any],
) -> None:
    state = decode_runtime_state(runtime_payload)
    state.prc_runs[0].reported = False
    store.save(1001, state)
    store.save(1002, state)
    state.prc_runs.clear()
    store.save(1001, state)

    assert store.load_account(1001) == state
    assert store.load_account(1002).prc_runs[0].duration == 3137
    assert store.load_account(1003) is None
    assert list(store.iter_pending(1002)) == [state.sess_runs[0].build_snapshot()]
    assert stat.S_IMODE(store.database.path.stat().st_mode) == 0o600
    assert store.database.connection.execute("SELECT COUNT(*) FROM activity").fetchone() == (3,)
    assert all(
        "segments" not in row[0] for row in store.database.connection.execute("SELECT payload FROM account_state")
    )

def test_failure_retains_pending_changes_and_prior_quota(store: ActivityStore, runtime_payload: dict[str, Any]) -> None:
    state = decode_runtime_state(runtime_payload)
    store.save(1001, state)
    state.break_till = 1_790_090_000
    state.pending.append(state.sess_runs.pop().finish(1_790_085_000, Actor.UNKNOWN))
    store.database.connection.execute("""
        CREATE TRIGGER reject BEFORE UPDATE ON activity BEGIN SELECT RAISE(ABORT, 'synthetic'); END;
    """)

    with pytest.raises(ActivityStorageError, match="database error"):
        store.save_checkpoint(1001, state)

    assert len(state.pending) == 1
    assert store.load_account(1001) == decode_runtime_state(runtime_payload)

    store.database.connection.execute("DROP TRIGGER reject")
    store.save_checkpoint(1001, state)

    assert not state.pending
    assert store.load_account(1001) == state

def test_lower_threshold_requeues_process_without_elapsed_time(
    store: ActivityStore, runtime_payload: dict[str, Any],
) -> None:
    state = decode_runtime_state(runtime_payload)
    process = state.prc_runs[0]
    process.reported = False
    store.save(1001, state)
    assert tuple(store.iter_pending(1001)) == (state.sess_runs[0].build_snapshot(),)
    AccountRuntime(1001, state).create_process_records((), process.duration, process.observed_at)
    store.save(1001, state)
    assert process.build_snapshot() in store.iter_pending(1001)

def test_late_acknowledgement_does_not_remove_new_revision(
    store: ActivityStore, runtime_payload: dict[str, Any],
) -> None:
    state = decode_runtime_state(runtime_payload)
    session = state.sess_runs[0]
    session.revision = 7
    store.save(1001, state)
    session.advance(session.observed_at + 1, 1)
    store.save(1001, state)

    assert not store.acknowledge(1001, session.run_ident, 7)
    assert store.acknowledge_batch(1001, [(session.run_ident, 8), (state.prc_runs[0].run_ident, 1)]) == 2
    assert not store.acknowledge(1001, session.run_ident, 8)

    store.save(1001, state)

    assert not list(store.iter_pending(1001))
    assert store.load_account(1001) == state

    ending = state.sess_runs.pop().finish(session.observed_at, Actor.USER)
    state.pending.append(ending)
    store.save(1001, state)

    assert list(store.iter_pending(1001)) == [ending]
    assert store.acknowledge(1001, ending.ident, ending.revision)
    assert store.get_record(1001, ending.ident) is None

def test_active_run_requeues_after_ack_and_stays_blocked_after_rejection(
    store: ActivityStore, runtime_payload: dict[str, Any],
) -> None:
    state = decode_runtime_state(runtime_payload)
    state.prc_runs.clear()
    session = state.sess_runs[0]
    store.save(1001, state)
    assert store.acknowledge(1001, session.run_ident, session.revision)

    for _ in range(2):
        session.advance(session.observed_at + 5, 5)
        store.save(1001, state)
        assert list(store.iter_pending(1001)) == [session.build_snapshot()]

    assert store.quarantine(1001, session.run_ident, session.revision)
    session.advance(session.observed_at + 5, 5)
    store.save(1001, state)

    notice, = store.iter_pending(1001)
    assert isinstance(notice, RecoveryNotice)
    assert store.get_record(1001, session.run_ident) == session.build_snapshot()
    assert store.load_account(1001) == state

def test_replacement_defers_child_links_until_lookup(store: ActivityStore, runtime_payload: dict[str, Any]) -> None:
    state = decode_runtime_state(runtime_payload)
    store.save(1001, state)
    before = state.sess_runs[0].build_snapshot()
    newer = before.model_copy(update={"ident": uuid4(), "segments": ((110, 125),), "started": 110})

    assert not store.replace_restored(1001, before.ident, 99, newer, state=state)
    assert store.replace_restored(1001, before.ident, 1, newer, state=state)
    assert store.load_account(1001) == state
    assert state.sess_runs[0].duration == 15
    assert state.prc_runs[0].session_ident == before.ident
    assert store.get_recovery_point(1001, state.prc_runs[0].run_ident) == (1, 1, newer.ident)
    assert store.get_record(1001, before.ident) is None

def test_rejected_record_generates_one_notice(store: ActivityStore, runtime_payload: dict[str, Any]) -> None:
    state = decode_runtime_state(runtime_payload)
    session = state.sess_runs[0]
    store.save(1001, state)

    assert store.quarantine(1001, session.run_ident, session.revision)
    assert not store.quarantine(1001, session.run_ident, session.revision)

    notice, application = store.iter_pending(1001)
    assert isinstance(notice, RecoveryNotice)
    assert notice.reason == "conflict"
    assert application == state.prc_runs[0].build_snapshot()
    assert store.get_record(1001, session.run_ident) == session.build_snapshot()

def test_corrupt_delivery_during_sync_does_not_block_healthy_runs(
    store: ActivityStore, runtime_payload: dict[str, Any],
) -> None:
    state = decode_runtime_state(runtime_payload)
    state.pending.append(state.prc_runs.pop().finish(1790845519, Actor.USER))
    state.wnds.clear()
    store.save(1001, state)
    store.database.connection.execute("UPDATE activity SET payload=CAST(x'FF' AS TEXT) WHERE finished=1")

    session = state.sess_runs[0].build_snapshot()
    assert tuple(store.iter_pending(1001)) == (session,)
    notice, run = store.iter_pending(1001)

    assert isinstance(notice, RecoveryNotice)
    assert notice.reason == "corrupt"
    assert run == session

def test_second_owner_cannot_overwrite_newer_spending(tmp_path: Path, runtime_payload: dict[str, Any]) -> None:
    state = decode_runtime_state(runtime_payload)
    owner = ActivityStore.open(tmp_path)
    try:
        owner.save(1001, state)

        with pytest.raises(ActivityStorageError, match="already in use"):
            ActivityStore.open(tmp_path)

        state.occurrences[0].sessions[0].spent += 50
        owner.save(1001, state)

    finally:
        owner.close()

    reopened = ActivityStore.open(tmp_path)
    try:
        assert reopened.load_account(1001) == state

    finally:
        reopened.close()
