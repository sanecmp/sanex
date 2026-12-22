"""Tests for reconciling AT-SPI windows with mutable runtime state."""

from contextlib import closing
from pathlib import Path
from typing import Any
from uuid import uuid4

import pytest
from sanelib.protocol import Actor, ApplicationIdentity, ApplicationSnapshot, ObservationSource

from sanex.accounting.runtime import AccountRuntime
from sanex.model.process import ProcessIdentity
from sanex.model.state import ProcessRun, WindowState, decode_runtime_state
from sanex.model.window import (
    AtspiWindow,
    AtspiWindowReference,
    AtspiWindowSnapshot,
    WindowRole,
)
from sanex.platform.process import ProcessWindowGroup
from sanex.storage.activity import ActivityStore


def existing_group(runtime_payload: dict[str, Any], extra_window: bool = False) -> ProcessWindowGroup:
    """Build a process group matching the active fixture run."""
    state = decode_runtime_state(runtime_payload)
    existing = state.wnds[0]
    process_run = state.prc_runs[0]
    process = ProcessIdentity(
        pid=existing.pid,
        parent_pid=1,
        uid=1001,
        started=existing.prc_started,
        prc_name=process_run.prc_name,
        exe=process_run.exe,
    )
    windows = [
        AtspiWindow(
            bus=existing.bus,
            path=existing.path,
            pid=existing.pid,
            title="Browser",
            role=WindowRole.FRAME,
        )
    ]

    if extra_window:
        windows.append(
            AtspiWindow(
                bus=existing.bus,
                path="/org/a11y/atspi/accessible/125",
                pid=existing.pid,
                title="Second window",
                role=WindowRole.FRAME,
            )
        )

    return ProcessWindowGroup(
        process=process,
        windows=tuple(windows),
        owners=(process,),
    )

def test_preserves_window_identity_and_extends_existing_run(
    runtime_payload: dict[str, Any],
) -> None:
    state = decode_runtime_state(runtime_payload)
    existing_run = state.prc_runs[0]

    result = AccountRuntime(1001, state).reconcile_windows(
        sess_ident="3",
        groups=(existing_group(runtime_payload, extra_window=True),),
        snapshot=AtspiWindowSnapshot(),
        timestamp=1_790_845_600,
        elapsed=5,
    )

    assert [window.state.ident for window in result.windows] == [42, 43]
    assert result.started == ()
    assert result.ended == ()
    assert state.wnd_seq == 43
    assert state.prc_runs == [existing_run]
    assert existing_run.duration == 3142
    assert existing_run.wnds == [42, 43]

def test_replaces_worker_window_without_starting_another_application_run(
    runtime_payload: dict[str, Any],
) -> None:
    state = decode_runtime_state(runtime_payload)
    run = state.prc_runs[0]
    root = ProcessIdentity(
        pid=state.wnds[0].pid,
        parent_pid=1,
        uid=1001,
        started=state.wnds[0].prc_started,
        prc_name=run.prc_name,
        exe=run.exe,
    )
    run.group_ident = f"{root.pid}:{root.started}"
    worker = ProcessIdentity(
        pid=root.pid + 1,
        parent_pid=root.pid,
        uid=root.uid,
        started=root.started + 10,
        prc_name=root.prc_name,
        exe=root.exe,
    )
    observed = AtspiWindow(
        bus=state.wnds[0].bus,
        path="/org/a11y/atspi/accessible/worker",
        pid=worker.pid,
        title="Browser",
        role=WindowRole.FRAME,
    )
    group = ProcessWindowGroup(
        process=root,
        windows=(observed,),
        owners=(worker,),
    )

    result = AccountRuntime(1001, state).reconcile_windows(
        sess_ident="3",
        groups=(group,),
        snapshot=AtspiWindowSnapshot(),
        timestamp=1_790_845_600,
        elapsed=5,
    )

    assert result.started == ()
    assert result.ended == ()
    assert state.prc_runs == [run]
    assert run.wnds == [43]
    assert state.wnds[0].pid == worker.pid
    assert result.windows[0].process == root

def test_preserves_run_when_its_available_process_root_changes(
    runtime_payload: dict[str, Any],
) -> None:
    state = decode_runtime_state(runtime_payload)
    run = state.prc_runs[0]
    previous = existing_group(runtime_payload)
    root = previous.process.model_copy(update={"pid": 6400, "started": 5_753_000})
    owner = previous.process.model_copy(update={"parent_pid": root.pid})
    group = ProcessWindowGroup(process=root, windows=previous.windows, owners=(owner,))

    result = AccountRuntime(1001, state).reconcile_windows(
        sess_ident="3",
        groups=(group,),
        snapshot=AtspiWindowSnapshot(),
        timestamp=1_790_845_600,
        elapsed=5,
    )

    assert result.started == ()
    assert result.ended == ()
    assert state.prc_runs == [run]
    assert run.group_ident == group.ident
    assert run.wnds == [42]
    assert run.duration == 3142

def test_missing_windows_end_run_after_charging_final_interval(
    runtime_payload: dict[str, Any],
) -> None:
    state = decode_runtime_state(runtime_payload)
    existing_run = state.prc_runs[0]

    result = AccountRuntime(1001, state).reconcile_windows(
        sess_ident="3",
        groups=(),
        snapshot=AtspiWindowSnapshot(),
        timestamp=1_790_845_600,
        elapsed=5,
    )

    assert result.windows == ()
    assert result.started == ()
    assert result.ended == (existing_run,)
    assert existing_run.duration == 3142
    assert state.wnds == []
    assert state.prc_runs == []

def test_application_segments_exclude_sleep_and_include_existing_unobserved_accounting(
    runtime_payload: dict[str, Any],
) -> None:
    state = decode_runtime_state(runtime_payload)
    group = existing_group(runtime_payload)
    state.prc_runs = []
    state.wnds = []
    runtime = AccountRuntime(1001, state)
    timestamp = 1_790_845_600

    runtime.reconcile_windows("3", (group,), AtspiWindowSnapshot(), timestamp, 0)
    runtime.create_process_records((), 0, timestamp)
    runtime.reconcile_windows("3", (group,), AtspiWindowSnapshot(), timestamp + 600, 600)
    runtime.reconcile_windows("3", (group,), AtspiWindowSnapshot(), timestamp + 3_600, 0)
    runtime.advance_unobserved_processes("3", 300, timestamp=timestamp + 3_900)
    ended = runtime.reconcile_windows("3", (), AtspiWindowSnapshot(), timestamp + 4_200, 300)
    records = runtime.create_process_records(ended.ended, 0, timestamp + 4_200)

    assert len(records) == 1
    assert records[0].finished == timestamp + 4_200
    assert records[0].session_ident == state.sess_runs[0].run_ident
    assert records[0].segments == (
        (timestamp, timestamp + 600),
        (timestamp + 3_600, timestamp + 4_200),
    )

@pytest.mark.parametrize("scope", ["application", "window"])
def test_inaccessible_snapshot_part_preserves_its_existing_process_run(
    runtime_payload: dict[str, Any],
    scope: str,
) -> None:
    state = decode_runtime_state(runtime_payload)
    existing_window = state.wnds[0]
    existing_run = state.prc_runs[0]

    if scope == "application":
        snapshot = AtspiWindowSnapshot(unavailable_buses=(existing_window.bus,))

    else:
        group = existing_group(runtime_payload, extra_window=True)
        AccountRuntime(1001, state).reconcile_windows("3", (group,), AtspiWindowSnapshot(), 1_790_845_595, 0)
        assert existing_run.wnds == [42, 43]
        snapshot = AtspiWindowSnapshot(
            unavailable_windows=(
                AtspiWindowReference(
                    bus=existing_window.bus,
                    path=existing_window.path,
                ),
            ),
        )

    result = AccountRuntime(1001, state).reconcile_windows(
        sess_ident="3",
        groups=(),
        snapshot=snapshot,
        timestamp=1_790_845_600,
        elapsed=5,
    )

    assert result.started == ()
    assert result.ended == ()
    assert state.wnds == [existing_window]
    assert state.prc_runs == [existing_run]
    assert existing_run.duration == 3142
    assert existing_run.wnds == [42]

    recovered = AccountRuntime(1001, state).reconcile_windows(
        "3", (existing_group(runtime_payload),), AtspiWindowSnapshot(), 1_790_845_605, 5,
    )
    assert recovered.started == recovered.ended == ()

def test_pid_reuse_creates_new_window_and_process_run(
    runtime_payload: dict[str, Any],
) -> None:
    state = decode_runtime_state(runtime_payload)
    old_run = state.prc_runs[0]
    group = existing_group(runtime_payload)
    replacement_process = group.process.model_copy(update={"started": group.process.started + 1})
    replacement = ProcessWindowGroup(
        process=replacement_process,
        windows=group.windows,
        owners=(replacement_process,),
    )

    result = AccountRuntime(1001, state).reconcile_windows(
        sess_ident="3",
        groups=(replacement,),
        snapshot=AtspiWindowSnapshot(),
        timestamp=1_790_845_600,
        elapsed=1,
    )

    assert [window.state.ident for window in result.windows] == [43]
    assert result.ended == (old_run,)
    assert len(result.started) == 1
    assert result.started[0].wnds == [43]
    assert result.started[0].duration == 0

@pytest.mark.parametrize("identity_changed", [False, True])
def test_recognized_run_survives_name_changes_but_not_application_identity_changes(
    runtime_payload: dict[str, Any], identity_changed: bool,
) -> None:
    state = decode_runtime_state(runtime_payload)
    previous = existing_group(runtime_payload)
    application = ApplicationIdentity(ident="desktop:org.example.Editor", name="Editor")
    state.prc_runs[0].application = application
    state.prc_runs[0].group_ident = f"{previous.process.pid}:{previous.process.started}:{application.ident}"
    state = decode_runtime_state(state.model_dump(mode="json"))
    old_run = state.prc_runs[0]
    replacement_application = ApplicationIdentity(
        ident="desktop:org.example.Other" if identity_changed else application.ident,
        name="Renamed application",
    )
    replacement = ProcessWindowGroup(
        process=previous.process.model_copy(update={"prc_name": "new-helper", "exe": "/new/helper"}),
        windows=previous.windows,
        owners=previous.owners,
        application=replacement_application,
    )
    runtime = AccountRuntime(1001, state)

    result = runtime.reconcile_windows(
        sess_ident="3", groups=(replacement,), snapshot=AtspiWindowSnapshot(),
        timestamp=1_790_845_600, elapsed=5,
    )

    assert result.windows[0].application == replacement_application
    assert old_run.duration == 3142

    if identity_changed:
        assert result.ended == (old_run,)
        assert len(result.started) == 1
        assert result.windows[0].state.ident == 43
        assert result.started[0].application == replacement_application
        records = runtime.create_process_records(ended=result.ended, min_duration=0, timestamp=1_790_845_600)
        started_record = next(record for record in records if record.finished is None)
        assert started_record.application == replacement_application
        assert (started_record.prc_name, started_record.exe) == ("new-helper", "/new/helper")

    else:
        assert result.started == ()
        assert result.ended == ()
        assert result.windows[0].state.ident == 42
        assert state.prc_runs == [old_run]
        assert old_run.application == application
        assert (old_run.prc_name, old_run.exe) == (previous.process.prc_name, previous.process.exe)

def test_other_session_windows_and_runs_are_preserved(
    runtime_payload: dict[str, Any],
) -> None:
    state = decode_runtime_state(runtime_payload)
    other_window = WindowState(
        ident=43,
        sess_ident="4",
        bus=":1.200",
        path="/org/a11y/atspi/accessible/1",
        pid=7000,
        prc_started=6_000_000,
    )
    other_run = ProcessRun(
        run_ident=uuid4(),
        group_ident=f"{other_window.pid}:{other_window.prc_started}",
        prc_name="editor",
        exe="/usr/bin/editor",
        started=1_790_845_000,
        duration=10,
        observed_at=1_790_845_010,
        segments=[(1_790_845_000, 1_790_845_010)],
        reported=False,
        wnds=[43],
    )
    state.wnd_seq = 43
    state.wnds.append(other_window)
    state.prc_runs.append(other_run)

    AccountRuntime(1001, state).reconcile_windows(
        sess_ident="3",
        groups=(),
        snapshot=AtspiWindowSnapshot(),
        timestamp=1_790_845_600,
        elapsed=5,
    )

    assert state.wnds == [other_window]
    assert state.prc_runs == [other_run]
    assert other_run.duration == 10

@pytest.mark.parametrize("already_reported", [False, True])
@pytest.mark.parametrize("source", [ObservationSource.ATSPI, ObservationSource.EWMH])
def test_windowless_game_improves_its_name_without_restarting_or_losing_the_update(
    runtime_payload: dict[str, Any], tmp_path: Path, already_reported: bool, source: ObservationSource,
) -> None:
    state = decode_runtime_state(runtime_payload)
    previous = existing_group(runtime_payload)
    state.prc_runs.clear()
    state.wnds.clear()
    fallback_name = "Steam game 440"
    application = ApplicationIdentity(ident="steam:game:440", name="Team Fortress 2")
    process_group = ProcessWindowGroup(
        process=previous.process, application=application.model_copy(update={"name": fallback_name}),
        fallback_name=fallback_name, windows=(), owners=(),
    )
    runtime = AccountRuntime(1001, state)
    timestamp = 1_790_845_600

    result = runtime.reconcile_windows("3", (process_group,), AtspiWindowSnapshot(), timestamp, 0)
    run = result.started[0]
    start = runtime.create_process_records(result.ended, 0 if already_reported else 5, timestamp)
    assert len(start) == int(already_reported)
    assert run.sess_ident == "3"
    assert state.wnds == []

    window = previous.windows[0].model_copy(update={"source": source, "title": application.name})
    window_group = ProcessWindowGroup(
        process=previous.process, application=application, fallback_name=fallback_name,
        windows=(window,), owners=(previous.process,),
    )
    observed = runtime.reconcile_windows("3", (window_group,), AtspiWindowSnapshot(windows=(window,)), timestamp + 5, 5)
    assert observed.started == observed.ended == ()
    assert state.prc_runs == [run]
    assert len(state.wnds) == 1

    with closing(ActivityStore.open(tmp_path)) as store:
        store.save(runtime.uid, state)
        restored = store.load_account(runtime.uid)

    assert restored is not None
    runtime = AccountRuntime(runtime.uid, restored)
    run = restored.prc_runs[0]
    changed = runtime.create_process_records((), 5, timestamp + 5)
    assert len(changed) == 1
    assert isinstance(changed[0], ApplicationSnapshot)
    assert changed[0].application == application
    assert changed[0].ident == run.run_ident
    assert changed[0].observed_at == timestamp + 5
    assert run.started == timestamp
    assert run.duration == 5
    assert not run.name_changed

    renamed_group = ProcessWindowGroup(
        process=previous.process, application=application.model_copy(update={"name": "Team Fortress 2 — score"}),
        fallback_name=fallback_name, windows=(window,), owners=(previous.process,),
    )
    runtime.reconcile_windows("3", (renamed_group,), AtspiWindowSnapshot(windows=(window,)), timestamp + 5, 0)
    assert runtime.create_process_records((), 5, timestamp + 5) == ()

    vanished = runtime.reconcile_windows("3", (process_group,), AtspiWindowSnapshot(), timestamp + 10, 5)
    assert vanished.started == vanished.ended == ()
    assert restored.prc_runs == [run]
    assert restored.wnds == []
    assert run.application == application
    assert runtime.create_process_records((), 5, timestamp + 10) == ()

    with closing(ActivityStore.open(tmp_path)) as store:
        store.save(runtime.uid, restored)
        restored = store.load_account(runtime.uid)

    assert restored is not None
    runtime = AccountRuntime(runtime.uid, restored)
    assert runtime.create_process_records((), 5, timestamp + 10) == ()

    ended = runtime.reconcile_windows("3", (), AtspiWindowSnapshot(), timestamp + 15, 5)
    records = runtime.create_process_records(ended.ended, 5, timestamp + 15)
    assert len(records) == 1
    assert records[0].finished == timestamp + 15
    assert records[0].segments == ((timestamp, timestamp + 15),)
    assert records[0].ident == changed[0].ident
    assert records[0].revision > changed[0].revision
    assert restored.prc_runs == []
    assert len({record.ident for record in (*start, *changed, *records)}) == 1
    assert records[0].observed_via == ObservationSource.PROCESS

def test_unavailable_source_preserves_its_previously_observed_windows(runtime_payload: dict[str, Any]) -> None:
    state = decode_runtime_state(runtime_payload)
    run = state.prc_runs[0]
    window = state.wnds[0]
    runtime = AccountRuntime(1001, state)

    snapshot = AtspiWindowSnapshot(unavailable_sources=(ObservationSource.ATSPI,))
    result = runtime.reconcile_windows("3", (), snapshot, 1_790_845_600, 5)

    assert result.ended == ()
    assert state.prc_runs == [run]
    assert state.wnds == [window]
    assert result.unavailable_wnds == (window.ident,)

@pytest.mark.parametrize(
    ("previous_source", "replacement_source"),
    [(ObservationSource.ATSPI, ObservationSource.EWMH), (ObservationSource.EWMH, ObservationSource.ATSPI)],
)
def test_replacement_window_source_does_not_preserve_a_duplicate_window(
    runtime_payload: dict[str, Any], previous_source: ObservationSource, replacement_source: ObservationSource,
) -> None:
    state = decode_runtime_state(runtime_payload)
    run = state.prc_runs[0]
    state.wnds[0].source = previous_source
    previous = existing_group(runtime_payload)
    window = previous.windows[0].model_copy(
        update={"bus": replacement_source.value, "path": "10", "source": replacement_source},
    )
    group = ProcessWindowGroup(process=previous.process, windows=(window,), owners=(previous.process,))
    snapshot = AtspiWindowSnapshot(windows=(window,), unavailable_sources=(previous_source,))

    result = AccountRuntime(1001, state).reconcile_windows("3", (group,), snapshot, 1_790_845_600, 5)

    assert result.started == result.ended == ()
    assert result.unavailable_wnds == ()
    assert state.prc_runs == [run]
    assert run.wnds == [43]
    assert len(state.wnds) == 1
    assert state.wnds[0].source == replacement_source

@pytest.mark.parametrize("ended", [False, True])
@pytest.mark.parametrize("duration", [4, 5])
def test_reporting_threshold_includes_the_first_second(
    runtime_payload: dict[str, Any], ended: bool, duration: int,
) -> None:
    state = decode_runtime_state(runtime_payload)
    state.prc_runs.clear()
    state.wnds.clear()
    group = existing_group(runtime_payload)
    runtime = AccountRuntime(1001, state)
    timestamp = 1_790_845_600
    initial = runtime.reconcile_windows("3", (group,), AtspiWindowSnapshot(), timestamp, 0)
    run = initial.started[0]
    assert runtime.create_process_records((), 5, timestamp) == ()

    result = runtime.reconcile_windows(
        "3", () if ended else (group,), AtspiWindowSnapshot(), timestamp + duration, duration,
    )
    records = runtime.create_process_records(result.ended, 5, timestamp + duration, actor=Actor.USER)

    if duration < 5:
        assert records == ()
        assert state.pending == []
        assert not run.reported
        return

    assert len(records) == 1
    record = records[0]
    assert isinstance(record, ApplicationSnapshot)
    assert record.ident == run.run_ident
    assert record.segments == ((timestamp, timestamp + duration),)
    assert record.started == timestamp
    assert record.actor == (Actor.USER if ended else None)
    assert record.finished == (timestamp + duration if ended else None)
    assert state.pending == ([record] if ended else [])

    if not ended:
        assert run.reported
        assert runtime.create_process_records((), 5, timestamp + duration) == ()

def test_reported_completed_run_emits_only_end(runtime_payload: dict[str, Any]) -> None:
    state = decode_runtime_state(runtime_payload)
    run = state.prc_runs.pop()
    records = AccountRuntime(1001, state).create_process_records(
        ended=(run,), min_duration=5, timestamp=1_790_845_600,
    )

    assert len(records) == 1
    record = records[0]
    assert isinstance(record, ApplicationSnapshot)
    assert record.ident == run.run_ident
    assert record.actor is Actor.UNKNOWN
    assert record.finished == 1_790_845_600
    assert state.pending == [record]
