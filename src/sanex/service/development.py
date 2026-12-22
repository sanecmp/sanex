"""Safe foreground composition for same-account development."""

import os
import pwd
from collections.abc import Callable, Mapping
from dataclasses import dataclass, field
from pathlib import Path

from sanelib.protocol import DiscoveredAccount

from ..exceptions import ServiceError
from ..model.session import LoginSession
from ..model.window import AtspiWindow, AtspiWindowSnapshot
from ..platform.desktop_windows import DesktopWindowClient
from ..platform.logind import LogindClient
from ..storage.config import ConfigStore
from ..storage.pki import PkiPaths, RegistrationPkiStore
from ..sync.discovery import DISCOVERY_PORT, SaneaDiscovery
from ..sync.log import TechnicalLog
from ..sync.registration import RegistrationService
from .daemon import SanexService, SanexServiceFactory


@dataclass(frozen=True, slots=True)
class DevelopmentPaths:
    """All sanex development state derived from one isolated root."""

    root: Path

    @property
    def config(self) -> Path:
        return self.pki / "config.json"

    @property
    def pki(self) -> Path:
        return self.root / "config" / "pki"

    @property
    def pending_pki(self) -> Path:
        return self.root / "config" / "pending-pki"

    @property
    def accounts(self) -> Path:
        return self.root / "state" / "accounts"

    @property
    def commands(self) -> Path:
        return self.root / "state" / "commands.json"

    @property
    def log(self) -> Path:
        return self.root / "sanex.log"

    @property
    def indicator_socket(self) -> Path:
        return self.root / "run" / "indicator.sock"

@dataclass(frozen=True, slots=True)
class CurrentAccountDiscovery:
    """Report only the account that started the development process."""

    uid: int = field(default_factory=os.getuid)

    async def discover(self) -> tuple[DiscoveredAccount, ...]:
        """Describe only the account running this development process."""
        record = pwd.getpwuid(self.uid)
        login = record.pw_name
        display_name = record.pw_gecos.partition(",")[0].strip() or login
        return (
            DiscoveredAccount(
                uid=self.uid,
                login=login,
                name=display_name,
            ),
        )

@dataclass(slots=True)
class CurrentSessionLogind:
    """Expose only the invoking user's current graphical login session."""

    client: LogindClient = field(default_factory=LogindClient)
    uid: int = field(default_factory=os.getuid)
    session_ident: str | None = None

    async def connect(self) -> None:
        """Connect the underlying logind client."""
        await self.client.connect()

    def close(self) -> None:
        """Disconnect the underlying logind client."""
        self.client.close()

    async def start_sleep_monitoring(self) -> None:
        """Subscribe to suspend and resume notifications."""
        await self.client.start_sleep_monitoring()

    async def stop_sleep_monitoring(self) -> None:
        """Release the suspend and resume subscription."""
        await self.client.stop_sleep_monitoring()

    async def wait_for_sleep_change(self) -> bool:
        """Wait for the next suspend or resume notification."""
        return await self.client.wait_for_sleep_change()

    async def read_sessions(self) -> tuple[LoginSession, ...]:
        """Read the current account session and reject ambiguous matches."""
        sessions = await self.client.read_sessions()
        current = tuple(session for session in sessions if self._is_current(session))

        if len(current) > 1:
            raise ServiceError("development mode found multiple current sessions")

        return current

    async def terminate(self, ident: str) -> None:
        """Reject session termination in safe development mode."""
        raise ServiceError("session termination is disabled in development mode")

    def _is_current(self, session: LoginSession) -> bool:

        if session.uid != self.uid:
            return False

        session_ident = self.session_ident

        if session_ident is not None:
            return session.ident == session_ident

        return session.active

@dataclass(slots=True)
class CurrentSessionWindows:
    """Observe the invoking session directly without a privileged child agent."""

    client: DesktopWindowClient = field(default_factory=DesktopWindowClient)
    uid: int = field(default_factory=os.getuid)
    session_ident: str | None = None
    _connected: bool = field(default=False, init=False, repr=False)
    _sessions: frozenset[str] = field(default_factory=frozenset, init=False, repr=False)

    async def reconcile(self, sessions: tuple[LoginSession, ...]) -> None:
        """Connect accessibility only while validated current sessions exist."""

        for session in sessions:
            self._validate_session(session)

        self._sessions = frozenset(session.ident for session in sessions)

        if sessions and not self._connected:
            await self.client.connect()
            self._connected = True

        elif not sessions and self._connected:
            await self.client.close()
            self._connected = False

    async def read_windows(self, session: LoginSession) -> AtspiWindowSnapshot:
        """Read windows only for a previously reconciled current session."""
        self._validate_session(session)

        if session.ident not in self._sessions or not self._connected:
            raise ServiceError("development window source is not reconciled")

        return await self.client.read_windows()

    async def close_window(
        self,
        uid: int,
        sess_ident: str,
        window: AtspiWindow,
    ) -> bool:
        """Reject window closing in safe development mode."""
        raise ServiceError("window closing is disabled in development mode")

    async def close(self) -> None:
        """Clear observed sessions and release the accessibility connection."""
        self._sessions = frozenset()

        if self._connected:
            await self.client.close()
            self._connected = False

    def _validate_session(self, session: LoginSession) -> None:

        if session.uid != self.uid:
            raise ServiceError("development mode cannot observe another UID")

        session_ident = self.session_ident

        if session_ident is not None and session.ident != session_ident:
            raise ServiceError("development mode cannot observe another session")

@dataclass(frozen=True, slots=True)
class DevelopmentEnvironment:
    """Compose unprivileged sanex processes inside one development state root."""

    paths: DevelopmentPaths
    uid: int = field(default_factory=os.getuid)
    environment: Callable[[], Mapping[str, str]] = lambda: os.environ

    def _local_discovery(self) -> SaneaDiscovery:
        try:
            port = int(self.environment().get("SANEA_DISCOVERY_PORT", DISCOVERY_PORT))

        except ValueError as error:
            raise ServiceError("Invalid SANEA_DISCOVERY_PORT") from error

        if not 1 <= port <= 65535:
            raise ServiceError("Invalid SANEA_DISCOVERY_PORT")

        return SaneaDiscovery(port=port, targets=("127.0.0.1",))

    def create_registration(self) -> RegistrationService:
        """Compose registration with state confined to the development root."""
        paths = self.paths
        return RegistrationService(
            pki=RegistrationPkiStore(
                permanent_root=paths.pki,
                pending_root=paths.pending_pki,
                required_uid=self.uid,
            ),
            discovery=self._local_discovery(),
            accounts=CurrentAccountDiscovery(self.uid),
        )

    def create_service(self) -> SanexService:
        """Compose a service that observes only the current account and session."""
        paths = self.paths
        uid = self.uid
        session_ident = self.environment().get("XDG_SESSION_ID") or None
        logind = CurrentSessionLogind(uid=uid, session_ident=session_ident)
        windows = CurrentSessionWindows(uid=uid, session_ident=session_ident)
        factory = SanexServiceFactory(
            config_store=ConfigStore(paths.config),
            accounts_root=paths.accounts,
            pki_paths=PkiPaths(paths.pki),
            command_state_path=paths.commands,
            indicator_socket_path=paths.indicator_socket,
            indicator_socket_mode=0o600,
            account_discovery=CurrentAccountDiscovery(uid),
            discovery=self._local_discovery(),
            technical_log=TechnicalLog(paths.log),
            logind_factory=lambda: logind,
            window_agents_factory=lambda executable: windows,
            require_root=False,
            enforcement_enabled=False,
            update_enabled=False,
            sync_delay_limit=2,
        )
        return factory.create()
