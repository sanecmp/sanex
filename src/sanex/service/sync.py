"""Bridge between the synchronization worker and service-owned state."""

import asyncio
import logging
import socket
from collections.abc import Awaitable, Callable
from dataclasses import dataclass, field
from typing import TYPE_CHECKING, Protocol

from sanelib.protocol import Config, DiscoveredAccount, SyncRequest, SyncResponse

from ..exceptions import ActivityStorageError, SyncHttpStatusError, SyncProtocolError, SyncTransportError
from ..platform.accounts import AccountDiscovery
from ..sync.activity import ActivityClient, ActivitySender
from ..sync.commands import CommandStore
from ..sync.exchange import SyncSnapshot
from ..sync.log import TechnicalLog
from ..version import get_installed_version

if TYPE_CHECKING:
    from ..model.state import RuntimeState
    from ..storage.activity import ActivityStore

logger = logging.getLogger(__name__)

class SyncAccountDiscovery(Protocol):
    async def discover(self) -> tuple[DiscoveredAccount, ...] | None: ...

class SyncCommandExecutor(Protocol):
    async def run(self) -> None: ...

@dataclass(frozen=True, slots=True)
class ServiceSyncState:
    """Serialize sync mutations with accounting through the service lock."""

    config: Callable[[], Config]
    apply_config: Callable[[str | bytes | bytearray], Awaitable[bool]]
    state_lock: asyncio.Lock
    activity_store: "ActivityStore"
    command_store: CommandStore
    command_executor: SyncCommandExecutor
    state_for: Callable[[int], "RuntimeState | None"] = lambda uid: None
    accounts: SyncAccountDiscovery = field(default_factory=AccountDiscovery)
    technical_log: TechnicalLog = field(default_factory=TechnicalLog)
    hostname: Callable[[], str] = socket.gethostname
    package_version: Callable[[], str] = get_installed_version

    async def prepare(self) -> SyncSnapshot:
        """Discover accounts and freeze control data before endpoint discovery."""
        accounts, log_tail = await asyncio.gather(
            self.accounts.discover(),
            asyncio.to_thread(self.technical_log.tail),
        )

        async with self.state_lock:
            config = self.config()
            request = SyncRequest(
                hostname=self.hostname(),
                version=self.package_version(),
                config_ident=config.ident,
                accounts=accounts,
                command_results=self.command_store.results,
            )
            return SyncSnapshot(request, log_tail)

    async def accept_control(
        self,
        snapshot: SyncSnapshot,
        response: SyncResponse,
    ) -> None:
        """Apply validated config and durably reconcile commands from a 200 response."""

        if response.config is not None:
            await self.apply_config(response.config.model_dump_json())

        async with self.state_lock:
            self.command_store.accept(
                snapshot.request.command_results,
                response.commands,
            )

    async def send_activity(self, client: ActivityClient, base_url: str) -> None:
        """Apply the latest collection permissions before reading any local history."""
        def is_enabled(uid: int) -> bool:
            return any(account.uid == uid and account.collect for account in self.config().accounts)

        sender = ActivitySender(self.activity_store, self.state_lock, self.state_for, is_enabled)
        failure = None

        for account in self.config().accounts:

            if not account.collect:
                continue

            uid = account.uid

            try:

                async with self.state_lock:
                    state = self.state_for(uid)

                    if state is not None:
                        self.activity_store.save_checkpoint(uid, state)

                await sender.send_pending(client, base_url, uid)

            except (ActivityStorageError, SyncHttpStatusError, SyncProtocolError, SyncTransportError) as error:
                logger.warning("Cannot send activity for UID %d: %s", uid, type(error).__name__)
                failure = error

        if failure is not None:
            raise failure

    async def finish(self) -> None:
        """Execute commands after every synchronization channel has completed."""
        await self.command_executor.run()
