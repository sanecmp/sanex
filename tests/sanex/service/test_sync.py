"""Tests for the service-owned synchronization state bridge."""

import asyncio
import json
from contextlib import closing
from pathlib import Path
from types import SimpleNamespace
from typing import Any
from unittest.mock import AsyncMock

import pytest

from sanelib.protocol import ActivityReceipt, ActivityResult, Command, DiscoveredAccount, SyncRequest, decode_config

from sanex.exceptions import ActivityStorageError
from sanex.model.state import decode_runtime_state
from sanex.service.sync import ServiceSyncState
from sanex.storage.activity import ActivityStore
from sanex.sync.commands import CommandStore
from sanex.sync.exchange import SyncSnapshot
from sanex.sync.log import TechnicalLog
from sanex.sync.protocol import parse_sync_response

@pytest.mark.asyncio
async def test_prepares_and_accepts_complete_sync_state(
    tmp_path: Path,
    config_payload: dict[str, Any],
    sync_payload: dict[str, Any],
) -> None:
    config = decode_config(config_payload)
    accounts_root = tmp_path / "accounts"
    store = ActivityStore.open(accounts_root)
    commands = CommandStore(tmp_path / "commands.json")
    log_path = tmp_path / "sanex.log"
    log_path.write_bytes(b"tail\n")
    accounts = (
        DiscoveredAccount(uid=1001, login="child", name="Child"),
    )
    apply_config = AsyncMock(return_value=True)
    command_executor = SimpleNamespace(run=AsyncMock())
    state = ServiceSyncState(
        config=lambda: config,
        apply_config=apply_config,
        state_lock=asyncio.Lock(),
        activity_store=store,
        command_store=commands,
        command_executor=command_executor,
        accounts=SimpleNamespace(discover=AsyncMock(return_value=accounts)),
        technical_log=TechnicalLog(log_path),
        hostname=lambda: "child-laptop",
        package_version=lambda: "0.1.0",
    )

    snapshot = await state.prepare()

    assert snapshot.request.hostname == "child-laptop"
    assert snapshot.request.accounts == accounts
    assert snapshot.log_tail == b"tail\n"
    sync_payload["response"]["config"] = config_payload
    response = parse_sync_response(json.dumps(sync_payload["response"]))
    await state.accept_control(snapshot, response)
    assert commands.pending == response.commands

    client = AsyncMock()
    await state.send_activity(client, "https://192.0.2.10:8443")
    client.upload_activity.assert_not_awaited()
    store.close()

    await state.finish()
    command_executor.run.assert_awaited_once_with()
    apply_config.assert_awaited_once_with(response.config.model_dump_json())

@pytest.mark.asyncio
async def test_failed_config_keeps_previous_commands_and_results_until_retry(
    tmp_path: Path, config_payload: dict[str, Any], sync_payload: dict[str, Any],
) -> None:
    config = decode_config(config_payload)
    request = SyncRequest.model_validate_json(json.dumps(sync_payload["request"]))
    snapshot = SyncSnapshot(request, b"")
    config_payload["ident"] += 1
    sync_payload["response"]["config"] = config_payload
    response = parse_sync_response(json.dumps(sync_payload["response"]))
    queue = CommandStore(tmp_path / "commands.json")
    completed, = request.command_results
    pending = Command(ident=90, type="diagnostic", payload={})
    queue.accept((), (pending, Command(ident=completed.ident, type="diagnostic", payload={})))
    queue.record(completed)

    with closing(ActivityStore.open(tmp_path / "accounts")) as store:
        state = ServiceSyncState(
            config=lambda: config, apply_config=AsyncMock(side_effect=[ActivityStorageError("write rejected"), True]),
            state_lock=asyncio.Lock(), activity_store=store, command_store=queue, command_executor=AsyncMock(),
        )

        with pytest.raises(ActivityStorageError, match="write rejected"):
            await state.accept_control(snapshot, response)

        restored = CommandStore(queue.path)
        assert restored.pending == (pending,)
        assert restored.results == request.command_results

        await state.accept_control(snapshot, response)

        restored = CommandStore(queue.path)
        assert restored.pending == response.commands
        assert not restored.results

@pytest.mark.asyncio
async def test_storage_failure_for_one_account_does_not_skip_other_accounts(
    tmp_path: Path, config_payload: dict[str, Any], runtime_payload: dict[str, Any],
) -> None:
    config_payload["accounts"].append({**config_payload["accounts"][0], "uid": 1002})
    config = decode_config(config_payload)
    runtime = decode_runtime_state(runtime_payload)
    client = AsyncMock()
    client.upload_activity.return_value = ActivityReceipt(results=tuple(
        ActivityResult(ident=run.run_ident, revision=run.revision, status="stored")
        for run in (*runtime.sess_runs, *runtime.prc_runs)
    ))

    with closing(ActivityStore.open(tmp_path)) as store:
        store.database.connection.execute("""
            CREATE TRIGGER reject BEFORE INSERT ON account_state
            WHEN NEW.uid=1001 BEGIN SELECT RAISE(ABORT, 'synthetic'); END;
        """)
        state = ServiceSyncState(
            config=lambda: config, apply_config=AsyncMock(), state_lock=asyncio.Lock(), activity_store=store,
            command_store=CommandStore(tmp_path / "commands.json"), command_executor=AsyncMock(),
            state_for=lambda uid: runtime,
        )

        with pytest.raises(ActivityStorageError, match="database error"):
            await state.send_activity(client, "https://192.0.2.10:8443")

        assert store.load_account(1002) == runtime
        assert not list(store.iter_pending(1002))
