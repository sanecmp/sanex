"""Tests for graphical login-session reconciliation and records."""

from contextlib import closing
from pathlib import Path
from typing import Any

import pytest
from sanelib.protocol import Actor, SessionSnapshot

from sanex.accounting.runtime import AccountRuntime
from sanex.model.session import LoginSession, SessionState, SessionType
from sanex.model.state import decode_runtime_state
from sanex.storage.activity import ActivityStore


def observed_session(runtime_payload: dict[str, Any], ident: str = "3") -> LoginSession:
    """Build a graphical session aligned with the runtime fixture."""
    started = runtime_payload["sess_runs"][0]["started"]
    return LoginSession(
        ident=ident,
        uid=1001,
        login="child",
        path=f"/org/freedesktop/login1/session/_{ident}",
        started=started,
        type=SessionType.WAYLAND,
        state=SessionState.ACTIVE,
        active=True,
        idle=False,
        locked=False,
    )

def test_existing_run_accumulates_without_duplicate_record(
    runtime_payload: dict[str, Any],
) -> None:
    state = decode_runtime_state(runtime_payload)
    run = state.sess_runs[0]

    result = AccountRuntime(1001, state).reconcile_sessions(
        sessions=(observed_session(runtime_payload),),
        timestamp=1_790_845_600,
        elapsed=5,
    )

    assert result.started == ()
    assert result.ended == ()
    assert result.records == ()
    assert run.duration == 3022
    assert state.sess_runs == [run]

@pytest.mark.parametrize("existing", [False, True])
def test_new_session_preserves_first_observation_and_login_time(
    runtime_payload: dict[str, Any],
    existing: bool,
) -> None:
    state = decode_runtime_state(runtime_payload)
    state.sess_runs = []
    session = observed_session(runtime_payload, ident="4")

    result = AccountRuntime(1001, state).reconcile_sessions(
        sessions=(session,),
        timestamp=1_790_845_600,
        elapsed=5,
        existing=existing,
    )

    assert len(result.started) == 1
    assert result.ended == ()
    assert len(result.records) == 1
    record = result.records[0]
    assert isinstance(record, SessionSnapshot)
    assert record.ident == result.started[0].run_ident
    assert record.sess_ident == "4"
    assert record.started == session.started
    assert record.observed_at == 1_790_845_600
    assert record.segments == ()
    assert record.finished is None
    assert state.pending == []

def test_missing_session_emits_end_after_final_interval(
    runtime_payload: dict[str, Any],
) -> None:
    state = decode_runtime_state(runtime_payload)
    run = state.sess_runs[0]

    result = AccountRuntime(1001, state).reconcile_sessions(
        sessions=(),
        timestamp=1_790_845_600,
        elapsed=5,
    )

    assert result.started == ()
    assert result.ended == (run,)
    assert len(result.records) == 1
    record = result.records[0]
    assert isinstance(record, SessionSnapshot)
    assert record.finished == 1_790_845_600
    assert record.ident == run.run_ident
    assert sum(end - start for start, end in record.segments) == 3022
    assert state.pending == [record]
    assert record.actor is Actor.UNKNOWN
    assert state.sess_runs == []

def test_enforced_end_finishes_usage_and_starts_break(
    runtime_payload: dict[str, Any],
) -> None:
    state = decode_runtime_state(runtime_payload)
    usage = state.occurrences[0].sessions[0]
    usage.terminate_requested = 1_790_845_500

    result = AccountRuntime(1001, state).reconcile_sessions(
        sessions=(),
        timestamp=1_790_845_600,
        elapsed=1,
    )

    record = result.records[0]
    assert isinstance(record, SessionSnapshot)
    assert record.actor is Actor.SANEX
    assert not usage.active
    assert state.break_till == 1_790_852_800

def test_session_segments_exclude_time_before_discovery_sleep_and_service_restart(
    runtime_payload: dict[str, Any], tmp_path: Path,
) -> None:
    state = decode_runtime_state(runtime_payload)
    state.sess_runs = []
    runtime = AccountRuntime(1001, state)
    session = observed_session(runtime_payload)
    timestamp = session.started + 86_400

    started = runtime.reconcile_sessions((session,), timestamp, 0, existing=True)
    runtime.reconcile_sessions((session,), timestamp + 5, 5)
    runtime.reconcile_sessions((session,), timestamp + 10, 5)
    runtime.reconcile_sessions((session,), timestamp + 3_610, 0)
    runtime.reconcile_sessions((session,), timestamp + 3_615, 5)

    with closing(ActivityStore.open(tmp_path)) as store:
        store.save(runtime.uid, state)
        restored = store.load_account(runtime.uid)

    assert restored is not None
    runtime = AccountRuntime(runtime.uid, restored)
    runtime.reconcile_sessions((session,), timestamp + 7_215, 0, existing=True)
    ended = runtime.reconcile_sessions((), timestamp + 7_220, 5)

    record = ended.records[0]
    assert started.records[0].started == session.started
    assert record.ident == started.records[0].ident
    assert record.segments == (
        (timestamp, timestamp + 10),
        (timestamp + 3_610, timestamp + 3_615),
        (timestamp + 7_215, timestamp + 7_220),
    )
    assert sum(end - start for start, end in record.segments) == 20

def test_session_without_observations_has_zero_usage(runtime_payload: dict[str, Any]) -> None:
    state = decode_runtime_state(runtime_payload)
    state.sess_runs = []
    runtime = AccountRuntime(1001, state)
    runtime.reconcile_sessions((observed_session(runtime_payload),), 1_790_845_600, 0)
    ended = runtime.reconcile_sessions((), 1_790_845_600, 0)

    assert ended.records[0].segments == ()
