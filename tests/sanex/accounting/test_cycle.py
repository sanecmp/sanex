"""Tests for the complete per-account processing cycle."""

import asyncio
from collections.abc import Callable
from contextlib import closing
from datetime import date
from pathlib import Path
from types import SimpleNamespace
from typing import Any
from unittest.mock import AsyncMock

import pytest
from sanelib.protocol import Config, EnforcementFailure, EnforcementFailureReason, ObservationSource, decode_config

from sanex.accounting.clock import AccountingStep
from sanex.accounting.cycle import AccountCycle, SessionObservation
from sanex.accounting.runtime import AccountRuntime
from sanex.applications.desktop import DesktopCatalog
from sanex.exceptions import AccountingError, ProcessError
from sanex.model.process import ProcessIdentity
from sanex.model.session import LoginSession, SessionState, SessionType
from sanex.model.state import RuntimeState, decode_runtime_state
from sanex.model.window import AtspiWindow, AtspiWindowSnapshot, WindowRole
from sanex.platform.process import ProcessReader, WindowProcessResolver
from sanex.service.applications import create_application_resolver, get_process_rules
from sanex.service.process_observation import ProcessObserver
from sanex.service.runtime import RuntimeRepository
from sanex.storage.activity import ActivityStore

ACTIVE_TIMESTAMP = 1_790_956_800

class FakeProcessReader:
    """Return one stable identity for the fixture browser process."""

    def __init__(self, process: ProcessIdentity) -> None:
        self.process = process

    def read(self, pid: int) -> ProcessIdentity | None:
        return self.process if pid == self.process.pid else None

class FakeTerminator:
    def __init__(self) -> None:
        self.calls: list[str] = []

    async def terminate(self, ident: str) -> None:
        self.calls.append(ident)

class FakeWindowCloser:
    def __init__(self) -> None:
        self.calls: list[AtspiWindow] = []

    async def close_window(
        self, uid: int, sess_ident: str, window: AtspiWindow
    ) -> bool:
        self.calls.append(window)
        return True

def step(timestamp: int, elapsed: int) -> AccountingStep:
    """Return one continuous accounting step."""
    return AccountingStep(timestamp, timestamp - elapsed, timestamp)

class FakeStateSaver:
    def __init__(self) -> None:
        self.states: list[tuple[int, RuntimeState]] = []

    def save(self, uid: int, state: RuntimeState) -> RuntimeState:
        snapshot = state.model_copy(deep=True)
        self.states.append((uid, snapshot))
        state.pending.clear()
        return snapshot

def account_observation(state: RuntimeState) -> tuple[SessionObservation, ProcessIdentity]:
    """Build a complete synthetic snapshot matching the persisted fixture state."""
    run = state.sess_runs[0]
    window = state.wnds[0]
    process_run = state.prc_runs[0]
    session = LoginSession(
        ident=run.sess_ident,
        uid=1001,
        login="child",
        path=f"/org/freedesktop/login1/session/_{run.sess_ident}",
        started=run.started,
        type=SessionType.WAYLAND,
        state=SessionState.ACTIVE,
        active=True,
        idle=False,
        locked=False,
    )
    observed_window = AtspiWindow(
        bus=window.bus,
        path=window.path,
        pid=window.pid,
        title="Synthetic browser",
        role=WindowRole.FRAME,
    )
    process = ProcessIdentity(
        pid=window.pid,
        parent_pid=1,
        uid=1001,
        started=window.prc_started,
        prc_name=process_run.prc_name,
        exe=process_run.exe,
    )
    return SessionObservation(
        session,
        AtspiWindowSnapshot(windows=(observed_window,)),
    ), process

def build_cycle(
    config: Config,
    state: RuntimeState,
    process: ProcessIdentity,
) -> tuple[AccountCycle, FakeTerminator, FakeWindowCloser, FakeStateSaver]:
    """Build an account cycle with observable external dependencies."""
    terminator = FakeTerminator()
    closer = FakeWindowCloser()
    saver = FakeStateSaver()
    cycle = AccountCycle(
        runtime=AccountRuntime(1001, state),
        config=config,
        process_resolver=WindowProcessResolver(FakeProcessReader(process)),
        terminator=terminator,
        window_closer=closer,
        state_saver=saver,
    )
    return cycle, terminator, closer, saver

@pytest.mark.asyncio
async def test_complete_snapshot_updates_all_counters_and_saves_periodically(
    config_payload: dict[str, Any],
    runtime_payload: dict[str, Any],
) -> None:
    config = decode_config(config_payload)
    state = decode_runtime_state(runtime_payload)
    state.occurrences[0].date = date(2026, 10, 2)
    observation, process = account_observation(state)
    cycle, terminator, closer, saver = build_cycle(config, state, process)

    first = await cycle.run((observation,), step(ACTIVE_TIMESTAMP, 1))
    second = await cycle.run((observation,), step(ACTIVE_TIMESTAMP + 1, 1))
    third = await cycle.run((observation,), step(ACTIVE_TIMESTAMP + 5, 4))

    assert first.saved
    assert not second.saved
    assert third.saved
    assert len(saver.states) == 2
    assert state.sess_runs[0].duration == 3023
    assert state.observed_at == ACTIVE_TIMESTAMP + 5
    assert saver.states[-1][1].observed_at == ACTIVE_TIMESTAMP + 5
    assert state.prc_runs[0].duration == 3143
    assert state.occurrences[0].sessions[0].spent == 818
    assert state.occurrences[0].apps[0].spent == 924
    assert state.pending == []
    assert terminator.calls == []
    assert closer.calls == []

@pytest.mark.asyncio
@pytest.mark.parametrize("departed", [False, True])
async def test_midnight_splits_a_session_without_backdating_a_new_login(
    config_payload: dict[str, Any], runtime_payload: dict[str, Any], departed: bool,
) -> None:
    intervals = config_payload["schedules"][0]["intervals"]
    intervals.append(dict(intervals[0], ident=502, weekdays=[5], since=0, till=60))
    state = decode_runtime_state(runtime_payload)
    state.occurrences[0].date = date(2026, 10, 2)
    previous, process = account_observation(state)
    cycle, terminator, closer, _ = build_cycle(decode_config(config_payload), state, process)
    midnight = ACTIVE_TIMESTAMP + 3_600
    new_login = previous.session.model_copy(update={"ident": "4", "started": midnight + 2})
    new = SessionObservation(new_login, AtspiWindowSnapshot())
    sessions = (new,) if departed else (previous, new)

    await cycle.run((previous,), step(midnight - 2, 0))
    await cycle.run(sessions, step(midnight + 3, 5))

    friday, saturday = state.occurrences
    assert friday.sessions[0].spent == 814
    assert friday.apps[0].spent == 920
    assert saturday.apps[0].spent == 3
    assert [(usage.ident, usage.spent, usage.active) for usage in saturday.sessions] == [
        ("3", 3, not departed), ("4", 0, True),
    ]
    assert not closer.calls
    assert not terminator.calls

@pytest.mark.asyncio
async def test_application_inherited_from_dbus_is_reported_and_finished(
    config_payload: dict[str, Any],
    runtime_payload: dict[str, Any],
) -> None:
    config = decode_config(config_payload)
    state = decode_runtime_state(runtime_payload)
    state.occurrences[0].date = date(2026, 10, 2)
    observation, process = account_observation(state)
    process = process.model_copy(
        update={
            "prc_name": "Telegram",
            "exe": "/home/example/soft/Telegram/Telegram",
            "cgroup": "/user.slice/user-1001.slice/user@1001.service/session.slice/dbus.service",
        },
    )
    state.prc_runs.clear()
    state.wnds.clear()
    cycle, _terminator, _closer, saver = build_cycle(config, state, process)
    cycle.enforcement_enabled = False
    closed = SessionObservation(observation.session, AtspiWindowSnapshot())

    first = await cycle.run((observation,), step(ACTIVE_TIMESTAMP, 0))
    started = await cycle.run((observation,), step(ACTIVE_TIMESTAMP + 5, 5))
    ongoing = await cycle.run((observation,), step(ACTIVE_TIMESTAMP + 10, 5))
    finished = await cycle.run((closed,), step(ACTIVE_TIMESTAMP + 12, 2))

    assert first.records == ()
    assert [record.kind for record in started.records] == ["application"]
    assert started.records[0].session_ident == state.sess_runs[0].run_ident
    assert started.records[0].prc_name == "Telegram"
    assert started.records[0].exe == process.exe
    assert ongoing.records == ()
    assert [record.kind for record in finished.records] == ["application"]
    assert finished.records[0].ident == started.records[0].ident
    assert finished.records[0].segments == ((ACTIVE_TIMESTAMP, ACTIVE_TIMESTAMP + 12),)
    assert saver.states[-1][1].pending == list(finished.records)
    assert state.prc_runs == []
    assert state.wnds == []

@pytest.mark.asyncio
@pytest.mark.parametrize("source", [ObservationSource.ATSPI, ObservationSource.EWMH])
async def test_windowless_launch_survives_window_outage_without_duplicate_usage(
    tmp_path: Path, process_create: Callable[..., ProcessIdentity], source: ObservationSource,
    config_payload: dict[str, Any], runtime_payload: dict[str, Any],
) -> None:
    config = decode_config(config_payload)
    state = decode_runtime_state(runtime_payload)
    observation, browser = account_observation(state)
    session = observation.session
    initial_duration = state.sess_runs[0].duration
    assert observation.snapshot is not None
    window, = observation.snapshot.windows
    visible = SessionObservation(session, AtspiWindowSnapshot(windows=(window.model_copy(update={"source": source}),)))
    unavailable = SessionObservation(session, None)
    opening = SessionObservation(session.model_copy(update={"state": SessionState.OPENING}), None)
    state.prc_runs.clear()
    state.wnds.clear()
    state.occurrences.clear()
    process_create(
        pid=browser.pid, started=browser.started, name=browser.prc_name, exe=browser.exe,
        environment={"XDG_SESSION_ID": session.ident},
    )
    reader = ProcessReader(tmp_path)
    applications = create_application_resolver(tmp_path, catalog=DesktopCatalog(directories=()))
    observer = ProcessObserver(reader.list_pids, applications, get_process_rules(config), clock=lambda: 0)
    cycle = AccountCycle(
        AccountRuntime(session.uid, state), config, WindowProcessResolver(reader, applications, observer),
        FakeTerminator(), FakeWindowCloser(), FakeStateSaver(),
    )

    await cycle.run((opening,), step(ACTIVE_TIMESTAMP - 1, 0))
    assert not state.prc_runs

    initial = await cycle.run((unavailable,), step(ACTIVE_TIMESTAMP, 0))
    launch, = state.prc_runs
    assert initial.records == ()
    assert not state.wnds
    assert launch.observed_via == ObservationSource.PROCESS

    started = await cycle.run((visible,), step(ACTIVE_TIMESTAMP + 5, 5))
    tracked, = state.wnds

    missing = await cycle.run((unavailable,), step(ACTIVE_TIMESTAMP + 10, 5))
    assert state.wnds == [tracked]
    assert launch.wnds == [tracked.ident]

    restored = await cycle.run((visible,), step(ACTIVE_TIMESTAMP + 15, 5))
    assert state.wnds == [tracked]
    assert state.prc_runs == [launch]
    assert launch.duration == 15

    (tmp_path / f"{browser.pid}").rename(tmp_path / "exited")
    closed = SessionObservation(session, AtspiWindowSnapshot())
    finished = await cycle.run((closed,), step(ACTIVE_TIMESTAMP + 20, 5))

    first, = started.records
    last, = finished.records
    assert missing.records == restored.records == ()
    assert first.ident == last.ident == launch.run_ident
    assert first.session_ident == last.session_ident == state.sess_runs[0].run_ident
    assert first.finished is None
    assert last.finished == ACTIVE_TIMESTAMP + 20
    assert last.segments == ((ACTIVE_TIMESTAMP, ACTIVE_TIMESTAMP + 20),)
    assert state.sess_runs[0].duration == initial_duration + 20
    assert not state.wnds
    assert not state.prc_runs

@pytest.mark.asyncio
async def test_windowless_quota_closes_only_the_matching_window_when_available(
    tmp_path: Path, process_create: Callable[..., ProcessIdentity],
    config_payload: dict[str, Any], runtime_payload: dict[str, Any],
) -> None:
    rules = config_payload["schedules"][0]["intervals"][0]["apps"]
    rules[0].update(max_time=1800, max_launches=1)
    rules.append({"application": 702, "max_time": 0})
    config_payload["applications"].append({
        "ident": 702, "name": "Empty title", "detections": [{"wnd_title": "^$", "wnd_title_match": "regex"}],
    })
    config = decode_config(config_payload)
    state = decode_runtime_state(runtime_payload)
    observation, browser = account_observation(state)
    session = observation.session
    assert observation.snapshot is not None
    window, = observation.snapshot.windows
    state.prc_runs.clear()
    state.wnds.clear()
    state.occurrences.clear()
    environment = {"XDG_SESSION_ID": session.ident}

    for pid in (browser.pid, browser.pid + 1):
        process_create(
            pid=pid, started=browser.started, name=browser.prc_name, exe=browser.exe, environment=environment,
        )

    other = process_create(pid=browser.pid + 2, name="editor", exe="/bin/editor", environment=environment)
    editor = window.model_copy(update={"pid": other.pid, "path": "/editor", "title": "Editor"})
    hidden = SessionObservation(session, None)
    background = SessionObservation(session, AtspiWindowSnapshot(windows=(editor,)))
    visible = SessionObservation(session, AtspiWindowSnapshot(windows=(editor, window)))
    reader = ProcessReader(tmp_path)
    applications = create_application_resolver(tmp_path, catalog=DesktopCatalog(directories=()))
    observer = ProcessObserver(reader.list_pids, applications, get_process_rules(config), clock=lambda: 0)
    terminator = FakeTerminator()
    closer = FakeWindowCloser()
    cycle = AccountCycle(
        AccountRuntime(session.uid, state), config, WindowProcessResolver(reader, applications, observer),
        terminator, closer, FakeStateSaver(),
    )

    await cycle.run((hidden,), step(ACTIVE_TIMESTAMP, 0))
    before = await cycle.run((background,), step(ACTIVE_TIMESTAMP + 1200, 1200))
    usage, = state.occurrences[0].apps
    assert (usage.ident, usage.spent, usage.launches) == (701, 1200, 1)
    assert not before.app_decision.windowless_over_limit
    assert len(state.prc_runs) == 3

    exhausted = await cycle.run((hidden,), step(ACTIVE_TIMESTAMP + 1800, 600))
    assert usage.spent == 1800
    assert exhausted.app_decision.windowless_over_limit == (701,)
    assert not closer.calls

    reachable = await cycle.run((visible,), step(ACTIVE_TIMESTAMP + 1801, 1))
    assert not reachable.app_decision.windowless_over_limit
    assert (usage.spent, usage.launches) == (1801, 1)
    assert closer.calls == [window]
    assert not terminator.calls

@pytest.mark.asyncio
async def test_disabled_enforcement_keeps_accounting_without_external_actions(
    config_payload: dict[str, Any],
    runtime_payload: dict[str, Any],
) -> None:
    config = decode_config(config_payload)
    state = decode_runtime_state(runtime_payload)
    observation, process = account_observation(state)
    cycle, _terminator, _closer, _saver = build_cycle(config, state, process)
    cycle.enforcement_enabled = False
    session_enforce = AsyncMock(return_value=True)
    app_enforce = AsyncMock(return_value=())
    cycle._session_enforcer = SimpleNamespace(enforce=session_enforce)
    cycle._app_enforcer = SimpleNamespace(enforce=app_enforce)

    result = await cycle.run((observation,), step(ACTIVE_TIMESTAMP, 1))

    assert result.session_decisions
    session_enforce.assert_not_awaited()
    app_enforce.assert_not_awaited()

@pytest.mark.asyncio
async def test_missing_session_finishes_session_and_process_in_one_checkpoint(
    config_payload: dict[str, Any],
    runtime_payload: dict[str, Any],
) -> None:
    config = decode_config(config_payload)
    state = decode_runtime_state(runtime_payload)
    _observation, process = account_observation(state)
    cycle, _terminator, _closer, saver = build_cycle(config, state, process)

    result = await cycle.run((), step(ACTIVE_TIMESTAMP, 5))

    assert [record.kind for record in result.records] == ["session", "application"]
    assert all(record.finished == ACTIVE_TIMESTAMP for record in result.records)
    assert saver.states[-1][0] == 1001
    assert saver.states[-1][1].pending == list(result.records)
    assert state.sess_runs == []
    assert state.prc_runs == []
    assert state.wnds == []

@pytest.mark.asyncio
async def test_disabled_collection_clears_live_state_without_records(
    config_payload: dict[str, Any],
    runtime_payload: dict[str, Any],
) -> None:
    config_payload.update(accounts=[{"uid": 1001, "mode": "disabled"}], schedules=[], applications=[])
    config = decode_config(config_payload)
    state = decode_runtime_state(runtime_payload)
    observation, process = account_observation(state)
    state.occurrences[0].sessions[0].terminate_requested = ACTIVE_TIMESTAMP
    cycle, terminator, closer, saver = build_cycle(config, state, process)

    result = await cycle.run((observation,), step(ACTIVE_TIMESTAMP, 1))

    assert result.records == ()
    assert result.session_decisions == ()
    assert result.app_decision.blocked == ()
    assert result.saved
    assert state.sess_runs == []
    assert state.prc_runs == []
    assert state.wnds == []
    assert not state.occurrences[0].sessions[0].active
    assert state.occurrences[0].sessions[0].terminate_requested is None
    assert state.occurrences[0].apps[0].active_wnds == []
    assert terminator.calls == []
    assert closer.calls == []
    assert state.pending == []
    assert len(saver.states) == 1

@pytest.mark.asyncio
async def test_foreign_session_is_rejected_before_state_changes(
    config_payload: dict[str, Any],
    runtime_payload: dict[str, Any],
) -> None:
    config = decode_config(config_payload)
    state = decode_runtime_state(runtime_payload)
    observation, process = account_observation(state)
    foreign = SessionObservation(
        observation.session.model_copy(update={"uid": 1002}),
        observation.snapshot,
    )
    cycle, _terminator, _closer, saver = build_cycle(config, state, process)

    with pytest.raises(AccountingError, match="belongs to UID 1002"):
        await cycle.run((foreign,), step(ACTIVE_TIMESTAMP, 1))

    assert state.sess_runs[0].duration == 3017
    assert saver.states == []

@pytest.mark.asyncio
async def test_unavailable_window_snapshot_preserves_objects_and_advances_known_usage(
    config_payload: dict[str, Any],
    runtime_payload: dict[str, Any],
) -> None:
    config = decode_config(config_payload)
    state = decode_runtime_state(runtime_payload)
    state.occurrences[0].date = date(2026, 10, 2)
    observation, process = account_observation(state)
    unavailable = SessionObservation(observation.session, None)
    cycle, _terminator, closer, _saver = build_cycle(config, state, process)

    result = await cycle.run((unavailable,), step(ACTIVE_TIMESTAMP, 5))

    assert result.app_decision.blocked == ()
    assert state.prc_runs[0].duration == 3142
    assert state.wnds[0].ident == 42
    assert state.occurrences[0].apps[0].spent == 923
    assert state.occurrences[0].apps[0].active_wnds == [42]
    assert closer.calls == []
    assert state.pending == []

@pytest.mark.asyncio
async def test_recovered_window_snapshot_continues_existing_process_run(
    config_payload: dict[str, Any],
    runtime_payload: dict[str, Any],
) -> None:
    config = decode_config(config_payload)
    state = decode_runtime_state(runtime_payload)
    state.occurrences[0].date = date(2026, 10, 2)
    observation, process = account_observation(state)
    unavailable = SessionObservation(observation.session, None)
    process_run = state.prc_runs[0]
    cycle, _terminator, closer, _saver = build_cycle(config, state, process)

    await cycle.run((unavailable,), step(ACTIVE_TIMESTAMP, 5))
    result = await cycle.run((observation,), step(ACTIVE_TIMESTAMP + 5, 1))

    assert result.records == ()
    assert state.prc_runs == [process_run]
    assert state.prc_runs[0] is process_run
    assert process_run.duration == 3143
    assert process_run.wnds == [42]
    assert state.wnds[0].ident == 42
    assert closer.calls == []
    assert state.pending == []

@pytest.mark.asyncio
async def test_calendar_correction_uses_previous_timeline_for_all_runs_and_monotonic_quota_cost(
    config_payload: dict[str, Any], runtime_payload: dict[str, Any],
) -> None:
    config = decode_config(config_payload)
    state = decode_runtime_state(runtime_payload)
    state.occurrences[0].date = date(2026, 10, 2)
    observation, process = account_observation(state)
    cycle, terminator, closer, saver = build_cycle(config, state, process)
    await cycle.run((observation,), step(ACTIVE_TIMESTAMP, 0))
    correction = AccountingStep(ACTIVE_TIMESTAMP, ACTIVE_TIMESTAMP, ACTIVE_TIMESTAMP + 2, interrupted=True)

    result = await cycle.run((observation,), correction)
    assert result.saved
    assert len(saver.states) == 2

    await cycle.run((observation,), step(ACTIVE_TIMESTAMP + 2, 2))
    repeated = (ACTIVE_TIMESTAMP, ACTIVE_TIMESTAMP + 2)

    for run in (state.sess_runs[0], state.prc_runs[0]):
        assert run.segments[-2:] == [repeated, repeated]

    assert state.occurrences[0].sessions[0].spent == 816
    assert state.occurrences[0].apps[0].spent == 922
    assert not closer.calls
    assert not terminator.calls

@pytest.mark.asyncio
@pytest.mark.parametrize("outcome", ["missing", "closing", "allowed", "denied"])
async def test_restart_rechecks_session_and_current_policy_after_interrupted_termination(
    tmp_path: Path, config_payload: dict[str, Any], runtime_payload: dict[str, Any], outcome: str,
) -> None:
    config = decode_config(config_payload)
    state = decode_runtime_state(runtime_payload)
    state.occurrences[0].date = date(2026, 10, 2)
    state.break_till = ACTIVE_TIMESTAMP + 10
    observation, process = account_observation(state)
    interrupted = AsyncMock()
    interrupted.terminate.side_effect = asyncio.CancelledError

    with closing(ActivityStore.open(tmp_path)) as store:
        cycle = AccountCycle(
            AccountRuntime(1001, state), config, WindowProcessResolver(FakeProcessReader(process)),
            interrupted, FakeWindowCloser(), store,
        )

        with pytest.raises(asyncio.CancelledError, match=r"^$"):
            await cycle.run((observation,), step(ACTIVE_TIMESTAMP, 0))

        interrupted.terminate.assert_awaited_once_with("3")

    with closing(ActivityStore.open(tmp_path)) as store:
        restored = RuntimeRepository(store, state.boot_ident).load(config.accounts[0], config)
        assert restored.sess_runs[0].terminate_requested == ACTIVE_TIMESTAMP
        terminator = FakeTerminator()
        cycle = AccountCycle(
            AccountRuntime(1001, restored), config, WindowProcessResolver(FakeProcessReader(process)),
            terminator, FakeWindowCloser(), store,
        )
        resumed = ACTIVE_TIMESTAMP + (15 if outcome == "allowed" else 5)

        if outcome == "closing":
            session = observation.session.model_copy(update={"state": SessionState.CLOSING})
            observation = SessionObservation(session, None)

        current = () if outcome == "missing" else (observation,)
        result = await cycle.run(current, step(resumed, 1), existing=True)
        assert terminator.calls == (["3"] if outcome == "denied" else [])

        if not current:
            assert len(result.records) == 2
            assert all(record.finished == ACTIVE_TIMESTAMP for record in result.records)

        elif outcome == "allowed":
            assert restored.sess_runs[0].terminate_requested is None

        await cycle.run(current, step(resumed + 1, 1))
        assert terminator.calls == (["3"] if outcome == "denied" else [])

@pytest.mark.asyncio
async def test_interrupted_window_close_queues_one_failure_after_reopening_checkpoint(
    tmp_path: Path, config_payload: dict[str, Any], runtime_payload: dict[str, Any],
) -> None:
    config_payload["schedules"][0]["intervals"][0]["apps"][0]["max_time"] = 900
    config = decode_config(config_payload)
    state = decode_runtime_state(runtime_payload)
    state.occurrences[0].date = date(2026, 10, 2)
    observation, process = account_observation(state)
    closer = AsyncMock()
    closer.close_window.side_effect = asyncio.CancelledError

    with closing(ActivityStore.open(tmp_path)) as store:
        cycle = AccountCycle(
            AccountRuntime(1001, state), config, WindowProcessResolver(FakeProcessReader(process)),
            FakeTerminator(), closer, store,
        )

        with pytest.raises(asyncio.CancelledError, match=r"^$"):
            await cycle.run((observation,), step(ACTIVE_TIMESTAMP, 0))

        closer.close_window.assert_awaited_once()

    with closing(ActivityStore.open(tmp_path)) as store:
        restored = RuntimeRepository(store, state.boot_ident).load(config.accounts[0], config)
        assert restored.wnds[0].close_attempt is not None
        cycle = AccountCycle(
            AccountRuntime(1001, restored), config, WindowProcessResolver(FakeProcessReader(process)),
            FakeTerminator(), closer, store,
        )
        await cycle.run((observation,), step(ACTIVE_TIMESTAMP + 60, 0), existing=True)
        await cycle.run((observation,), step(ACTIVE_TIMESTAMP + 61, 1))
        closer.close_window.assert_awaited_once()
        failures = [record for record in store.iter_pending(1001) if isinstance(record, EnforcementFailure)]
        assert len(failures) == 1
        assert failures[0].reason is EnforcementFailureReason.CLOSE_TIMEOUT
        assert failures[0].wnd_ident == 42

@pytest.mark.asyncio
async def test_imported_runs_need_confirmation_even_without_a_duration_threshold(
    config_payload: dict[str, Any], runtime_payload: dict[str, Any],
) -> None:
    config_payload["min_prc_duration"] = 0
    config = decode_config(config_payload)
    state = decode_runtime_state(runtime_payload)
    state.occurrences[0].date = date(2026, 10, 2)
    observation, process = account_observation(state)

    for run in (state.sess_runs[0], state.prc_runs[0]):
        run.interrupt()
        run.duration = 0
        run.segments.clear()
        run.reported = False

    cycle, _terminator, _closer, _saver = build_cycle(config, state, process)
    unavailable = SessionObservation(observation.session, None)
    first = await cycle.run((unavailable,), step(ACTIVE_TIMESTAMP, 1), existing=True)
    still_unavailable = await cycle.run((unavailable,), step(ACTIVE_TIMESTAMP + 10, 10))
    observed = await cycle.run((observation,), step(ACTIVE_TIMESTAMP + 11, 1))

    assert [record.kind for record in first.records] == ["session"]
    assert first.records[0].segments == ()
    assert still_unavailable.records == ()
    assert [record.kind for record in observed.records] == ["application"]
    assert observed.records[0].segments == ()
    assert observed.records[0].session_ident == first.records[0].ident
    assert state.occurrences[0].sessions[0].spent == 823
    assert state.occurrences[0].apps[0].spent == 929

@pytest.mark.asyncio
async def test_unreadable_process_does_not_prevent_session_termination(
    config_payload: dict[str, Any], runtime_payload: dict[str, Any], monkeypatch: pytest.MonkeyPatch,
) -> None:
    config_payload["schedules"][0]["intervals"][0]["max_duration"] = 817
    state = decode_runtime_state(runtime_payload)
    state.occurrences[0].date = date(2026, 10, 2)
    observation, process = account_observation(state)
    cycle, terminator, closer, _saver = build_cycle(decode_config(config_payload), state, process)

    def fail_read(pid: int) -> None:
        raise ProcessError(pid, PermissionError("unreadable"))

    monkeypatch.setattr(cycle.process_resolver.reader, "read", fail_read)
    result = await cycle.run((observation,), step(ACTIVE_TIMESTAMP, 5))

    assert result.saved
    assert terminator.calls == ["3"]
    assert state.occurrences[0].sessions[0].spent == 817
    assert state.prc_runs[0].duration == 3142
    assert state.occurrences[0].apps[0].spent == 923
    assert not closer.calls

@pytest.mark.asyncio
@pytest.mark.parametrize("apply", [True, False])
async def test_departing_session_spends_last_step_before_break_check(
    config_payload: dict[str, Any], runtime_payload: dict[str, Any], apply: bool,
) -> None:

    if not apply:
        config_payload.update(accounts=[{"uid": 1001, "mode": "observe"}], schedules=[], applications=[])

    state = decode_runtime_state(runtime_payload)
    state.occurrences[0].date = date(2026, 10, 2)
    usage = state.occurrences[0].sessions[0]
    usage.spent = 5760
    observation, process = account_observation(state)
    cycle, _terminator, _closer, _saver = build_cycle(decode_config(config_payload), state, process)

    await cycle.run((observation,), step(ACTIVE_TIMESTAMP, 0))
    await cycle.run((), step(ACTIVE_TIMESTAMP + 5, 5))

    assert usage.spent == (5765 if apply else 5760)
    assert state.break_till == (ACTIVE_TIMESTAMP + 5 + 7200 if apply else None)
    assert not usage.active

@pytest.mark.asyncio
async def test_idle_walks_preserve_last_observation(
    config_payload: dict[str, Any], runtime_payload: dict[str, Any],
) -> None:
    state = decode_runtime_state(runtime_payload)
    _observation, process = account_observation(state)
    cycle, _terminator, _closer, _saver = build_cycle(decode_config(config_payload), state, process)

    await cycle.run((), step(ACTIVE_TIMESTAMP, 1))
    previous = state.model_copy(deep=True)
    await cycle.run((), step(ACTIVE_TIMESTAMP + 5, 5))
    await cycle.run((), step(ACTIVE_TIMESTAMP + 7 * 86400, 0))

    assert state.observed_at == ACTIVE_TIMESTAMP
    assert state == previous

@pytest.mark.asyncio
async def test_failed_application_accounting_cannot_bypass_session_quota(
    config_payload: dict[str, Any], runtime_payload: dict[str, Any],
) -> None:
    config_payload["schedules"][0]["intervals"][0]["max_duration"] = 817
    state = decode_runtime_state(runtime_payload)
    state.occurrences[0].date = date(2026, 10, 2)
    observation, process = account_observation(state)
    state.prc_runs[0].exe = "/stale/path"
    cycle, terminator, closer, saver = build_cycle(decode_config(config_payload), state, process)

    with pytest.raises(AccountingError, match="stable process identity changed"):
        await cycle.run((observation,), step(ACTIVE_TIMESTAMP, 5))

    assert terminator.calls == ["3"]
    assert saver.states[-1][1].occurrences[0].sessions[0].spent == 817
    assert not closer.calls

@pytest.mark.asyncio
async def test_unreadable_owner_preserves_its_run_without_exempting_other_windows(
    config_payload: dict[str, Any], runtime_payload: dict[str, Any], monkeypatch: pytest.MonkeyPatch,
) -> None:
    config_payload["schedules"][0]["intervals"][0]["apps"][0]["max_time"] = 920
    state = decode_runtime_state(runtime_payload)
    state.occurrences[0].date = date(2026, 10, 2)
    observation, browser = account_observation(state)
    assert observation.snapshot is not None
    window, = observation.snapshot.windows
    editor = browser.model_copy(update={"pid": browser.pid + 1, "prc_name": "editor", "exe": "/bin/editor"})
    other = window.model_copy(update={"pid": editor.pid, "bus": ":1.189"})
    both = SessionObservation(observation.session, AtspiWindowSnapshot(windows=(other, window)))
    cycle, _terminator, closer, _saver = build_cycle(decode_config(config_payload), state, browser)
    readable = True

    def read(pid: int) -> ProcessIdentity | None:

        if pid == editor.pid and not readable:
            raise ProcessError(pid, PermissionError("unreadable"))

        return {browser.pid: browser, editor.pid: editor}.get(pid)

    monkeypatch.setattr(cycle.process_resolver.reader, "read", read)
    await cycle.run((both,), step(ACTIVE_TIMESTAMP, 0))
    editor_run = next(run for run in state.prc_runs if run.prc_name == "editor")

    readable = False
    await cycle.run((both,), step(ACTIVE_TIMESTAMP + 5, 5))

    assert closer.calls == [window]
    assert editor_run in state.prc_runs
    assert editor_run.duration == 5
    assert editor_run.wnds == [43]

@pytest.mark.asyncio
@pytest.mark.parametrize("closing", [True, False])
async def test_slow_termination_warns_only_once_for_a_still_usable_session(
    config_payload: dict[str, Any], runtime_payload: dict[str, Any], caplog: pytest.LogCaptureFixture, closing: bool,
) -> None:
    config_payload["schedules"][0]["intervals"][0]["max_duration"] = 817
    state = decode_runtime_state(runtime_payload)
    state.occurrences[0].date = date(2026, 10, 2)
    observation, process = account_observation(state)
    cycle, terminator, closer, saver = build_cycle(decode_config(config_payload), state, process)
    await cycle.run((observation,), step(ACTIVE_TIMESTAMP, 5))

    if closing:
        observation = SessionObservation(observation.session.model_copy(update={"state": SessionState.CLOSING}), None)

    await cycle.run((observation,), step(ACTIVE_TIMESTAMP + 29, 29))
    assert "remains available" not in caplog.text

    await cycle.run((observation,), step(ACTIVE_TIMESTAMP + 30, 1))
    await cycle.run((observation,), step(ACTIVE_TIMESTAMP + 60, 30))

    assert terminator.calls == ["3"]
    assert caplog.text.count("remains available") == (0 if closing else 1)
