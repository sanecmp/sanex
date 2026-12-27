"""Composition and lifecycle of the root sanex system service."""

import asyncio
import logging
import os
import ssl
from collections.abc import Callable, Mapping
from dataclasses import dataclass, field
from pathlib import Path
from typing import Protocol

from sanelib.protocol import Config, SessionSnapshot

from ..accounting.app import build_application_index
from ..accounting.clock import AccountingStep, ActiveTimeClock
from ..accounting.cycle import AccountCycle
from ..accounting.runtime import AccountRuntime
from ..accounting.schedule import ScheduleResolver
from ..exceptions import ActivityStorageError, SaneaException, ServiceError, StorageError
from ..indicator.server import (
    DEFAULT_INDICATOR_SOCKET_PATH,
    IndicatorStatusServer,
)
from ..indicator.status import IndicatorStatusBuilder
from ..model.config import parse_config
from ..model.indicator import IndicatorStatus
from ..model.session import LoginSession
from ..model.state import RuntimeState
from ..platform.accounts import AccountDiscovery
from ..platform.logind import LogindClient
from ..platform.process import ProcessReader, WindowProcessResolver
from ..storage.activity import ActivityStore
from ..storage.atomic import ReplacedFileError
from ..storage.config import DEFAULT_CONFIG_PATH, ConfigStore
from ..storage.paths import DEFAULT_ACCOUNTS_STATE_ROOT
from ..storage.pki import PkiPaths
from ..sync.client import SyncHttpClient
from ..sync.commands import (
    DEFAULT_COMMAND_STATE_PATH,
    CommandExecutor,
    CommandStore,
)
from ..sync.discovery import SaneaDiscovery
from ..sync.exchange import SyncExchange
from ..sync.log import TechnicalLog
from ..sync.scheduler import SyncScheduler
from ..sync.update import UpdateHandler
from ..utils.signals import install_stop_signals, remove_signal_handlers
from ..version import get_installed_version
from .applications import create_application_resolver, get_process_rules
from .process_observation import ProcessObserver
from .runtime import RuntimeRepository
from .supervisor import AccountWalkResult, Supervisor
from .sync import ServiceSyncState
from .window_agents import WindowAgentManager

SHUTDOWN_UPLOAD_TIMEOUT = 3.0
DEFAULT_BOOT_IDENT_PATH = Path("/proc/sys/kernel/random/boot_id")
DEFAULT_WINDOW_AGENT_PATH = Path("/opt/sanex/bin/sanex-window-agent")
logger = logging.getLogger(__name__)

class ServiceWalkResult(Protocol):
    """Shared timestamp and graphical sessions from an accounting walk."""

    timestamp: int
    sessions: tuple[LoginSession, ...]
    accounts: tuple[AccountWalkResult, ...]

class ServiceSupervisor(Protocol):
    """Accounting supervisor operations used by the service loop."""

    async def walk(
        self, *, existing: bool = False, step: AccountingStep | None = None,
    ) -> ServiceWalkResult: ...

class ServiceLogind(Protocol):
    """Logind lifecycle and sleep notifications used by the service."""

    async def connect(self) -> None: ...

    async def start_sleep_monitoring(self) -> None: ...

    async def stop_sleep_monitoring(self) -> None: ...

    async def wait_for_sleep_change(self) -> bool:
        """Wait for the next suspend or resume notification."""
        ...

    def close(self) -> None: ...

class ServiceWindowAgents(Protocol):
    """Window-agent cleanup used during service shutdown."""

    async def close(self) -> None: ...

class ServiceStateSaver(Protocol):
    """Runtime-state persistence used during service shutdown."""

    def save(self, uid: int, state: RuntimeState) -> RuntimeState: ...

class ServiceSyncScheduler(Protocol):
    """Background synchronization scheduler owned by the service."""

    def request_sync(self) -> None: ...

    async def run(self, stop_requested: asyncio.Event) -> None: ...

    async def flush_activity(self) -> None: ...

class ServiceAsyncCloser(Protocol):
    """Asynchronous network resource closed during service shutdown."""

    async def close(self) -> None: ...

class ServiceIndicatorServer(Protocol):
    """Local read-only status channel owned by the service."""

    async def start(self) -> None: ...

    def publish(self, timestamp: int) -> None: ...

    async def close(self) -> None: ...

@dataclass(frozen=True, slots=True)
class AccountCycleFactory:
    """Build consistently wired account cycles for one config snapshot."""

    process_reader: ProcessReader
    terminator: LogindClient
    window_closer: WindowAgentManager
    state_store: ActivityStore
    enforcement_enabled: bool = True

    def build(
        self,
        config: Config,
        runtimes: Mapping[int, AccountRuntime],
        clock: ActiveTimeClock,
    ) -> Supervisor:
        """Share discovery across accounts, never across staged configurations."""
        applications = create_application_resolver(self.process_reader.proc_root)
        index = build_application_index(config)
        observer = ProcessObserver(self.process_reader.list_pids, applications, get_process_rules(config, index))
        resolver = WindowProcessResolver(self.process_reader, applications, observer)
        cycles = {
            account.uid: AccountCycle(
                runtime=runtimes[account.uid],
                config=config,
                process_resolver=resolver,
                terminator=self.terminator,
                window_closer=self.window_closer,
                state_saver=self.state_store,
                enforcement_enabled=self.enforcement_enabled,
                matchers=index,
            )
            for account in config.accounts
        }
        return Supervisor(
            session_source=self.terminator,
            window_source=self.window_closer,
            cycles=cycles,
            clock=clock,
            process_observer=observer,
        )

@dataclass(slots=True)
class SanexService:
    """Run periodic accounting and own all system-facing service resources."""

    config: Config
    supervisor: ServiceSupervisor
    logind: ServiceLogind
    window_agents: ServiceWindowAgents
    state_saver: ServiceStateSaver
    runtimes: Mapping[int, AccountRuntime]
    clock: ActiveTimeClock
    config_store: ConfigStore
    runtime_repository: RuntimeRepository
    cycle_factory: AccountCycleFactory
    install_signal_handlers: bool = True
    sync_scheduler: ServiceSyncScheduler | None = None
    sync_closer: ServiceAsyncCloser | None = None
    indicator_server: ServiceIndicatorServer | None = None
    _stop_requested: asyncio.Event = field(
        default_factory=asyncio.Event,
        init=False,
        repr=False,
    )
    _state_lock: asyncio.Lock = field(
        default_factory=asyncio.Lock,
        init=False,
        repr=False,
    )
    _connected: bool = field(default=False, init=False, repr=False)
    _monitoring: bool = field(default=False, init=False, repr=False)
    _indicator_started: bool = field(default=False, init=False, repr=False)
    _backup_task: asyncio.Task[None] | None = field(default=None, init=False, repr=False)
    _indicator_sessions: frozenset[tuple[int, str]] = field(default_factory=frozenset, init=False, repr=False)

    def request_stop(self) -> None:
        """Request an orderly stop at the next event-loop boundary."""
        self._stop_requested.set()

    async def apply_config(self, data: str | bytes | bytearray) -> bool:
        """Durably apply a new config and enforce it on current sessions."""
        config = parse_config(data)

        async with self._state_lock:
            current_config = self.config

            if config.ident == current_config.ident:

                if config != current_config:
                    raise ServiceError(
                        f"config ident {config.ident} was reused for different content"
                    )

                return False

            await self.supervisor.walk()
            self._save_runtimes()
            states: dict[int, RuntimeState] = {}

            for account in config.accounts:
                runtime = self.runtimes.get(account.uid)
                states[account.uid] = self.runtime_repository.prepare(
                    account, config, runtime.state if runtime else None,
                )

            runtimes = {uid: AccountRuntime(uid, state) for uid, state in states.items()}
            supervisor = self.cycle_factory.build(config, runtimes, self.clock)

            # The atomic JSON replacement is authoritative. Even if directory
            # sync or SQLite COMMIT fails afterwards, never resume old permissions.
            replaced = False
            try:

                with self.runtime_repository.store.stage_checkpoints(states):
                    self.config_store.save(data)
                    replaced = True

            except ReplacedFileError:
                replaced = True
                raise

            finally:

                if replaced:
                    self.config = config
                    self.runtimes = runtimes
                    self.supervisor = supervisor

            result = await self.supervisor.walk(existing=True)
            self._publish_indicator(result)
            self._log_limit_changes(current_config, config)
            logger.info(
                "Applied config %d, replacing %d, with %d account(s)",
                config.ident, current_config.ident, len(config.accounts),
            )

        return True

    async def run(self, *, on_ready: Callable[[], None] | None = None) -> None:
        """Connect resources, run accounting walks and shut down durably."""
        loop = asyncio.get_running_loop()
        installed_signals = install_stop_signals(
            loop, self.request_stop, enabled=self.install_signal_handlers, warning_logger=logger,
        )
        sync_task: asyncio.Task[None] | None = None
        stop_reason = "stop requested"
        flush = False
        try:
            await self.logind.connect()
            self._connected = True
            await self.logind.start_sleep_monitoring()
            self._monitoring = True
            indicator_server = self.indicator_server

            if indicator_server is not None:
                await indicator_server.start()
                self._indicator_started = True

            await self._walk(existing=True)

            if on_ready is not None and not self._stop_requested.is_set():
                on_ready()

            if self.sync_scheduler is not None:
                sync_task = asyncio.create_task(
                    self.sync_scheduler.run(self._stop_requested),
                    name="sanex-sync",
                )

            logger.info(
                "Sanex service started: version %s, config %d, %d account(s)",
                get_installed_version(), self.config.ident, len(self.config.accounts),
            )

            await self._observe(sync_task)
            flush = True

        except asyncio.CancelledError:
            stop_reason = "cancelled"
            raise

        except Exception as error:
            stop_reason = f"failure: {type(error).__name__}"
            raise

        finally:
            remove_signal_handlers(loop, installed_signals)

            if sync_task is not None:
                sync_task.cancel()

            shutdown = asyncio.create_task(self._shutdown(sync_task, flush=flush))
            try:
                await asyncio.shield(shutdown)

            except asyncio.CancelledError:
                await shutdown
                raise

            logger.info("Sanex service stopped (%s)", stop_reason)

    async def _observe(self, sync_task: asyncio.Task[None] | None) -> None:
        stop_task = asyncio.create_task(self._stop_requested.wait())
        sleep_task = asyncio.create_task(self.logind.wait_for_sleep_change())
        try:

            while not self._stop_requested.is_set():
                background_tasks = {stop_task, sleep_task}

                if sync_task is not None:
                    background_tasks.add(sync_task)

                done, _ = await asyncio.wait(
                    background_tasks, timeout=self.config.walk_interval, return_when=asyncio.FIRST_COMPLETED,
                )

                if sync_task is not None and sync_task in done:
                    sync_task.result()

                    if not self._stop_requested.is_set():
                        raise ServiceError("synchronization scheduler stopped unexpectedly")

                if stop_task in done:
                    break

                if sleep_task in done:
                    sleeping = sleep_task.result()
                    sleep_task = asyncio.create_task(self.logind.wait_for_sleep_change())
                    await self._handle_sleep_change(sleeping=sleeping)

                else:
                    # The pending reader may consume a wakeup during this walk.
                    # Keep it until its result is handled, not just until timeout.
                    await self._walk()

        finally:
            stop_task.cancel()
            sleep_task.cancel()
            await asyncio.gather(stop_task, sleep_task, return_exceptions=True)

    def authorize_indicator(self, uid: int, sess_ident: str) -> bool:
        """Bind a peer to its real graphical session independently of collection."""
        return (uid, sess_ident) in self._indicator_sessions

    def get_indicator_status(
        self,
        uid: int,
        sess_ident: str,
        timestamp: int,
    ) -> IndicatorStatus | None:
        """Build current indicator status for an authenticated local peer."""

        if not self.authorize_indicator(uid, sess_ident):
            return None

        config = self.config
        account = next(
            (entry for entry in config.accounts if entry.uid == uid),
            None,
        )

        if account is None or not account.apply:
            return IndicatorStatus(remaining=None, break_duration=0)

        runtime = self.runtimes.get(uid)

        if runtime is None or runtime.get_session_run(sess_ident) is None:
            return None

        return IndicatorStatusBuilder(
            runtime,
            ScheduleResolver.for_config(config),
        ).build(account, sess_ident, timestamp)

    async def _flush_activity(self) -> None:

        if self.sync_scheduler is None:
            return

        uids = (account.uid for account in self.config.accounts if account.collect)

        if not self.runtime_repository.store.can_flush(uids):
            return

        try:

            async with asyncio.timeout(SHUTDOWN_UPLOAD_TIMEOUT):
                await self.sync_scheduler.flush_activity()

        except (TimeoutError, SaneaException) as error:
            logger.debug("Final activity upload deferred (%s)", type(error).__name__)

    async def _shutdown(self, sync_task: asyncio.Task[None] | None, *, flush: bool) -> None:
        self._indicator_sessions = frozenset()

        if sync_task is not None:
            await asyncio.gather(sync_task, return_exceptions=True)

        errors: list[tuple[str, Exception]] = []
        try:
            self._save_runtimes()

        except Exception as error:  # noqa: BLE001 - collect cleanup failures, continue shutdown
            errors.append(("save runtime state", error))

        if self._backup_task is not None:
            try:
                await self._backup_task

            except Exception as error:  # noqa: BLE001 - collect cleanup failures, continue shutdown
                errors.append(("finish accounting backup", error))

        if flush and not errors:
            try:
                await self._flush_activity()

            except Exception as error:  # noqa: BLE001 - collect cleanup failures, continue shutdown
                errors.append(("flush activity", error))

        try:
            self.runtime_repository.store.close()

        except Exception as error:  # noqa: BLE001 - collect cleanup failures, continue shutdown
            errors.append(("close accounting database", error))

        if self.sync_closer is not None:
            try:
                await self.sync_closer.close()

            except Exception as error:  # noqa: BLE001 - collect cleanup failures, continue shutdown
                errors.append(("close synchronization client", error))

        indicator_server = self.indicator_server

        if self._indicator_started and indicator_server is not None:
            try:
                await indicator_server.close()
                self._indicator_started = False

            except Exception as error:  # noqa: BLE001 - collect cleanup failures, continue shutdown
                errors.append(("close indicator server", error))

        try:
            await self.window_agents.close()

        except Exception as error:  # noqa: BLE001 - collect cleanup failures, continue shutdown
            errors.append(("close window agents", error))

        if self._monitoring:
            try:
                await self.logind.stop_sleep_monitoring()
                self._monitoring = False

            except Exception as error:  # noqa: BLE001 - collect cleanup failures, continue shutdown
                errors.append(("stop sleep monitoring", error))

        if self._connected:
            try:
                self.logind.close()
                self._connected = False

            except Exception as error:  # noqa: BLE001 - collect cleanup failures, continue shutdown
                errors.append(("close logind client", error))

        for operation, error in errors:
            logger.error(
                "Unable to %s: %s", operation, error,
                exc_info=(type(error), error, error.__traceback__),
            )

        if errors:
            error = errors[0][1]

            if isinstance(error, SaneaException):
                raise error

            raise ServiceError("service shutdown failed") from error

    async def _handle_sleep_change(self, *, sleeping: bool) -> None:

        # Capture both clocks before waiting for a checkpoint or command.
        await self._walk(step=self.clock.set_sleeping(sleeping=sleeping))

    async def _walk(self, *, existing: bool = False, step: AccountingStep | None = None) -> None:

        async with self._state_lock:
            result = await self.supervisor.walk(existing=existing, step=step)
            self._publish_indicator(result)

        if self.sync_scheduler is not None and any(
            isinstance(record, SessionSnapshot) and record.finished is not None
            for account in result.accounts if account.result is not None and account.result.saved
            for record in account.result.records
        ):
            self.sync_scheduler.request_sync()

        if self._backup_task is not None:

            if not self._backup_task.done():
                return

            self._backup_task.result()

        self._backup_task = asyncio.create_task(self._refresh_backup(), name="sanex-backup")

    async def _refresh_backup(self) -> None:
        try:
            await self.runtime_repository.store.backup_if_due()

        except ActivityStorageError:
            logger.exception("Cannot refresh accounting backup")

    def _publish_indicator(self, result: ServiceWalkResult) -> None:
        self._indicator_sessions = frozenset(
            (session.uid, session.ident)
            for session in result.sessions
            if session.is_ready()
        )
        indicator_server = self.indicator_server

        if indicator_server is not None:
            indicator_server.publish(result.timestamp)

    def _save_runtimes(self) -> None:

        for uid, runtime in sorted(self.runtimes.items()):
            self.state_saver.save(uid, runtime.state)

    @staticmethod
    def _log_limit_changes(previous: Config, current: Config) -> None:
        previous_apply = {account.uid: account.apply for account in previous.accounts}
        current_apply = {account.uid: account.apply for account in current.accounts}

        for uid in sorted(previous_apply.keys() | current_apply.keys()):
            before = previous_apply.get(uid, False)
            after = current_apply.get(uid, False)

            if before == after:
                continue

            action = "Enabled" if after else "Disabled"
            logger.info("%s limits for UID %d", action, uid)

@dataclass(slots=True)
class SanexServiceFactory:
    """Load durable state and compose one complete service instance."""

    config_store: ConfigStore = field(
        default_factory=lambda: ConfigStore(DEFAULT_CONFIG_PATH)
    )
    accounts_root: Path = DEFAULT_ACCOUNTS_STATE_ROOT
    boot_ident_path: Path = DEFAULT_BOOT_IDENT_PATH
    window_agent_path: Path = DEFAULT_WINDOW_AGENT_PATH
    logind_factory: Callable[[], LogindClient] = LogindClient
    clock_factory: Callable[[], ActiveTimeClock] = ActiveTimeClock
    pki_paths: PkiPaths = field(default_factory=PkiPaths)
    command_state_path: Path = DEFAULT_COMMAND_STATE_PATH
    indicator_socket_path: Path = DEFAULT_INDICATOR_SOCKET_PATH
    indicator_socket_mode: int = 0o666
    account_discovery: AccountDiscovery = field(default_factory=AccountDiscovery)
    discovery: SaneaDiscovery = field(default_factory=SaneaDiscovery)
    technical_log: TechnicalLog = field(default_factory=TechnicalLog)
    sync_client_factory: Callable[[ssl.SSLContext], SyncHttpClient] = SyncHttpClient
    package_version: Callable[[], str] = get_installed_version
    effective_uid: Callable[[], int] = os.geteuid
    window_agents_factory: Callable[[Path], ServiceWindowAgents] = WindowAgentManager
    require_root: bool = True
    enforcement_enabled: bool = True
    update_enabled: bool = True
    sync_delay_limit: float | None = None

    def create(self) -> SanexService:
        """Load configuration and account state, then wire all adapters."""

        if self.require_root and self.effective_uid() != 0:
            raise ServiceError("sanex service must run as root")

        config = self.config_store.load()

        if config is None:
            raise ServiceError(f"configuration does not exist: {self.config_store.path}")

        boot_ident = self._read_boot_ident()
        store = ActivityStore.open(self.accounts_root, uids=tuple(account.uid for account in config.accounts))

        try:
            return self._create_service(config, RuntimeRepository(store, boot_ident))

        except BaseException:
            store.close()
            raise

    def _create_service(self, config: Config, runtime_repository: RuntimeRepository) -> SanexService:
        logind = self.logind_factory()
        window_agents = self.window_agents_factory(self.window_agent_path)
        cycle_factory = AccountCycleFactory(
            process_reader=ProcessReader(),
            terminator=logind,
            window_closer=window_agents,
            state_store=runtime_repository.store,
            enforcement_enabled=self.enforcement_enabled,
        )
        # A previous process may have replaced config.json just before a
        # failed commit. Rebuild all projections before starting observation.
        states = {
            account.uid: runtime_repository.prepare(account, config)
            for account in config.accounts
        }

        with runtime_repository.store.stage_checkpoints(states):
            runtimes = {uid: AccountRuntime(uid, state) for uid, state in states.items()}

        clock = self.clock_factory()
        supervisor = cycle_factory.build(config, runtimes, clock)
        service = SanexService(
            config=config,
            supervisor=supervisor,
            logind=logind,
            window_agents=window_agents,
            state_saver=runtime_repository.store,
            runtimes=runtimes,
            clock=clock,
            config_store=self.config_store,
            runtime_repository=runtime_repository,
            cycle_factory=cycle_factory,
        )
        service.indicator_server = IndicatorStatusServer(
            path=self.indicator_socket_path,
            mode=self.indicator_socket_mode,
            authorize=service.authorize_indicator,
            provide_status=service.get_indicator_status,
        )
        command_store = CommandStore(self.command_state_path)
        self._configure_sync(service, command_store)
        return service

    def _configure_sync(self, service: SanexService, command_store: CommandStore) -> None:
        material = (
            self.pki_paths.ca,
            self.pki_paths.certificate,
            self.pki_paths.key,
        )
        present = tuple(path.is_file() for path in material)

        if not any(present):
            logger.warning("Sanex is not registered; synchronization is disabled")
            return

        context = self.pki_paths.create_client_context()
        client = self.sync_client_factory(context)
        handlers = {}

        if self.update_enabled:
            handlers["update"] = UpdateHandler(command_store, self.package_version)

        command_executor = CommandExecutor(
            command_store,
            handlers,
        )
        state = ServiceSyncState(
            config=lambda: service.config,
            apply_config=service.apply_config,
            state_lock=service._state_lock,
            activity_store=service.runtime_repository.store,
            state_for=lambda uid: service.runtimes[uid].state if uid in service.runtimes else None,
            command_store=command_store,
            command_executor=command_executor,
            package_version=self.package_version,
            accounts=self.account_discovery,
            technical_log=self.technical_log,
        )
        exchange = SyncExchange(state=state, client=client, discovery=self.discovery)
        service.sync_scheduler = SyncScheduler(
            config=lambda: service.config,
            exchange=exchange,
            delay_limit=self.sync_delay_limit,
        )
        service.sync_closer = client

    def _read_boot_ident(self) -> str:
        try:
            boot_ident = self.boot_ident_path.read_text().strip()

        except OSError as error:
            raise StorageError("read", self.boot_ident_path, error) from error

        if not boot_ident:
            raise ServiceError(f"boot ident is empty: {self.boot_ident_path}")

        return boot_ident
