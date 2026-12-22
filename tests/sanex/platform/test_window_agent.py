"""Tests for the private root-to-window-agent transport."""

import asyncio
from collections.abc import Callable
from unittest.mock import Mock

import pytest

from sanex.exceptions import WindowAgentError
from sanex.model.session import LoginSession, SessionState, SessionType
from sanex.model.window import AtspiWindow, AtspiWindowSnapshot, WindowRole
from sanex.model.window_agent import WindowsRequest, encode_request
from sanex.platform.window_agent import (
    WindowAgentClient,
    WindowAgentPool,
    WindowAgentServer,
    write_frame,
)
from tests.sanex.resource_fakes import MemoryWriter


class FakeBackend:
    def __init__(self, windows: tuple[AtspiWindow, ...]) -> None:
        self.snapshot = AtspiWindowSnapshot(windows=windows)
        self.closed: list[AtspiWindow] = []
        self.read_count = 0

    async def read_windows(self) -> AtspiWindowSnapshot:
        self.read_count += 1
        return self.snapshot

    async def close_window(self, window: AtspiWindow) -> bool:
        self.closed.append(window)
        return True

def login_session(uid: int = 1001, ident: str = "3") -> LoginSession:
    return LoginSession(
        ident=ident,
        uid=uid,
        login="child",
        path=f"/session/{ident}",
        started=1_790_842_334,
        type=SessionType.WAYLAND,
        state=SessionState.ACTIVE,
        active=True,
        idle=False,
        locked=False,
    )

def sample_window() -> AtspiWindow:
    return AtspiWindow(
        bus=":1.188",
        path="/org/a11y/atspi/accessible/124",
        pid=6443,
        title="Synthetic window",
        role=WindowRole.FRAME,
    )

@pytest.mark.asyncio
async def test_client_and_server_exchange_snapshot_and_close_request(
    stream_pair: Callable[[], tuple[asyncio.StreamReader, MemoryWriter, asyncio.StreamReader, MemoryWriter]],
) -> None:
    root_reader, root_writer, agent_reader, agent_writer = stream_pair()
    window = sample_window()
    backend = FakeBackend((window,))
    server = WindowAgentServer("3", backend, agent_reader, agent_writer)
    task = asyncio.create_task(server.serve())
    client = WindowAgentClient(1001, "3", root_reader, root_writer)

    await client.wait_ready()

    assert backend.read_count == 0

    snapshot = await client.read_windows(login_session())
    accepted = await client.close_window(1001, "3", window)
    await client.close()
    await task
    agent_writer.close()
    await agent_writer.wait_closed()

    assert snapshot.windows == (window,)
    assert accepted
    assert backend.closed == [window]

@pytest.mark.asyncio
async def test_pool_rejects_uid_mismatch_without_using_agent_channel(
    stream_pair: Callable[[], tuple[asyncio.StreamReader, MemoryWriter, asyncio.StreamReader, MemoryWriter]],
) -> None:
    root_reader, root_writer, _agent_reader, agent_writer = stream_pair()
    client = WindowAgentClient(1001, "3", root_reader, root_writer)
    pool = WindowAgentPool()
    pool.add(client)

    with pytest.raises(WindowAgentError, match="does not match 1002"):
        await pool.read_windows(login_session(uid=1002))

    await client.close()
    agent_writer.close()
    await agent_writer.wait_closed()

@pytest.mark.parametrize("failure_type", [BrokenPipeError, ConnectionResetError])
@pytest.mark.parametrize("phase", ["write", "drain"])
@pytest.mark.asyncio
async def test_server_finishes_when_peer_disconnects_before_response(
    stream_pair: Callable[[], tuple[asyncio.StreamReader, MemoryWriter, asyncio.StreamReader, MemoryWriter]],
    monkeypatch: pytest.MonkeyPatch, failure_type: type[ConnectionError], phase: str,
) -> None:
    _root_reader, root_writer, agent_reader, agent_writer = stream_pair()
    backend = FakeBackend((sample_window(),))
    server = WindowAgentServer("3", backend, agent_reader, agent_writer)
    failure = failure_type("peer disconnected")

    if phase == "write":
        monkeypatch.setattr(agent_writer, "write", Mock(side_effect=failure))

    else:
        agent_writer.failure = failure

    await write_frame(root_writer, encode_request(WindowsRequest(ident=1, op="windows", sess_ident="3")))
    await server.serve()

    assert backend.read_count == 1
    root_writer.close()
    agent_writer.close()

@pytest.mark.asyncio
async def test_server_finishes_when_reading_a_reset_channel(
    stream_pair: Callable[[], tuple[asyncio.StreamReader, MemoryWriter, asyncio.StreamReader, MemoryWriter]],
) -> None:
    _root_reader, root_writer, agent_reader, agent_writer = stream_pair()
    agent_reader.set_exception(ConnectionResetError("peer disconnected"))
    server = WindowAgentServer("3", FakeBackend(()), agent_reader, agent_writer)

    await server.serve()

    root_writer.close()
    agent_writer.close()

@pytest.mark.parametrize("failure", [OSError("bad descriptor"), RuntimeError("transport bug")])
@pytest.mark.asyncio
async def test_server_does_not_hide_other_transport_failures(
    stream_pair: Callable[[], tuple[asyncio.StreamReader, MemoryWriter, asyncio.StreamReader, MemoryWriter]],
    failure: Exception,
) -> None:
    _root_reader, root_writer, agent_reader, agent_writer = stream_pair()
    agent_writer.failure = failure
    server = WindowAgentServer("3", FakeBackend(()), agent_reader, agent_writer)
    await write_frame(root_writer, encode_request(WindowsRequest(ident=1, op="windows", sess_ident="3")))
    expected = WindowAgentError if isinstance(failure, OSError) else RuntimeError

    with pytest.raises(expected, match=f"{failure}"):
        await server.serve()

    root_writer.close()
    agent_writer.close()
