"""Delivery across failures, concurrent observations and offline restore."""

import asyncio
from collections.abc import Iterator
from contextlib import closing
from pathlib import Path
from unittest.mock import AsyncMock, patch
from uuid import uuid4

import pytest
from sanelib.protocol import (
    ActivityBatch,
    ActivityLookup,
    ActivityLookupResult,
    ActivityReceipt,
    ActivityResult,
    Actor,
    RecoveryNotice,
    SessionSnapshot,
)

from sanex.accounting.runtime import AccountRuntime
from sanex.exceptions import ActivityStorageError, SyncHttpStatusError, SyncTransportError
from sanex.model.state import ProcessRun, RuntimeState, SessionRun
from sanex.storage.activity import ActivityStore
from sanex.storage.backup import backup_database
from sanex.sync.activity import ActivitySender

UID = 1001
URL = "https://192.0.2.10:8443"
pytestmark = pytest.mark.asyncio

@pytest.fixture
def store(tmp_path: Path) -> Iterator[ActivityStore]:

    with closing(ActivityStore.open(tmp_path)) as store:
        yield store

@pytest.fixture
def state() -> RuntimeState:
    run = SessionRun(
        run_ident=uuid4(), revision=7, started=10, observed_at=20, segments=[(10, 20)], duration=10,
        sess_ident="session", terminate_requested=None, break_duration=0,
    )
    return RuntimeState(
        config_ident=1, boot_ident="boot", wnd_seq=0, break_till=None, sess_runs=[run],
        prc_runs=[], wnds=[], occurrences=[],
    )

def receipt(batch: ActivityBatch, status: str) -> ActivityReceipt:
    return ActivityReceipt(results=tuple(
        ActivityResult(ident=item.ident, revision=item.revision, status=status) for item in batch.records
    ))

async def test_loss_cancellation_and_late_receipt(store: ActivityStore, state: RuntimeState) -> None:
    store.save(UID, state)
    store.save(UID + 1, state)
    lock = asyncio.Lock()
    enabled = True
    sender = ActivitySender(store, lock, lambda uid: state, lambda uid: enabled)
    client = AsyncMock()
    session = state.sess_runs[0]
    snapshot = session.build_snapshot()

    for failure in (SyncTransportError("activity", OSError()), asyncio.CancelledError()):
        client.upload_activity.side_effect = failure

        with pytest.raises(type(failure)):
            await sender.send_pending(client, URL, UID)

        assert list(store.iter_pending(UID)) == [snapshot]

    async def confirm_old(url: str, uid: int, batch: ActivityBatch) -> ActivityReceipt:
        assert url == URL
        assert uid == UID
        assert not lock.locked()
        assert batch.records == (snapshot,)
        session.advance(21, 1)
        store.save(uid, state)
        return receipt(batch, "duplicate")

    client.upload_activity.side_effect = confirm_old
    await sender.send_pending(client, URL, UID)
    assert list(store.iter_pending(UID)) == [session.build_snapshot()]
    assert list(store.iter_pending(UID + 1)) == [snapshot]
    assert session.revision == 8

    async with lock:
        sending = asyncio.create_task(sender.send_pending(client, URL, UID))
        await asyncio.sleep(0)
        enabled = False

    await sending
    assert client.upload_activity.await_count == 3
    enabled = True
    client.upload_activity.side_effect = lambda url, uid, batch: receipt(batch, "stored")
    await sender.send_pending(client, URL, UID)
    assert not list(store.iter_pending(UID))
    assert store.load_account(UID) == state

@pytest.mark.parametrize("limit", ["count", "bytes"])
async def test_bounded_batches_and_oversize_isolation(
    store: ActivityStore, state: RuntimeState, monkeypatch: pytest.MonkeyPatch, limit: str,
) -> None:
    session = state.sess_runs[0]
    session.sess_ident = "x" * 1500
    notices = [RecoveryNotice(ident=uuid4(), reason="reset", timestamp=10) for _ in range(5)]
    state.pending.extend(notices)
    store.save(UID, state)
    client = AsyncMock()
    sender = ActivitySender(store, asyncio.Lock(), lambda uid: state, lambda uid: True)
    client.upload_activity.side_effect = lambda url, uid, batch: receipt(batch, "stored")

    if limit == "count":
        monkeypatch.setattr("sanex.sync.activity.MAX_ACTIVITY_RECORDS", 2)

    else:
        size = len(ActivityBatch(records=tuple(notices[:2])).model_dump_json().encode())
        monkeypatch.setattr("sanex.sync.activity.MAX_ACTIVITY_PACKET_SIZE", size)

    await sender.send_pending(client, URL, UID)
    batches = [call.args[2] for call in client.upload_activity.await_args_list]
    assert [len(batch.records) for batch in batches] == [2, 2, 2 if limit == "count" else 1]
    assert store.get_record(UID, session.run_ident) == session.build_snapshot()

    if limit == "bytes":
        notice, = store.iter_pending(UID)
        assert notice.reason == "oversize"
        await sender.send_pending(client, URL, UID)

    assert not list(store.iter_pending(UID))

@pytest.mark.parametrize("status", ["stale", "conflict"])
async def test_conflict_does_not_loop(store: ActivityStore, state: RuntimeState, status: str) -> None:
    store.save(UID, state)
    client = AsyncMock()
    session = state.sess_runs[0]
    client.upload_activity.side_effect = lambda url, uid, batch: receipt(batch, status)
    client.lookup_activity.return_value = ActivityLookupResult(
        ident=session.run_ident,
        record=session.build_snapshot().model_copy(update={"sess_ident": "unrelated", "revision": 8}),
    )
    sender = ActivitySender(store, asyncio.Lock(), lambda uid: state, lambda uid: True)
    await sender.send_pending(client, URL, UID)
    assert client.lookup_activity.await_count == int(status == "stale")
    notice, = store.iter_pending(UID)
    assert notice.reason == "conflict"
    assert store.get_record(UID, session.run_ident) == session.build_snapshot()
    await sender.send_pending(client, URL, UID)
    assert not list(store.iter_pending(UID))

@pytest.mark.parametrize("server", ["missing", "newer", "older", "completed"])
async def test_restore_does_not_replay_backup_or_discard_unsent_usage(
    tmp_path: Path, state: RuntimeState, server: str,
) -> None:

    with closing(ActivityStore.open(tmp_path)) as original:
        original.save(UID, state)
        path = original.database.path
        backup_database(path)

    path.unlink()

    with closing(ActivityStore.open(tmp_path, uids=(UID,))) as store:
        restored = store.load_account(UID)
        session = restored.sess_runs[0]
        copied = session.build_snapshot()
        session.interrupt()
        session.advance(105, 5)
        store.save(UID, restored)
        lock = asyncio.Lock()
        sender = ActivitySender(store, lock, lambda uid: restored, lambda uid: True)
        client = AsyncMock()
        client.lookup_activity.side_effect = SyncTransportError("lookup", OSError("offline"))

        with pytest.raises(SyncTransportError, match="offline"):
            await sender.send_pending(client, URL, UID)

        assert store.get_recovery_point(UID, session.run_ident) == (1, 7, None)

        async def lookup(url: str, uid: int, request: ActivityLookup) -> ActivityLookupResult:
            assert not lock.locked()
            assert request.ident == copied.ident
            session.advance(110, 5)
            remote = None

            if server == "older":
                remote = copied.model_copy(update={"revision": 6, "observed_at": 15, "segments": ((10, 15),)})

            elif server != "missing":
                remote = copied.model_copy(update={"revision": 9, "observed_at": 30, "segments": ((10, 30),)})

                if server == "completed":
                    remote = remote.model_copy(update={"finished": 30, "actor": Actor.USER})

            return ActivityLookupResult(ident=request.ident, record=remote)

        client.lookup_activity.side_effect = lookup
        client.upload_activity.side_effect = lambda url, uid, batch: receipt(batch, "stored")
        await sender.send_pending(client, URL, UID)
        assert store.get_recovery_point(UID, session.run_ident) is None
        assert store.load_account(UID) == restored
        assert session.segments[-1] == (100, 110)

        if server == "completed":
            assert session.run_ident != copied.ident
            assert session.duration == 10

        else:
            assert session.run_ident == copied.ident
            assert session.duration == (30 if server == "newer" else 20)

            if server == "newer":
                assert session.revision > 9

        await sender.send_pending(client, URL, UID)
        assert not list(store.iter_pending(UID))
        sent = [record for call in client.upload_activity.await_args_list for record in call.args[2].records]
        assert [record for record in sent if isinstance(record, SessionSnapshot)] == [session.build_snapshot()]
        assert [record.reason for record in sent if isinstance(record, RecoveryNotice)] == ["restored"]

@pytest.mark.parametrize(("reported", "closed_here", "closed_there"), [
    (True, False, True), (False, False, True), (True, True, True), (True, False, False),
])
async def test_restored_application_follows_renewed_session_in_one_exchange(
    tmp_path: Path, state: RuntimeState, reported: bool, closed_here: bool, closed_there: bool,
) -> None:
    session = state.sess_runs[0]
    state.prc_runs.append(ProcessRun(
        run_ident=uuid4(), session_ident=session.run_ident, group_ident="app", sess_ident=session.sess_ident,
        prc_name="editor", exe="/editor", started=10, observed_at=20, segments=[(10, 20)],
        duration=10, reported=reported, wnds=[],
    ))
    remote = {
        run.run_ident: run.build_snapshot(finished=20, actor=Actor.USER).model_copy(update={"revision": 8})
        for run in (session, state.prc_runs[0])
    }

    if not closed_there:
        process = state.prc_runs[0]
        remote[process.run_ident] = process.build_snapshot()

    with closing(ActivityStore.open(tmp_path)) as original:
        original.save(UID, state)
        path = original.database.path
        backup_database(path)

    path.unlink()

    with closing(ActivityStore.open(tmp_path, uids=(UID,))) as store:
        restored = store.load_account(UID)

        for run in (restored.sess_runs[0], restored.prc_runs[0]):
            run.interrupt()
            run.advance(110, 10)

        if closed_here:
            restored.pending.append(restored.prc_runs.pop().finish(110, Actor.USER))

        store.save(UID, restored)
        client = AsyncMock()
        client.lookup_activity.side_effect = lambda url, uid, request: ActivityLookupResult(
            ident=request.ident, record=remote[request.ident],
        )
        client.upload_activity.side_effect = lambda url, uid, batch: receipt(batch, "stored")
        sender = ActivitySender(store, asyncio.Lock(), lambda uid: restored, lambda uid: True)
        await sender.send_pending(client, URL, UID)

        assert not list(store.iter_pending(UID))
        assert store.load_account(UID) == restored
        sent = client.upload_activity.call_args.args[2].records
        assert len(sent) == 2 + int(reported)
        assert restored.sess_runs[0].run_ident not in remote
        assert restored.sess_runs[0].duration == 10
        application = (
            next(item for item in sent if item.kind == "application")
            if reported else restored.prc_runs[0].build_snapshot()
        )
        assert application.session_ident == (restored.sess_runs[0].run_ident if closed_there else session.run_ident)
        assert (application.ident not in remote) == closed_there
        assert application.segments[-1] == (100, 110)

        if not reported:
            run = restored.prc_runs[0]
            run.advance(120, 10)
            AccountRuntime(UID, restored).create_process_records((), 15, 120)
            store.save(UID, restored)
            await sender.send_pending(client, URL, UID)
            assert client.upload_activity.call_args.args[2].records == (run.build_snapshot(),)

@pytest.mark.parametrize("finished", [False, True])
async def test_second_restore_after_upload_does_not_repeat_offline_usage(
    tmp_path: Path, state: RuntimeState, finished: bool,
) -> None:
    session = state.sess_runs[0]
    snapshot = session.build_snapshot()
    remote = {session.run_ident: snapshot}

    if finished:
        remote[session.run_ident] = snapshot.model_copy(update={"revision": 8, "finished": 20, "actor": Actor.USER})

    with closing(ActivityStore.open(tmp_path)) as store:
        store.save(UID, state)
        path = store.database.path
        backup_database(path)

    def upload(url: str, uid: int, batch: ActivityBatch) -> ActivityReceipt:
        remote.update((item.ident, item) for item in batch.records if isinstance(item, SessionSnapshot))
        return receipt(batch, "stored")

    client = AsyncMock()
    client.lookup_activity.side_effect = lambda url, uid, request: ActivityLookupResult(
        ident=request.ident, record=remote.get(request.ident),
    )
    client.upload_activity.side_effect = upload

    for expected in (20, 30):
        path.unlink()

        with closing(ActivityStore.open(tmp_path, uids=(UID,))) as store:
            restored = store.load_account(UID)
            run = restored.sess_runs[0]
            run.interrupt()
            # Identical calendar spans are legitimate after a wall clock correction.
            run.advance(110, 10)
            store.save(UID, restored)
            backup_database(path)
            sender = ActivitySender(store, asyncio.Lock(), lambda uid, restored=restored: restored, lambda uid: True)
            await sender.send_pending(client, URL, UID)

            assert sum(end - start for row in remote.values() for start, end in row.segments) == expected
            assert len(remote) == 1 + int(finished)

async def test_finish_after_restore_uses_last_confirmed_observation(tmp_path: Path, state: RuntimeState) -> None:
    session = state.sess_runs[0]
    remote = session.build_snapshot().model_copy(update={"revision": 9, "observed_at": 140, "segments": ((10, 140),)})

    with closing(ActivityStore.open(tmp_path)) as store:
        store.save(UID, state)
        path = store.database.path
        backup_database(path)

    path.unlink()

    with closing(ActivityStore.open(tmp_path, uids=(UID,))) as store:
        restored = store.load_account(UID)
        run = restored.sess_runs.pop()
        restored.pending.append(run.finish(run.observed_at, Actor.UNKNOWN))
        store.save(UID, restored)
        client = AsyncMock()
        client.lookup_activity.return_value = ActivityLookupResult(ident=remote.ident, record=remote)
        client.upload_activity.side_effect = lambda url, uid, batch: receipt(batch, "stored")
        sender = ActivitySender(store, asyncio.Lock(), lambda uid: restored, lambda uid: True)
        await sender.send_pending(client, URL, UID)

        sent, = (item for item in client.upload_activity.call_args.args[2].records if isinstance(item, SessionSnapshot))
        assert sent.finished == sent.observed_at == remote.observed_at
        assert sent.segments == remote.segments

async def test_restored_application_waits_for_threshold_before_upload(tmp_path: Path, state: RuntimeState) -> None:
    process = ProcessRun(
        run_ident=uuid4(), session_ident=None, group_ident="app", sess_ident="3", prc_name="editor", exe="/editor",
        started=10, observed_at=13, segments=[(10, 13)], duration=3, reported=False, wnds=[],
    )
    state.prc_runs.append(process)
    remote = process.build_snapshot().model_copy(update={"revision": 3, "observed_at": 25, "segments": ((10, 25),)})

    with closing(ActivityStore.open(tmp_path)) as store:
        store.save(UID, state)
        path = store.database.path
        backup_database(path)

    path.unlink()

    with closing(ActivityStore.open(tmp_path, uids=(UID,))) as store:
        restored = store.load_account(UID)
        client = AsyncMock()
        client.lookup_activity.side_effect = lambda url, uid, request: ActivityLookupResult(
            ident=request.ident, record=remote if request.ident == remote.ident else None,
        )
        client.upload_activity.side_effect = lambda url, uid, batch: receipt(batch, "stored")
        sender = ActivitySender(store, asyncio.Lock(), lambda uid: restored, lambda uid: True)
        await sender.send_pending(client, URL, UID)
        assert client.lookup_activity.await_count == 2
        assert all(item.ident != remote.ident for item in client.upload_activity.call_args.args[2].records)

        run = restored.prc_runs[0]
        run.interrupt()
        run.advance(110, 10)
        AccountRuntime(UID, restored).create_process_records((), 5, 110)
        store.save(UID, restored)
        await sender.send_pending(client, URL, UID)

        assert run.segments == [(10, 25), (100, 110)]
        assert run.revision > remote.revision
        assert not list(store.iter_pending(UID))

async def test_failed_recovery_backup_defers_upload_across_restarts(tmp_path: Path, state: RuntimeState) -> None:

    with closing(ActivityStore.open(tmp_path)) as store:
        store.save(UID, state)
        path = store.database.path
        backup_database(path)

    path.unlink()
    client = AsyncMock()
    session = state.sess_runs[0]
    client.lookup_activity.return_value = ActivityLookupResult(ident=session.run_ident, record=session.build_snapshot())
    client.upload_activity.side_effect = lambda url, uid, batch: receipt(batch, "stored")

    for _ in range(2):

        with closing(ActivityStore.open(tmp_path, uids=(UID,))) as store:
            restored = store.load_account(UID)
            sender = ActivitySender(store, asyncio.Lock(), lambda uid, restored=restored: restored, lambda uid: True)

            assert not store.can_flush((UID,))

            with patch("sanex.storage.activity.backup_database", side_effect=OSError("disk full")):

                with pytest.raises(ActivityStorageError, match="Cannot create accounting backup"):
                    await sender.send_pending(client, URL, UID)

            client.upload_activity.assert_not_awaited()

    with closing(ActivityStore.open(tmp_path, uids=(UID,))) as store:
        restored = store.load_account(UID)
        sender = ActivitySender(store, asyncio.Lock(), lambda uid: restored, lambda uid: True)
        await sender.send_pending(client, URL, UID)

        client.lookup_activity.assert_awaited_once()
        client.upload_activity.assert_awaited_once()
        assert not list(store.iter_pending(UID))

async def test_rejected_lookup_does_not_block_other_records(tmp_path: Path, state: RuntimeState) -> None:

    with closing(ActivityStore.open(tmp_path)) as store:
        store.save(UID, state)
        path = store.database.path
        backup_database(path)

    path.unlink()

    with closing(ActivityStore.open(tmp_path, uids=(UID,))) as store:
        restored = store.load_account(UID)
        sender = ActivitySender(store, asyncio.Lock(), lambda uid: restored, lambda uid: True)
        client = AsyncMock()
        client.lookup_activity.side_effect = SyncHttpStatusError("activity", 413)
        client.upload_activity.side_effect = lambda url, uid, batch: receipt(batch, "stored")
        await sender.send_pending(client, URL, UID)

        batch = client.upload_activity.call_args.args[2]
        assert {notice.reason for notice in batch.records} == {"restored", "oversize"}
        assert store.get_record(UID, restored.sess_runs[0].run_ident) == state.sess_runs[0].build_snapshot()
