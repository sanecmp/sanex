"""Tests for system-service composition and lifecycle."""

import asyncio
import json
import ssl
from collections.abc import Callable
from contextlib import closing
from dataclasses import dataclass
from pathlib import Path
from typing import Any
from unittest.mock import AsyncMock

import pytest
from sanelib.protocol import ActivityBatch, ActivityReceipt, ActivityResult, Config, SessionSnapshot, decode_config

from sanex.accounting.clock import AccountingStep, ActiveTimeClock
from sanex.accounting.runtime import AccountRuntime
from sanex.exceptions import ActivityStorageError, ServiceError, StorageError, SyncTransportError
from sanex.model.indicator import IndicatorStatus
from sanex.model.session import LoginSession, SessionState, SessionType
from sanex.model.state import RuntimeState, decode_runtime_state
from sanex.model.window import AtspiWindowSnapshot
from sanex.platform.process import ProcessReader
from sanex.service.daemon import (
    AccountCycleFactory,
    SanexService,
    SanexServiceFactory,
)
from sanex.service.runtime import RuntimeRepository
from sanex.storage.activity import ActivityStore
from sanex.storage.config import ConfigStore
from sanex.storage.pki import PkiPaths
from sanex.sync.discovery import SaneaEndpoint
from sanex.sync.exchange import SyncExchange


@dataclass(frozen=True, slots=True)
class FakeWalkResult:
    timestamp: int
    sessions: tuple[LoginSession, ...] = ()
    accounts: tuple = ()

class FakeSupervisor:
    def __init__(self, clock: ActiveTimeClock | None = None) -> None:
        self.clock = clock
        self.calls: list[tuple[bool, int | None]] = []
        self.on_walk: Callable[[], None] | None = None

    async def walk(
        self, *, existing: bool = False, step: AccountingStep | None = None,
    ) -> FakeWalkResult:
        timestamp = 1_790_956_800 + len(self.calls)

        if step is None and self.clock is not None:
            self.clock.sample()

        self.calls.append((existing, step.elapsed if step else None))

        if self.on_walk is not None:
            self.on_walk()

        return FakeWalkResult(timestamp=timestamp)

class FakeLogind:
    def __init__(self) -> None:
        self.sleep_changes: list[bool] = []
        self.connected = False
        self.monitoring = False
        self.closed = False
        self.snapshot: tuple[LoginSession, ...] = ()

    async def connect(self) -> None:
        self.connected = True

    async def start_sleep_monitoring(self) -> None:
        self.monitoring = True

    async def stop_sleep_monitoring(self) -> None:
        self.monitoring = False

    async def wait_for_sleep_change(self) -> bool:

        while not self.sleep_changes:
            await asyncio.sleep(0)

        return self.sleep_changes.pop(0)

    async def read_sessions(self) -> tuple[LoginSession, ...]:
        return self.snapshot

    async def terminate(self, ident: str) -> None:
        return None

    def close(self) -> None:
        self.closed = True
        self.connected = False

class FakeWindowAgents:
    def __init__(self) -> None:
        self.closed = False
        self.observed: list[tuple[LoginSession, ...]] = []

    async def reconcile(self, sessions: tuple[LoginSession, ...]) -> None:
        self.observed.append(sessions)

    async def read_windows(self, session: object) -> AtspiWindowSnapshot:
        return AtspiWindowSnapshot()

    async def close_window(
        self,
        uid: int,
        sess_ident: str,
        window: object,
    ) -> bool:
        return True

    async def close(self) -> None:
        self.closed = True

class FakeStateSaver:
    def __init__(self) -> None:
        self.saved: list[tuple[int, RuntimeState]] = []

    def save(self, uid: int, state: RuntimeState) -> RuntimeState:
        snapshot = state.model_copy(deep=True)
        self.saved.append((uid, snapshot))
        return snapshot

class FakeIndicatorServer:
    def __init__(self) -> None:
        self.started = False
        self.closed = False
        self.published: list[int] = []
        self.on_publish: Callable[[int], None] | None = None

    async def start(self) -> None:
        self.started = True

    def publish(self, timestamp: int) -> None:
        self.published.append(timestamp)

        if self.on_publish is not None:
            self.on_publish(timestamp)

    async def close(self) -> None:
        self.closed = True

def write_config(path: Path, payload: dict[str, Any]) -> None:
    """Write a datafixture configuration to a temporary service path."""
    path.parent.mkdir(parents=True)
    path.write_text(json.dumps(payload))

def service_factory(
    tmp_path: Path,
    config_payload: dict[str, Any],
    boot_ident: str,
) -> SanexServiceFactory:
    """Build a factory whose durable resources are contained in tmp_path."""
    config_path = tmp_path / "config" / "config.json"
    accounts_root = tmp_path / "state" / "accounts"
    boot_path = tmp_path / "boot_id"
    write_config(config_path, config_payload)
    boot_path.write_text(f"{boot_ident}\n")
    return SanexServiceFactory(
        config_store=ConfigStore(config_path),
        accounts_root=accounts_root,
        boot_ident_path=boot_path,
        window_agent_path=Path("/opt/sanex/bin/sanex-window-agent"),
        pki_paths=PkiPaths(tmp_path / "pki"),
        command_state_path=tmp_path / "state" / "commands.json",
        effective_uid=lambda: 0,
    )

def runtime_for_service(config: Config) -> AccountRuntime:
    """Build an empty runtime owned by a lifecycle-only service test."""
    return AccountRuntime(
        config.accounts[0].uid,
        RuntimeState(
            config_ident=config.ident,
            boot_ident="boot-current",
            wnd_seq=0,
            break_till=None,
            sess_runs=[],
            prc_runs=[],
            wnds=[],
            occurrences=[],
        ),
    )

def indicator_session(uid: int = 1001, state: SessionState = SessionState.ACTIVE) -> LoginSession:
    """Build a synthetic graphical session without system discovery."""
    return LoginSession(
        ident="3", uid=uid, login=f"user-{uid}", path="/session/3", started=1_790_956_700,
        type=SessionType.WAYLAND, state=state, active=state is SessionState.ACTIVE, idle=False, locked=False,
    )

def lifecycle_service(
    tmp_path: Path,
    config: Config,
    supervisor: FakeSupervisor,
    logind: FakeLogind,
    agents: FakeWindowAgents,
    saver: FakeStateSaver,
    runtime: AccountRuntime,
    clock: ActiveTimeClock,
) -> SanexService:
    """Compose a service with observable lifecycle adapters."""
    config_store = ConfigStore(tmp_path / "config.json")
    config_store.save(config.model_dump_json())
    state_store = ActivityStore.open(tmp_path / "accounts")
    repository = RuntimeRepository(state_store, "boot-current")
    cycle_factory = AccountCycleFactory(
        process_reader=ProcessReader(tmp_path / "proc"),
        terminator=logind,
        window_closer=agents,
        state_store=state_store,
    )
    return SanexService(
        config=config,
        supervisor=supervisor,
        logind=logind,
        window_agents=agents,
        state_saver=saver,
        runtimes={runtime.uid: runtime},
        clock=clock,
        config_store=config_store,
        runtime_repository=repository,
        cycle_factory=cycle_factory,
        install_signal_handlers=False,
    )

def test_factory_requires_root(
    tmp_path: Path,
    config_payload: dict[str, Any],
) -> None:
    factory = service_factory(tmp_path, config_payload, "boot-current")
    factory.effective_uid = lambda: 1000

    with pytest.raises(ServiceError, match="must run as root"):
        factory.create()

def test_factory_creates_and_recovers_account_state(
    tmp_path: Path,
    config_payload: dict[str, Any],
) -> None:
    factory = service_factory(tmp_path, config_payload, "boot-current")

    service = factory.create()

    runtime = service.runtimes[1001]
    assert runtime.state.config_ident == service.config.ident
    assert runtime.state.boot_ident == "boot-current"
    assert service.runtime_repository.store.load_account(1001) == runtime.state
    service.runtime_repository.store.close()

def test_factory_can_build_unprivileged_non_enforcing_service(
    tmp_path: Path,
    config_payload: dict[str, Any],
) -> None:
    factory = service_factory(tmp_path, config_payload, "boot-current")
    factory.effective_uid = lambda: 1001
    factory.require_root = False
    factory.enforcement_enabled = False

    service = factory.create()

    assert all(
        cycle.enforcement_enabled is False
        for cycle in service.supervisor.cycles.values()
    )
    service.runtime_repository.store.close()

def test_factory_resets_only_active_state_after_reboot(
    tmp_path: Path,
    config_payload: dict[str, Any],
    runtime_payload: dict[str, Any],
) -> None:
    factory = service_factory(tmp_path, config_payload, "boot-new")
    previous = decode_runtime_state(runtime_payload)
    previous_break = previous.break_till
    previous_spent = previous.occurrences[0].apps[0].spent
    store = ActivityStore.open(factory.accounts_root)
    store.save(1001, previous)
    store.close()

    service = factory.create()

    state = service.runtimes[1001].state
    assert state.boot_ident == "boot-new"
    assert state.sess_runs == []
    assert state.prc_runs == []
    assert state.wnds == []
    assert state.break_till == previous_break
    assert state.occurrences[0].apps[0].spent == previous_spent
    assert state.occurrences[0].apps[0].launches == previous.occurrences[0].apps[0].launches
    assert not state.occurrences[0].apps[0].active
    assert state.occurrences[0].apps[0].active_wnds == []
    assert not state.occurrences[0].sessions[0].active
    service.runtime_repository.store.close()

def test_factory_migrates_state_from_another_configuration(
    tmp_path: Path,
    config_payload: dict[str, Any],
    runtime_payload: dict[str, Any],
) -> None:
    config_payload["ident"] += 1
    factory = service_factory(tmp_path, config_payload, "boot-current")
    store = ActivityStore.open(factory.accounts_root)
    store.save(1001, decode_runtime_state(runtime_payload))
    store.close()

    service = factory.create()

    state = service.runtimes[1001].state
    assert state.config_ident == config_payload["ident"]
    assert state.occurrences[0].sessions[0].spent == 812
    assert state.occurrences[0].apps[0].spent == 918
    service.runtime_repository.store.close()

@pytest.mark.asyncio
async def test_service_starts_walks_saves_and_closes_resources(
    tmp_path: Path,
    config_payload: dict[str, Any],
    monkeypatch: pytest.MonkeyPatch,
    caplog: pytest.LogCaptureFixture,
) -> None:
    monkeypatch.setattr("sanex.service.daemon.get_installed_version", lambda: "0.1.42")
    config = decode_config(config_payload)
    clock = ActiveTimeClock(now=lambda: 0)
    supervisor = FakeSupervisor(clock)
    logind = FakeLogind()
    agents = FakeWindowAgents()
    saver = FakeStateSaver()
    runtime = runtime_for_service(config)
    service = lifecycle_service(
        tmp_path,
        config,
        supervisor,
        logind,
        agents,
        saver,
        runtime,
        clock,
    )
    indicator = FakeIndicatorServer()
    service.indicator_server = indicator

    def on_ready() -> None:
        assert logind.monitoring
        assert indicator.started
        assert supervisor.calls == [(True, None)]
        service.request_stop()

    with caplog.at_level("INFO"):
        await asyncio.wait_for(service.run(on_ready=on_ready), timeout=2)

    assert supervisor.calls == [(True, None)]
    assert saver.saved == [(runtime.uid, runtime.state)]
    assert agents.closed
    assert logind.closed
    assert not logind.monitoring
    assert indicator.started
    assert indicator.published == [1_790_956_800]
    assert indicator.closed
    assert "Sanex service started: version 0.1.42" in caplog.text
    assert "Sanex service stopped (stop requested)" in caplog.text

@pytest.mark.asyncio
async def test_preparing_session_keeps_one_accounted_run_until_it_disappears(
    tmp_path: Path, config_payload: dict[str, Any],
) -> None:
    factory = service_factory(tmp_path, config_payload, "boot-current")
    factory.enforcement_enabled = False
    logind = FakeLogind()
    agents = FakeWindowAgents()
    factory.logind_factory = lambda: logind
    factory.window_agents_factory = lambda path: agents
    service = factory.create()
    timestamps = iter(range(1_790_956_800, 1_790_956_825, 5))
    def step(duration: int) -> AccountingStep:
        timestamp = next(timestamps)
        return AccountingStep(timestamp, timestamp - duration, timestamp)

    opening = indicator_session(state=SessionState.OPENING).model_copy(update={"started": 1_790_956_800})
    logind.snapshot = (opening,)

    first = await service.supervisor.walk(existing=True, step=step(0))

    assert first.accounts[0].error is None
    assert first.accounts[0].result is not None
    started, = first.accounts[0].result.records
    assert isinstance(started, SessionSnapshot)
    assert started.finished is None
    runtime = service.runtimes[1001]
    run_ident = runtime.state.sess_runs[0].run_ident

    for state in (SessionState.ONLINE, SessionState.ACTIVE, SessionState.CLOSING):
        logind.snapshot = (opening.model_copy(update={"state": state, "active": state is SessionState.ACTIVE}),)

        result = await service.supervisor.walk(step=step(5))

        assert result.accounts[0].error is None
        assert result.accounts[0].result is not None
        assert result.accounts[0].result.records == ()
        assert len(runtime.state.sess_runs) == 1
        assert runtime.state.sess_runs[0].run_ident == run_ident

    assert runtime.state.sess_runs[0].duration == 15
    logind.snapshot = ()

    last = await service.supervisor.walk(step=step(5))

    assert last.accounts[0].error is None
    completed, = service.runtime_repository.store.iter_pending(1001)
    assert completed.ident == run_ident == started.ident
    assert completed.started == opening.started
    assert completed.finished == opening.started + 20
    assert completed.segments == ((opening.started, opening.started + 20),)
    assert runtime.state.sess_runs == []
    assert service.runtime_repository.store.load_account(1001) == runtime.state
    assert [tuple(session.state for session in snapshot) for snapshot in agents.observed] == [
        (), (SessionState.ONLINE,), (SessionState.ACTIVE,), (), (),
    ]
    service.runtime_repository.store.close()

@pytest.mark.parametrize("configured_uid", [1001, 1002], ids=["collection-disabled", "unconfigured-account"])
@pytest.mark.asyncio
async def test_indicator_is_available_without_collecting_account_data(
    tmp_path: Path, config_payload: dict[str, Any], configured_uid: int,
) -> None:
    config_payload.update(accounts=[{"uid": configured_uid, "mode": "disabled"}], schedules=[], applications=[])
    factory = service_factory(tmp_path, config_payload, "boot-current")
    logind = FakeLogind()
    logind.snapshot = (indicator_session(),)
    agents = FakeWindowAgents()
    factory.logind_factory = lambda: logind
    factory.window_agents_factory = lambda path: agents
    service = factory.create()
    service.install_signal_handlers = False
    indicator = FakeIndicatorServer()
    service.indicator_server = indicator
    authorized: list[bool] = []
    statuses: list[IndicatorStatus | None] = []

    def receive(timestamp: int) -> None:
        authorized.append(service.authorize_indicator(1001, "3"))
        statuses.append(service.get_indicator_status(1001, "3", timestamp))
        assert not service.authorize_indicator(1002, "3")
        assert service.get_indicator_status(1002, "3", timestamp) is None
        service.request_stop()

    indicator.on_publish = receive
    assert not service.authorize_indicator(1001, "3")

    await service.run()

    assert authorized == [True]
    assert statuses == [IndicatorStatus(remaining=None, break_duration=0)]
    assert agents.observed == [()]
    assert all(runtime.state.sess_runs == [] for runtime in service.runtimes.values())
    assert not service.authorize_indicator(1001, "3")

@pytest.mark.parametrize(
    "new_snapshot",
    [
        (),
        (indicator_session(state=SessionState.OPENING),),
        (indicator_session(state=SessionState.CLOSING),),
        (indicator_session(uid=1002),),
    ],
)
@pytest.mark.asyncio
async def test_indicator_revokes_access_when_session_ends_or_changes_owner(
    tmp_path: Path, config_payload: dict[str, Any], new_snapshot: tuple[LoginSession, ...],
) -> None:
    config_payload.update(accounts=[{"uid": 1001, "mode": "disabled"}], schedules=[], applications=[])
    factory = service_factory(tmp_path, config_payload, "boot-current")
    logind = FakeLogind()
    logind.snapshot = (indicator_session(),)
    factory.logind_factory = lambda: logind
    factory.window_agents_factory = lambda path: FakeWindowAgents()
    service = factory.create()
    config_payload["ident"] += 1

    await service.apply_config(json.dumps(config_payload))

    assert service.authorize_indicator(1001, "3")
    assert service.get_indicator_status(1001, "3", 1_790_956_800) == IndicatorStatus(remaining=None, break_duration=0)
    logind.snapshot = new_snapshot
    config_payload["ident"] += 1

    await service.apply_config(json.dumps(config_payload))

    assert not service.authorize_indicator(1001, "3")
    assert service.get_indicator_status(1001, "3", 1_790_956_800) is None
    service.runtime_repository.store.close()

@pytest.mark.asyncio
async def test_indicator_keeps_limits_and_tracks_configuration_changes(
    tmp_path: Path, config_payload: dict[str, Any],
) -> None:
    factory = service_factory(tmp_path, config_payload, "boot-current")
    logind = FakeLogind()
    logind.snapshot = (indicator_session(),)
    factory.logind_factory = lambda: logind
    factory.window_agents_factory = lambda path: FakeWindowAgents()
    service = factory.create()
    config_payload["ident"] += 1

    await service.apply_config(json.dumps(config_payload))

    assert service.authorize_indicator(1001, "3")
    status = service.get_indicator_status(1001, "3", 1_790_956_800)
    assert status is not None
    assert status.limited
    assert service.get_indicator_status(1001, "unknown", 1_790_956_800) is None
    config_payload["ident"] += 1
    config_payload.update(accounts=[], schedules=[], applications=[])

    await service.apply_config(json.dumps(config_payload))

    assert service.authorize_indicator(1001, "3")
    assert service.get_indicator_status(1001, "3", 1_790_956_800) == IndicatorStatus(remaining=None, break_duration=0)
    service.runtime_repository.store.close()

@pytest.mark.asyncio
async def test_service_accounts_active_time_before_sleep(
    tmp_path: Path,
    config_payload: dict[str, Any],
) -> None:
    config = decode_config(config_payload)
    def read_time() -> int:
        return 2_500_000_000 if supervisor.calls else 0

    supervisor = FakeSupervisor()
    clock = ActiveTimeClock(now=read_time, wall=read_time, boottime=read_time)
    supervisor.clock = clock
    logind = FakeLogind()
    logind.sleep_changes.append(True)
    agents = FakeWindowAgents()
    saver = FakeStateSaver()
    runtime = runtime_for_service(config)
    service = lifecycle_service(
        tmp_path,
        config,
        supervisor,
        logind,
        agents,
        saver,
        runtime,
        clock,
    )
    supervisor.on_walk = lambda: (
        service.request_stop()
        if len(supervisor.calls) == 2
        else None
    )

    await service.run()

    assert supervisor.calls == [(True, None), (False, 2)]
    assert clock.sleeping

@pytest.mark.asyncio
async def test_resume_received_during_a_periodic_walk_is_not_lost(
    tmp_path: Path, config_payload: dict[str, Any], monkeypatch: pytest.MonkeyPatch,
) -> None:
    config = decode_config(config_payload)
    clock = ActiveTimeClock(now=lambda: 0)
    logind = FakeLogind()
    logind.sleep_changes.append(True)
    wait = asyncio.wait

    async def poll(tasks: set[asyncio.Task], *, timeout: float, return_when: str) -> tuple[set, set]:
        return await wait(tasks, timeout=0, return_when=return_when)

    class ResumingSupervisor(FakeSupervisor):
        async def walk(
            self, *, existing: bool = False, step: AccountingStep | None = None,
        ) -> FakeWalkResult:
            result = await super().walk(existing=existing, step=step)

            if len(self.calls) == 3:
                assert clock.sleeping
                logind.sleep_changes.append(False)
                await asyncio.sleep(0)
                assert not logind.sleep_changes

            if len(self.calls) == 4:
                service.request_stop()

            return result

    supervisor = ResumingSupervisor(clock)
    service = lifecycle_service(
        tmp_path, config, supervisor, logind, FakeWindowAgents(), FakeStateSaver(), runtime_for_service(config), clock,
    )
    monkeypatch.setattr(asyncio, "wait", poll)

    await service.run()

    assert not clock.sleeping
    assert supervisor.calls[-1] == (False, 0)

@pytest.mark.asyncio
@pytest.mark.parametrize("cancel", [False, True], ids=["stop", "cancel-during-stop"])
async def test_walks_continue_during_one_backup_and_shutdown_waits_for_it(
    tmp_path: Path, config_payload: dict[str, Any], monkeypatch: pytest.MonkeyPatch, cancel: bool,
) -> None:
    config = decode_config(config_payload)
    clock = ActiveTimeClock(now=lambda: 0)
    logind = FakeLogind()
    supervisor = FakeSupervisor(clock)
    started = asyncio.Event()
    release = asyncio.Event()
    stopping = asyncio.Event()
    backups = []

    class ShutdownSaver(FakeStateSaver):
        def save(self, uid: int, state: RuntimeState) -> RuntimeState:
            stopping.set()
            return super().save(uid, state)

    service = lifecycle_service(
        tmp_path, config, supervisor, logind, FakeWindowAgents(), ShutdownSaver(), runtime_for_service(config), clock,
    )

    async def backup(store: ActivityStore) -> None:
        backups.append(store)
        started.set()
        await release.wait()
        store.database.connection.execute("SELECT 1")

    def observe() -> None:

        if len(supervisor.calls) == 2:
            service.request_stop()

    supervisor.on_walk = observe
    monkeypatch.setattr(ActivityStore, "backup_if_due", backup)
    task = asyncio.create_task(service.run())
    try:
        await asyncio.wait_for(started.wait(), timeout=2)
        logind.sleep_changes.append(True)
        await asyncio.wait_for(stopping.wait(), timeout=2)
        assert not task.done()

        if cancel:
            task.cancel("stop interrupted")

    finally:
        release.set()

        if cancel:

            with pytest.raises(asyncio.CancelledError, match="stop interrupted"):
                await task

        else:
            await task

    assert backups == [service.runtime_repository.store]
    assert supervisor.calls == [(True, None), (False, 0)]
    assert logind.closed
    ActivityStore.open(tmp_path / "accounts").close()

@pytest.mark.asyncio
async def test_sleep_intervals_keep_the_timestamp_captured_before_waiting_for_state(
    tmp_path: Path, config_payload: dict[str, Any],
) -> None:
    timestamp = 1_790_956_800
    wall_timestamp = timestamp
    captured = asyncio.Event()

    def read_monotonic() -> int:
        value = (wall_timestamp - timestamp) * 1_000_000_000

        if value == 2_000_000_000:
            captured.set()

        return value

    factory = service_factory(tmp_path, config_payload, "boot-current")
    factory.enforcement_enabled = False
    factory.clock_factory = lambda: ActiveTimeClock(
        now=read_monotonic, boottime=read_monotonic, wall=lambda: wall_timestamp * 1_000_000_000,
    )
    logind = FakeLogind()
    logind.snapshot = (indicator_session(),)
    logind.sleep_changes.append(True)
    factory.logind_factory = lambda: logind
    factory.window_agents_factory = lambda path: FakeWindowAgents()
    service = factory.create()
    service.install_signal_handlers = False
    indicator = FakeIndicatorServer()
    service.indicator_server = indicator
    holders: list[asyncio.Task[None]] = []

    async def delay_accounting() -> None:
        nonlocal wall_timestamp

        async with service._state_lock:
            await captured.wait()
            wall_timestamp += 86_400

    def handle_publication(moment: int) -> None:
        nonlocal wall_timestamp

        if len(indicator.published) == 1:
            wall_timestamp += 2
            holders.append(asyncio.create_task(delay_accounting()))

        else:
            service.request_stop()

    indicator.on_publish = handle_publication
    try:
        await service.run()

    finally:

        for holder in holders:
            holder.cancel()

        await asyncio.gather(*holders, return_exceptions=True)

    state = service.runtimes[1001].state
    assert wall_timestamp == timestamp + 86_402
    assert indicator.published == [timestamp, timestamp + 2]
    assert state.observed_at == timestamp + 2
    assert state.sess_runs[0].segments == [(timestamp, timestamp + 2)]
    assert state.sess_runs[0].duration == 2

@pytest.mark.asyncio
async def test_apply_config_rebuilds_cycles_and_persists_new_snapshot(
    tmp_path: Path,
    config_payload: dict[str, Any],
    caplog: pytest.LogCaptureFixture,
) -> None:
    config = decode_config(config_payload)
    clock = ActiveTimeClock(now=lambda: 0)
    supervisor = FakeSupervisor(clock)
    logind = FakeLogind()
    agents = FakeWindowAgents()
    saver = FakeStateSaver()
    runtime = runtime_for_service(config)
    service = lifecycle_service(
        tmp_path,
        config,
        supervisor,
        logind,
        agents,
        saver,
        runtime,
        clock,
    )
    config_payload["ident"] += 1
    config_payload.update(accounts=[{"uid": 1001, "mode": "observe"}], schedules=[], applications=[])

    with caplog.at_level("INFO"):
        changed = await service.apply_config(json.dumps(config_payload))

    assert changed
    assert supervisor.calls == [(False, None)]
    assert service.config.ident == config_payload["ident"]
    assert service.config_store.load() == service.config
    assert runtime.state.config_ident == config.ident
    assert service.runtimes[1001].state.config_ident == service.config.ident
    assert service.supervisor.cycles[1001].runtime is service.runtimes[1001]
    assert "Disabled limits for UID 1001" in caplog.text
    assert f"Applied config {config_payload["ident"]}" in caplog.text
    service.runtime_repository.store.close()

@pytest.mark.asyncio
async def test_config_failure_on_second_account_keeps_all_old_settings(
    tmp_path: Path, config_payload: dict[str, Any],
) -> None:
    config_payload["accounts"].append({**config_payload["accounts"][0], "uid": 1002})
    factory = service_factory(tmp_path, config_payload, "boot-current")
    factory.logind_factory = FakeLogind
    factory.window_agents_factory = lambda path: FakeWindowAgents()
    service = factory.create()
    previous = service.config
    config_payload["ident"] += 1

    config_payload.update(schedules=[], applications=[])

    for account in config_payload["accounts"]:
        account.update(mode="disabled", schedule=None)

    with closing(service.runtime_repository.store) as store:
        store.database.connection.execute("""
            CREATE TEMP TRIGGER fail_second BEFORE UPDATE ON account_state
            WHEN NEW.uid=1002
                AND json_extract(NEW.payload,'$.config_ident') != json_extract(OLD.payload,'$.config_ident')
            BEGIN SELECT RAISE(ABORT, 'synthetic write failure'); END
        """)

        with pytest.raises(ActivityStorageError, match="Accounting database error"):
            await service.apply_config(json.dumps(config_payload))

        assert service.config == service.config_store.load() == previous

        for uid, runtime in service.runtimes.items():
            assert runtime.state.config_ident == store.load_account(uid).config_ident == previous.ident

        store.database.connection.execute("DROP TRIGGER fail_second")
        payload = json.dumps(config_payload)
        assert await service.apply_config(payload)
        assert not await service.apply_config(payload)
        assert service.config == service.config_store.load() == decode_config(config_payload)

        for uid in (1001, 1002):
            assert store.load_account(uid).config_ident == service.config.ident
            assert not service.supervisor.cycles[uid].collect

@pytest.mark.asyncio
@pytest.mark.parametrize("failure", ["directory-sync", "sqlite-commit"])
async def test_replaced_config_remains_authoritative_across_checkpoint_failure_and_restart(
    tmp_path: Path, config_payload: dict[str, Any], monkeypatch: pytest.MonkeyPatch, failure: str,
) -> None:
    factory = service_factory(tmp_path, config_payload, "boot-current")
    logind = FakeLogind()
    logind.snapshot = (indicator_session(),)
    factory.logind_factory = lambda: logind
    factory.window_agents_factory = lambda path: FakeWindowAgents()
    service = factory.create()
    config_payload["ident"] += 1
    config_payload.update(accounts=[{"uid": 1001, "mode": "disabled"}], schedules=[], applications=[])
    updated = decode_config(config_payload)

    def fail_sync(path: Path) -> None:
        raise OSError("directory sync failed")

    with closing(service.runtime_repository.store) as store:

        if failure == "directory-sync":
            monkeypatch.setattr("sanex.storage.atomic.fsync_directory", fail_sync)

        else:
            store.database.connection.executescript("""
                CREATE TEMP TABLE allowed (ident INTEGER PRIMARY KEY);
                CREATE TEMP TABLE desired (ident INTEGER REFERENCES allowed(ident) DEFERRABLE INITIALLY DEFERRED);
                CREATE TEMP TRIGGER fail_commit AFTER UPDATE ON account_state
                WHEN json_extract(NEW.payload,'$.config_ident') != json_extract(OLD.payload,'$.config_ident')
                BEGIN INSERT INTO desired VALUES (1); END
            """)

        with pytest.raises(
            (StorageError, ActivityStorageError), match=r"directory sync failed|Accounting database error",
        ):
            await service.apply_config(json.dumps(config_payload))

        assert service.config == service.config_store.load() == updated
        assert service.runtimes[1001].state.config_ident == updated.ident
        assert not service.runtimes[1001].state.sess_runs
        assert not service.supervisor.cycles[1001].collect

    restarted = factory.create()

    with closing(restarted.runtime_repository.store) as store:
        assert restarted.config == updated
        restored = store.load_account(1001)
        assert restored.config_ident == updated.ident
        assert not restored.sess_runs

@pytest.mark.asyncio
async def test_apply_config_rejects_reused_ident_before_accounting(
    tmp_path: Path,
    config_payload: dict[str, Any],
) -> None:
    config = decode_config(config_payload)
    clock = ActiveTimeClock(now=lambda: 0)
    supervisor = FakeSupervisor(clock)
    logind = FakeLogind()
    agents = FakeWindowAgents()
    saver = FakeStateSaver()
    runtime = runtime_for_service(config)
    service = lifecycle_service(
        tmp_path,
        config,
        supervisor,
        logind,
        agents,
        saver,
        runtime,
        clock,
    )
    config_payload["walk_interval"] += 1

    with pytest.raises(ServiceError, match="reused for different content"):
        await service.apply_config(json.dumps(config_payload))

    assert supervisor.calls == []
    service.runtime_repository.store.close()

class FakeSyncScheduler:
    def __init__(self, on_run: Callable[[], None]) -> None:
        self.on_run = on_run
        self.started = False
        self.finished = False

    async def run(self, stop_requested: asyncio.Event) -> None:
        self.started = True
        self.on_run()
        try:
            await stop_requested.wait()
        finally:
            self.finished = True

class FakeAsyncCloser:
    def __init__(self) -> None:
        self.closed = False

    async def close(self) -> None:
        self.closed = True

class FailedSyncScheduler:
    def __init__(self, failure: BaseException) -> None:
        self.failure = failure

    async def run(self, stop_requested: asyncio.Event) -> None:
        raise self.failure

@pytest.mark.asyncio
async def test_service_owns_sync_scheduler_and_network_client(
    tmp_path: Path,
    config_payload: dict[str, Any],
) -> None:
    config = decode_config(config_payload)
    clock = ActiveTimeClock(now=lambda: 0)
    supervisor = FakeSupervisor(clock)
    logind = FakeLogind()
    agents = FakeWindowAgents()
    saver = FakeStateSaver()
    runtime = runtime_for_service(config)
    service = lifecycle_service(
        tmp_path,
        config,
        supervisor,
        logind,
        agents,
        saver,
        runtime,
        clock,
    )
    scheduler = FakeSyncScheduler(service.request_stop)
    closer = FakeAsyncCloser()
    service.sync_scheduler = scheduler
    service.sync_closer = closer

    await service.run()

    assert scheduler.started
    assert scheduler.finished
    assert closer.closed

@pytest.mark.parametrize(("failure", "stop_reason"), [
    pytest.param(RuntimeError("synchronization bug"), "failure: RuntimeError", id="failure"),
    pytest.param(asyncio.CancelledError("synchronization cancelled"), "cancelled", id="cancelled"),
])
@pytest.mark.asyncio
async def test_service_propagates_background_sync_failure_and_closes_resources(
    tmp_path: Path,
    config_payload: dict[str, Any],
    caplog: pytest.LogCaptureFixture,
    failure: BaseException,
    stop_reason: str,
) -> None:
    config = decode_config(config_payload)
    clock = ActiveTimeClock(now=lambda: 0)
    supervisor = FakeSupervisor(clock)
    logind = FakeLogind()
    agents = FakeWindowAgents()
    saver = FakeStateSaver()
    runtime = runtime_for_service(config)
    service = lifecycle_service(
        tmp_path,
        config,
        supervisor,
        logind,
        agents,
        saver,
        runtime,
        clock,
    )
    closer = FakeAsyncCloser()
    service.sync_scheduler = FailedSyncScheduler(failure)
    service.sync_closer = closer

    with caplog.at_level("INFO"), pytest.raises(type(failure), match="synchronization"):
        await service.run()

    assert saver.saved == [(runtime.uid, runtime.state)]
    assert closer.closed
    assert agents.closed
    assert logind.closed
    assert f"Sanex service stopped ({stop_reason})" in caplog.text
    ActivityStore.open(tmp_path / "accounts").close()

class FakePkiPaths:
    def __init__(self, root: Path) -> None:
        self.ca = root / "ca.crt"
        self.certificate = root / "client.crt"
        self.key = root / "client.key"
        root.mkdir()

        for path in (self.ca, self.certificate, self.key):
            path.touch()

    def create_client_context(self) -> ssl.SSLContext:
        return ssl.create_default_context()

@pytest.mark.asyncio
async def test_factory_wires_sync_to_current_settings_and_account_state(
    tmp_path: Path,
    config_payload: dict[str, Any],
) -> None:
    factory = service_factory(tmp_path, config_payload, "boot-current")
    factory.logind_factory = FakeLogind
    factory.window_agents_factory = lambda path: FakeWindowAgents()
    factory.pki_paths = FakePkiPaths(tmp_path / "registered-pki")
    client = FakeAsyncCloser()
    factory.sync_client_factory = lambda context: client  # type: ignore[assignment]

    service = factory.create()

    assert service.sync_scheduler is not None
    assert service.sync_closer is client
    control = service.sync_scheduler.exchange.state
    previous = control.state_for(1001)
    config_payload["ident"] += 1

    await service.apply_config(json.dumps(config_payload))

    assert service.sync_scheduler.config() == control.config() == service.config
    assert control.state_for(1001) is not previous
    assert control.state_for(1001) is service.runtimes[1001].state
    service.runtime_repository.store.close()

def test_factory_disables_update_handler_for_safe_development(
    tmp_path: Path,
    config_payload: dict[str, Any],
) -> None:
    factory = service_factory(tmp_path, config_payload, "boot-current")
    factory.pki_paths = FakePkiPaths(tmp_path / "registered-pki")
    factory.sync_client_factory = lambda context: FakeAsyncCloser()  # type: ignore[assignment]
    factory.update_enabled = False

    service = factory.create()

    executor = service.sync_scheduler.exchange.state.command_executor
    assert executor.handlers == {}
    service.runtime_repository.store.close()

@pytest.mark.asyncio
@pytest.mark.parametrize("outcome", ["stored", "timeout", "offline"])
async def test_logout_wakes_sync_and_stop_flushes_committed_activity(
    tmp_path: Path, config_payload: dict[str, Any], monkeypatch: pytest.MonkeyPatch, outcome: str,
) -> None:
    logind = FakeLogind()
    logind.snapshot = (indicator_session(),)
    factory = service_factory(tmp_path, config_payload, "boot-current")
    factory.enforcement_enabled = False
    factory.logind_factory = lambda: logind
    factory.window_agents_factory = lambda path: FakeWindowAgents()
    factory.pki_paths = FakePkiPaths(tmp_path / "pki")
    client = AsyncMock()
    factory.sync_client_factory = lambda context: client
    factory.discovery = AsyncMock()
    factory.discovery.discover.return_value = SaneaEndpoint("192.0.2.10", 8443)
    service = factory.create()
    service.install_signal_handlers = False
    service.indicator_server = None
    workers = []
    uploaded = []

    async def exchange() -> bool:
        workers.append(asyncio.current_task())

        if len(workers) == 1:
            logind.snapshot = ()
            logind.sleep_changes.append(True)
            return True

        completed, = service.runtime_repository.store.iter_pending(1001)
        assert completed.finished is not None
        service.request_stop()
        return True

    async def upload(url: str, uid: int, batch: ActivityBatch) -> ActivityReceipt:
        assert uid == 1001 and all(worker.done() for worker in workers)
        completed, = batch.records
        uploaded.append(completed)

        if outcome == "timeout":
            await asyncio.Event().wait()

        if outcome == "offline":
            raise SyncTransportError("activity", OSError("offline"))

        return ActivityReceipt(results=(
            ActivityResult(ident=completed.ident, revision=completed.revision, status="stored"),
        ))

    if outcome == "timeout":
        monkeypatch.setattr("sanex.service.daemon.SHUTDOWN_UPLOAD_TIMEOUT", 0)

    client.upload_activity.side_effect = upload
    monkeypatch.setattr(SyncExchange, "run", staticmethod(exchange))

    await asyncio.wait_for(service.run(), timeout=2)

    assert len(workers) == 2 and workers[0] is workers[1]
    client.upload_activity.assert_awaited_once()
    client.sync.assert_not_awaited()
    client.upload_log.assert_not_awaited()
    client.close.assert_awaited_once()

    with closing(ActivityStore.open(factory.accounts_root)) as store:
        assert list(store.iter_pending(1001)) == ([] if outcome == "stored" else uploaded)
