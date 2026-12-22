"""Updates over the local UMA API, including interrupted requests."""

import asyncio
from pathlib import Path
from unittest.mock import Mock
from uuid import UUID

import pytest
from sanelib.protocol import Command, CommandResult, CommandStatus
from upmyapp_client import Client, UmaConnectionError
from upmyapp_client.testing import FakeUma

from sanex.sync.commands import CommandExecutor, CommandStore
from sanex.sync.update import UpdateHandler

UPDATE = Command(ident=7, type="update", payload={"version": "1.5"})

@pytest.fixture
def store(tmp_path: Path) -> CommandStore:
    commands = CommandStore(tmp_path / "commands.json")
    commands.accept((), (UPDATE,))
    return commands

@pytest.mark.asyncio
async def test_tracks_exact_version_across_restart_and_temporary_outage(store: CommandStore) -> None:

    with FakeUma(version="1.0", available_version="2.0", other_versions=("1.5",)) as uma:
        executor = CommandExecutor(store, {"update": UpdateHandler(store, lambda: uma.version)})
        await executor.run()
        assert uma.requests == [{"action": "update", "params": {"version": "1.5", "check_only": False}}]
        assert store.pending == (UPDATE,)
        assert not store.results

        restarted = CommandStore(store.path)
        restarted.accept((), (UPDATE,))
        executor = CommandExecutor(restarted, {"update": UpdateHandler(restarted, lambda: uma.version)})
        await executor.run()
        assert restarted.pending == (UPDATE,)

        uma.complete()
        uma.is_available = False
        await executor.run()
        assert restarted.pending == (UPDATE,)

        uma.is_available = True
        await executor.run()

    assert len(uma.operations) == 1
    assert not restarted.pending
    assert CommandStore(store.path).update is None
    assert restarted.results == (CommandResult(ident=7, status=CommandStatus.DONE, error=None),)

@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("outcome", "message"),
    [
        ("cancel", "cancelled"),
        ("fail", "source_unavailable"),
        ("expired", "no longer in history"),
        ("mismatch", "did not install"),
    ],
)
async def test_requires_confirmed_installation(store: CommandStore, outcome: str, message: str) -> None:

    with FakeUma(available_version="1.5") as uma:
        executor = CommandExecutor(store, {"update": UpdateHandler(store, lambda: "1.0")})
        await executor.run()
        finish = {
            "cancel": uma.cancel,
            "fail": lambda: uma.fail("source_unavailable", "private diagnostic"),
            "expired": uma.operations.clear,
            "mismatch": uma.complete,
        }
        finish[outcome]()
        await executor.run()

    result, = store.results
    assert result.status == CommandStatus.FAILED
    assert message in result.error
    assert "private diagnostic" not in result.error
    assert not store.pending

@pytest.mark.asyncio
async def test_rejects_source_and_reports_disabled_or_missing_uma(store: CommandStore) -> None:
    handler = UpdateHandler(store, lambda: "1.0")
    invalid = Command(ident=7, type="update", payload={"version": "1.5", "index_url": "https://example.org/"})

    with FakeUma(is_available=False):
        assert "unavailable" in (await handler.run(UPDATE)).error

    with FakeUma(update_enabled=False) as uma:
        assert (await handler.run(invalid)).status == CommandStatus.FAILED
        assert not uma.requests
        assert "update_disabled" in (await handler.run(UPDATE)).error
        assert not uma.operations

@pytest.mark.asyncio
async def test_does_not_repeat_unacknowledged_submission(store: CommandStore) -> None:
    client = Mock(spec=Client, is_available=True)
    client.request_update.side_effect = UmaConnectionError("lost reply")
    handler = UpdateHandler(store, lambda: "1.0", client)

    assert "outcome unknown" in (await handler.run(UPDATE)).error
    restarted = CommandStore(store.path)
    result = await UpdateHandler(restarted, lambda: "1.5", client).run(UPDATE)

    assert result.status == CommandStatus.FAILED
    assert "outcome unknown" in result.error
    client.request_update.assert_called_once_with(version="1.5")

@pytest.mark.asyncio
async def test_stop_during_submission_saves_acknowledgement(store: CommandStore) -> None:
    loop = asyncio.get_running_loop()

    with FakeUma(available_version="1.5") as uma:
        client = Client()
        submit = client.request_update

        def stop_and_submit(*, version: str) -> UUID:
            loop.call_soon_threadsafe(task.cancel)
            return submit(version=version)

        client.request_update = stop_and_submit
        task = asyncio.create_task(UpdateHandler(store, lambda: "1.0", client).run(UPDATE))

        with pytest.raises(asyncio.CancelledError, match=r"^$"):
            await task

        uma.complete()
        restarted = CommandStore(store.path)
        result = await UpdateHandler(restarted, lambda: uma.version).run(UPDATE)

    assert result.status == CommandStatus.DONE
    assert len(uma.operations) == 1

@pytest.mark.asyncio
async def test_already_installed_and_withdrawn_commands(store: CommandStore) -> None:

    with FakeUma() as uma:
        result = await UpdateHandler(store, lambda: "1.5.0").run(UPDATE)
        assert result.status == CommandStatus.DONE
        assert not uma.requests
        await UpdateHandler(store, lambda: "1.0").run(UPDATE)
        store.accept((), ())

    assert CommandStore(store.path).update is None
