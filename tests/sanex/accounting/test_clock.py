"""Tests for monotonic active-time accounting."""

from dataclasses import dataclass
from typing import Any

import pytest

from sanex.accounting.app import AppQuota
from sanex.accounting.clock import AccountingStep, ActiveTimeClock
from sanex.exceptions import AccountingError
from tests.sanex.accounting.factories import configured_limit, runtime_occurrence

_SECOND = 1_000_000_000
_START = 1_790_000_000

@dataclass
class ClockSource:
    elapsed: int = 0
    suspended: int = 0
    correction: int = 0

    def build_clock(self) -> ActiveTimeClock:
        return ActiveTimeClock(
            now=lambda: self.elapsed,
            wall=lambda: _START * _SECOND + self.elapsed + self.suspended + self.correction,
            boottime=lambda: self.elapsed + self.suspended,
        )

@pytest.mark.parametrize("phase", [0, 400_000_000, 999_999_999])
def test_fractional_walks_have_contiguous_boundaries(phase: int) -> None:
    source = ClockSource(correction=phase)
    clock = source.build_clock()
    boundary = _START

    for _idx in range(38_140):
        source.elapsed += 1_050_000_000
        step = clock.sample()

        assert step.started == boundary
        assert not step.interrupted
        boundary = step.ended

    assert boundary == _START + 40_047

def test_sleep_time_is_excluded_without_losing_active_remainder() -> None:
    source = ClockSource()
    clock = source.build_clock()
    source.elapsed = 2_250_000_000

    assert clock.set_sleeping(sleeping=True) == AccountingStep(_START + 2, _START, _START + 2, True)
    assert clock.sleeping
    source.suspended = 100 * _SECOND
    assert clock.sample().elapsed == 0
    assert clock.set_sleeping(sleeping=False).elapsed == 0
    assert not clock.sleeping

    source.elapsed = 3 * _SECOND
    assert clock.sample() == AccountingStep(_START + 103, _START + 102, _START + 103)

def test_sleep_does_not_consume_windowless_time_or_another_launch(
    config_payload: dict[str, Any], runtime_payload: dict[str, Any],
) -> None:
    source = ClockSource()
    clock = source.build_clock()
    occurrence = runtime_occurrence(runtime_payload)
    occurrence.apps.clear()
    quota = AppQuota(occurrence, configured_limit(config_payload, max_time=5, max_launches=1))
    quota.reconcile((), process_active=True)

    source.elapsed = 2 * _SECOND
    quota.spend(clock.set_sleeping(sleeping=True).elapsed)
    source.suspended = 600 * _SECOND
    quota.spend(clock.set_sleeping(sleeping=False).elapsed)
    resumed = quota.reconcile((), process_active=True)
    assert resumed.allowed
    assert resumed.usage is not None
    assert resumed.usage.spent == 2
    assert resumed.usage.launches == 1

    source.elapsed += 3 * _SECOND
    assert quota.spend(clock.sample().elapsed).exhausted
    assert resumed.usage.spent == 5

@pytest.mark.parametrize("shift", [3_600, -3_600, 86_400])
def test_calendar_jump_counts_elapsed_once_and_reanchors_the_next_step(shift: int) -> None:
    source = ClockSource()
    clock = source.build_clock()
    source.elapsed = 2 * _SECOND
    source.correction = shift * _SECOND

    jump = clock.sample()
    source.elapsed += _SECOND
    resumed = clock.sample()

    assert jump == AccountingStep(_START + shift + 2, _START, _START + 2, True)
    assert resumed == AccountingStep(_START + shift + 3, jump.timestamp, jump.timestamp + 1)

def test_missed_sleep_starts_new_observation_without_filling_the_gap() -> None:
    source = ClockSource()
    clock = source.build_clock()
    source.elapsed = 3 * _SECOND
    source.suspended = 600 * _SECOND

    jump = clock.sample()
    source.elapsed += _SECOND
    resumed = clock.sample()

    assert jump == AccountingStep(_START + 603, _START + 603, _START + 603, True)
    assert resumed.elapsed == 1
    assert resumed.started == jump.timestamp

def test_delayed_clock_read_does_not_invent_a_discontinuity() -> None:
    readings = iter((0, 0, _SECOND, _SECOND + 100_000_000))
    wall = iter((_START * _SECOND, (_START + 1) * _SECOND))
    boot = iter((0, _SECOND + 100_000_000))
    clock = ActiveTimeClock(now=readings.__next__, wall=wall.__next__, boottime=boot.__next__)

    assert clock.sample() == AccountingStep(_START + 1, _START, _START + 1)

def test_invalid_monotonic_clock_is_rejected() -> None:
    readings = iter((10, 10, 9, 9))
    clock = ActiveTimeClock(now=readings.__next__)

    with pytest.raises(AccountingError, match="moved backwards"):
        clock.sample()

@pytest.mark.parametrize("timestamp", [-1, True, 1.5])
def test_invalid_captured_timestamp_is_rejected(timestamp: object) -> None:

    with pytest.raises(AccountingError, match="calendar timestamp is invalid"):
        AccountingStep(timestamp, 0, 0)
