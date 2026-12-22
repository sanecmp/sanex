"""Tests for user-visible session status calculation."""

from datetime import datetime
from typing import Any
from zoneinfo import ZoneInfo

import pytest
from sanelib.protocol import decode_config

from sanex.accounting.runtime import AccountRuntime
from sanex.accounting.schedule import ScheduleResolver
from sanex.indicator.status import IndicatorStatusBuilder
from sanex.model.indicator import IndicatorStatus
from sanex.model.state import decode_runtime_state

ACTIVE_TIMESTAMP = 1_790_956_800

def build_status(
    config_payload: dict[str, Any],
    runtime_payload: dict[str, Any],
    timestamp: int = ACTIVE_TIMESTAMP,
) -> IndicatorStatus:
    """Build status from aligned configuration and runtime fixtures."""
    runtime_payload["occurrences"][0]["date"] = "2026-10-02"
    config = decode_config(config_payload)
    state = decode_runtime_state(runtime_payload)
    builder = IndicatorStatusBuilder(
        AccountRuntime(1001, state),
        ScheduleResolver.for_config(config),
    )
    return builder.build(config.accounts[0], "3", timestamp)

def test_uses_nearest_session_or_schedule_limit(
    config_payload: dict[str, Any],
    runtime_payload: dict[str, Any],
) -> None:
    status = build_status(config_payload, runtime_payload)

    assert status.limited
    assert status.remaining == 3600
    assert status.break_duration == 7200

def test_uses_remaining_session_quota_when_it_is_nearer(
    config_payload: dict[str, Any],
    runtime_payload: dict[str, Any],
) -> None:
    config_payload["schedules"][0]["intervals"][0]["max_duration"] = 900
    status = build_status(config_payload, runtime_payload)

    assert status.remaining == 88

@pytest.mark.parametrize(
    ("max_sessions", "max_duration", "break_till"),
    [(0, None, None), (None, 59, None), (None, None, ACTIVE_TIMESTAMP + 1)],
)
def test_denied_session_has_no_remaining_time(
    config_payload: dict[str, Any], runtime_payload: dict[str, Any],
    max_sessions: int | None, max_duration: int | None, break_till: int | None,
) -> None:
    config_payload["schedules"][0]["intervals"][0].update(max_sessions=max_sessions, max_duration=max_duration)
    runtime_payload["break_till"] = break_till

    assert build_status(config_payload, runtime_payload).remaining == 0
    runtime_payload["occurrences"][0]["sessions"] = []
    assert build_status(config_payload, runtime_payload).remaining == 0

def test_disabled_account_is_unlimited(
    config_payload: dict[str, Any],
    runtime_payload: dict[str, Any],
) -> None:
    config_payload.update(accounts=[{"uid": 1001, "mode": "observe"}], schedules=[], applications=[])
    status = build_status(config_payload, runtime_payload)

    assert not status.limited
    assert status.remaining is None
    assert status.break_duration == 0

def test_unlimited_interval_only_uses_schedule_boundary(
    config_payload: dict[str, Any],
    runtime_payload: dict[str, Any],
) -> None:
    config_payload["schedules"][0]["intervals"][0].update(max_duration=None, max_sessions=None, break_duration=0)
    status = build_status(config_payload, runtime_payload)

    assert status.remaining == 3600
    assert status.break_duration == 0

# Naive wall-clock times are localized with replace(tzinfo=...) in the test body.
@pytest.mark.parametrize(
    ("local", "since", "till", "expected"),
    [
        pytest.param(datetime(2026, 10, 25, 2, 10, fold=1), 120, 150, 1200, id="second-occurrence"),  # noqa: DTZ001
        pytest.param(datetime(2026, 10, 25, 2, 45), 120, 180, 4500, id="repeat-inside-interval"),  # noqa: DTZ001
        pytest.param(datetime(2026, 10, 25, 2, 45), 150, 180, 900, id="repeat-before-interval"),  # noqa: DTZ001
        pytest.param(datetime(2026, 3, 29, 1, 55), 60, 150, 300, id="skip-interval-end"),  # noqa: DTZ001
        pytest.param(datetime(2026, 3, 29, 1, 55), 60, 210, 2100, id="skip-inside-interval"),  # noqa: DTZ001
    ],
)
def test_remaining_follows_clock_changes(
    config_payload: dict[str, Any],
    runtime_payload: dict[str, Any],
    local: datetime,
    since: int,
    till: int,
    expected: int,
) -> None:
    config_payload["timezone"] = "Europe/Berlin"
    config_payload["schedules"][0]["intervals"][0].update(weekdays=[6], since=since, till=till, max_duration=None)
    timestamp = int(local.replace(tzinfo=ZoneInfo(config_payload["timezone"])).timestamp())

    status = build_status(config_payload, runtime_payload, timestamp)

    assert status.remaining == expected

def test_outside_schedule_has_no_remaining_time_or_break(
    config_payload: dict[str, Any],
    runtime_payload: dict[str, Any],
) -> None:
    status = build_status(config_payload, runtime_payload, ACTIVE_TIMESTAMP + 3600)

    assert status.remaining == 0
    assert status.break_duration == 0
