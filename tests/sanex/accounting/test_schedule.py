"""Tests for local configured-range selection."""

from datetime import date, datetime
from typing import Any
from zoneinfo import ZoneInfo

import pytest
from sanelib.protocol import Schedule, decode_config

from sanex.accounting.schedule import ScheduleResolver
from sanex.exceptions import AccountingError

ZONE = ZoneInfo("Asia/Novosibirsk")

def unix_timestamp(year: int, month: int, day: int, hour: int, minute: int, second: int = 0) -> int:
    """Build a Unix timestamp from one local fixture moment."""
    return int(datetime(year, month, day, hour, minute, second, tzinfo=ZONE).timestamp())

def configured_schedule(config_payload: dict[str, Any]) -> tuple[ScheduleResolver, Schedule]:
    """Return the resolver and limits from the shared configuration fixture."""
    config = decode_config(config_payload)
    limits = config.get_schedule(config.accounts[0])
    assert limits is not None
    return ScheduleResolver.for_config(config), limits

def test_selects_range_and_rule_in_configured_timezone(config_payload: dict[str, Any]) -> None:
    resolver, limits = configured_schedule(config_payload)

    selected = resolver.resolve(limits, unix_timestamp(2026, 10, 2, 22, 0))

    assert selected is not None
    assert selected.occurrence_date == date(2026, 10, 2)
    assert selected.interval.ident == 501

@pytest.mark.parametrize(
    "timestamp",
    [
        unix_timestamp(2026, 10, 2, 21, 59, 59),
        unix_timestamp(2026, 10, 3, 0, 0),
    ],
)
def test_range_boundaries_are_half_open(
    config_payload: dict[str, Any],
    timestamp: int,
) -> None:
    resolver, limits = configured_schedule(config_payload)

    assert resolver.resolve(limits, timestamp) is None

def test_range_is_not_selected_on_another_weekday(config_payload: dict[str, Any]) -> None:
    config_payload["schedules"][0]["intervals"][0]["weekdays"] = [5]
    resolver, limits = configured_schedule(config_payload)

    assert resolver.resolve(limits, unix_timestamp(2026, 10, 2, 23, 0)) is None

def test_invalid_timestamp_is_rejected(config_payload: dict[str, Any]) -> None:
    resolver, limits = configured_schedule(config_payload)

    with pytest.raises(AccountingError, match="range timestamp is invalid"):
        resolver.resolve(limits, -1)

@pytest.mark.parametrize(
    ("month", "day", "expected"),
    [
        pytest.param(3, 29, [(501, 5), (502, 5)], id="skipped-hour"),
        pytest.param(10, 25, [(501, 905), (502, 900), (501, 900), (502, 905)], id="repeated-hour"),
    ],
)
def test_split_elapsed_follows_clock_changes_and_skips_schedule_gaps(
    config_payload: dict[str, Any], month: int, day: int, expected: list[tuple[int, int]],
) -> None:
    config_payload["timezone"] = "Europe/Berlin"
    ranges = config_payload["schedules"][0]["intervals"]
    ranges[0].update(weekdays=[6], since=90, till=135)
    ranges.append(dict(ranges[0], ident=502, since=165, till=200))
    resolver, limits = configured_schedule(config_payload)
    started = int(datetime(2026, month, day, 1, 59, 55, tzinfo=resolver.timezone).timestamp())
    ended = int(datetime(2026, month, day, 3, 0, 5, tzinfo=resolver.timezone).timestamp())

    parts = resolver.split_elapsed(limits, started, ended)

    assert [(span.selected.interval.ident, span.seconds) for span in parts] == expected

def test_split_elapsed_rejects_reversed_but_accepts_empty_step(config_payload: dict[str, Any]) -> None:
    resolver, limits = configured_schedule(config_payload)
    started = unix_timestamp(2026, 10, 2, 22, 0)

    assert list(resolver.split_elapsed(limits, started, started)) == []

    with pytest.raises(AccountingError, match="accounting end precedes start"):
        list(resolver.split_elapsed(limits, started, started - 1))
