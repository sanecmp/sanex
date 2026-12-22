"""Tests for range-occurrence runtime-state access."""

from datetime import date, timedelta
from typing import Any

from sanelib.protocol import decode_config

from sanex.accounting.runtime import AccountRuntime
from sanex.accounting.schedule import ActiveRange
from sanex.model.state import decode_runtime_state


def active_range(config_payload: dict[str, Any], occurrence_date: date) -> ActiveRange:
    """Build a selected range from the shared configuration fixture."""
    config = decode_config(config_payload)
    limits = config.get_schedule(config.accounts[0])
    assert limits is not None
    return ActiveRange(
        occurrence_date=occurrence_date,
        interval=limits.intervals[0],
    )

def test_finds_existing_occurrence_without_mutating_state(
    config_payload: dict[str, Any],
    runtime_payload: dict[str, Any],
) -> None:
    state = decode_runtime_state(runtime_payload)
    selected = active_range(config_payload, date(2026, 10, 1))
    existing = state.occurrences[0]

    runtime = AccountRuntime(1001, state)

    assert runtime.find_occurrence(501, date(2026, 10, 1)) is existing
    assert runtime.ensure_occurrence(selected) is existing
    assert state.occurrences == [existing]

def test_creates_each_occurrence_once(
    config_payload: dict[str, Any],
    runtime_payload: dict[str, Any],
) -> None:
    state = decode_runtime_state(runtime_payload)
    selected = active_range(config_payload, date(2026, 10, 2))

    runtime = AccountRuntime(1001, state)

    created = runtime.ensure_occurrence(selected)

    assert created.range_ident == 501
    assert created.date == date(2026, 10, 2)
    assert created.sessions == []
    assert created.apps == []
    assert runtime.ensure_occurrence(selected) is created
    assert len(state.occurrences) == 2

def test_retains_recent_usage_across_calendar_jumps_but_bounds_inactive_history(
    config_payload: dict[str, Any],
    runtime_payload: dict[str, Any],
) -> None:
    state = decode_runtime_state(runtime_payload)
    completed = state.occurrences[0]
    active = completed.model_copy(deep=True)
    active.range_ident = 502
    active.sessions.clear()
    active.apps[0].active_wnds.clear()
    completed.sessions[0].active = False
    completed.apps[0].deactivate()
    state.occurrences.append(active)
    runtime = AccountRuntime(1001, state)
    runtime.ensure_occurrence(active_range(config_payload, completed.date + timedelta(days=7)))
    restored = runtime.ensure_occurrence(active_range(config_payload, completed.date))

    assert restored is completed
    assert restored.sessions[0].spent == 812
    assert restored.apps[0].spent == 918

    for offset in range(1, 21):
        runtime.ensure_occurrence(active_range(config_payload, completed.date + timedelta(days=offset)))

    assert completed not in state.occurrences
    assert active in state.occurrences
    assert len(state.occurrences) == 15
