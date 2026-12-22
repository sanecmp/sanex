"""Tests for one complete sanea synchronization exchange."""

import json
from types import SimpleNamespace
from typing import Any
from unittest.mock import AsyncMock

import pytest
from sanelib.protocol import parse_sync_request

from sanex.exceptions import SyncTransportError
from sanex.sync.client import LogUploadResult
from sanex.sync.discovery import SaneaEndpoint
from sanex.sync.exchange import SyncExchange, SyncSnapshot
from sanex.sync.protocol import parse_sync_response


@pytest.mark.asyncio
@pytest.mark.parametrize("lost", [True, False])
async def test_exchange_runs_channels_in_order_and_executes_accepted_commands(
    lost: bool,
    sync_payload: dict[str, Any],
) -> None:
    request = parse_sync_request(json.dumps(sync_payload["request"]))
    response = parse_sync_response(json.dumps(sync_payload["response"]))
    calls: list[str] = []

    class State:
        async def prepare(self) -> SyncSnapshot:
            calls.append("prepare")
            return SyncSnapshot(request, b"tail\n")

        async def accept_control(
            self,
            received_snapshot: SyncSnapshot,
            received: object,
        ) -> None:
            assert received_snapshot.request == request
            assert received == response
            calls.append("control")

        async def send_activity(self, transport: object, url: str) -> None:
            assert transport is client
            assert url == "https://192.0.2.10:8443"
            calls.append("activity")

            if lost:
                raise SyncTransportError("activity", OSError("lost"))

        async def finish(self) -> None:
            calls.append("finish")

    client = SimpleNamespace(
        sync=AsyncMock(side_effect=lambda *arguments: calls.append("sync") or response),
        upload_log=AsyncMock(
            side_effect=lambda *arguments: calls.append("log") or LogUploadResult.SAVED,
        ),
    )
    discovery = SimpleNamespace(
        discover=AsyncMock(
            side_effect=lambda: calls.append("discover")
            or SaneaEndpoint("192.0.2.10", 8_443)
        ),
    )

    exchange = SyncExchange(State(), client, discovery)

    if lost:

        with pytest.raises(SyncTransportError, match="lost"):
            await exchange.run()

    else:
        assert await exchange.run()

    assert calls == ["prepare", "discover", "sync", "control", "log", "activity", "finish"]

@pytest.mark.asyncio
async def test_exchange_stops_before_http_when_sanea_is_not_found(
    sync_payload: dict[str, Any],
) -> None:
    request = parse_sync_request(json.dumps(sync_payload["request"]))
    state = SimpleNamespace(
        prepare=AsyncMock(return_value=SyncSnapshot(request, b"")),
    )
    client = SimpleNamespace(sync=AsyncMock())
    discovery = SimpleNamespace(discover=AsyncMock(return_value=None))

    successful = await SyncExchange(state, client, discovery).run()

    assert not successful
    state.prepare.assert_awaited_once_with()
    client.sync.assert_not_awaited()
