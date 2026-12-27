"""One complete discovery-led exchange with sanea."""

import logging
from dataclasses import dataclass, field
from typing import Protocol

from sanelib.protocol import SyncRequest, SyncResponse

from ..exceptions import ActivityStorageError, SyncHttpStatusError, SyncProtocolError, SyncTransportError
from .activity import ActivityClient
from .client import LogUploadResult
from .discovery import SaneaDiscovery, SaneaEndpoint

logger = logging.getLogger(__name__)

@dataclass(frozen=True, slots=True)
class SyncSnapshot:
    """Immutable local input fixed before endpoint discovery."""

    request: SyncRequest
    log_tail: bytes

class ExchangeDiscovery(Protocol):
    async def discover(self) -> SaneaEndpoint | None: ...

class ExchangeClient(ActivityClient, Protocol):
    async def sync(self, base_url: str, request: SyncRequest) -> SyncResponse: ...

    async def upload_log(self, base_url: str, content: bytes) -> LogUploadResult: ...

class ExchangeState(Protocol):
    """State-owner operations called at synchronization boundaries."""

    async def prepare(self) -> SyncSnapshot: ...

    async def accept_control(
        self,
        snapshot: SyncSnapshot,
        response: SyncResponse,
    ) -> None: ...

    async def send_activity(self, client: ActivityClient, base_url: str) -> None: ...

    async def finish(self) -> None: ...

@dataclass(frozen=True, slots=True)
class SyncExchange:
    """Run control, log and activity channels in their required order."""

    state: ExchangeState
    client: ExchangeClient
    discovery: ExchangeDiscovery = field(default_factory=SaneaDiscovery)

    async def run(self) -> bool:
        """Return whether one complete attempt reached a terminal result."""
        snapshot = await self.state.prepare()
        endpoint = await self.discovery.discover()

        if endpoint is None:
            return False

        response = await self.client.sync(endpoint.base_url, snapshot.request)
        await self.state.accept_control(snapshot, response)

        try:
            log_result = await self.client.upload_log(endpoint.base_url, snapshot.log_tail)

            if log_result is not LogUploadResult.SAVED:
                logger.error("Sanea rejected the technical log tail: %s", log_result)

            await self.state.send_activity(self.client, endpoint.base_url)

        except (ActivityStorageError, SyncHttpStatusError, SyncProtocolError, SyncTransportError):
            # A telemetry failure must not block an update command that can fix it.
            await self.state.finish()
            raise

        await self.state.finish()
        return True

    async def flush_activity(self) -> None:
        """Deliver pending observations without fetching commands or uploading logs."""
        endpoint = await self.discovery.discover()

        if endpoint is not None:
            await self.state.send_activity(self.client, endpoint.base_url)
