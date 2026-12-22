"""Tests for per-occurrence application quota accounting."""

from typing import Any

import pytest

from sanex.accounting.app import AppQuota
from tests.sanex.accounting.factories import configured_limit, runtime_occurrence


def test_changing_windows_preserves_the_active_launch(
    config_payload: dict[str, Any],
    runtime_payload: dict[str, Any],
) -> None:
    occurrence = runtime_occurrence(runtime_payload)
    rule = configured_limit(config_payload)

    quota = AppQuota(occurrence, rule)
    first = quota.reconcile((42, 43))
    changed_title = quota.reconcile((43,))
    returned_title = quota.reconcile((42, 43))

    assert first.allowed
    assert first.usage is not None
    assert first.usage.active
    assert changed_title.usage is first.usage
    assert returned_title.usage is first.usage
    assert first.usage.active_wnds == [42, 43]
    assert first.usage.launches == 2

def test_launch_over_the_limit_blocks_every_matching_window(
    config_payload: dict[str, Any],
    runtime_payload: dict[str, Any],
) -> None:
    occurrence = runtime_occurrence(runtime_payload)
    rule = configured_limit(config_payload, max_launches=1)

    result = AppQuota(occurrence, rule).reconcile((42, 43))

    assert result.exhausted
    assert result.launch_blocked == (42, 43)
    assert result.time_blocked == ()
    assert result.blocked_wnds == (42, 43)

def test_time_limit_blocks_every_currently_matching_window(
    config_payload: dict[str, Any],
    runtime_payload: dict[str, Any],
) -> None:
    occurrence = runtime_occurrence(runtime_payload)
    rule = configured_limit(config_payload, max_time=918)

    result = AppQuota(occurrence, rule).reconcile((42, 43))

    assert result.time_blocked == (42, 43)
    assert result.blocked_wnds == (42, 43)

def test_multiple_windows_spend_time_only_once(
    config_payload: dict[str, Any],
    runtime_payload: dict[str, Any],
) -> None:
    occurrence = runtime_occurrence(runtime_payload)
    rule = configured_limit(config_payload)
    quota = AppQuota(occurrence, rule)
    usage = quota.reconcile((42, 43)).usage
    assert usage is not None

    result = quota.spend(10)

    assert usage.spent == 928
    assert result.allowed

def test_only_a_complete_exit_releases_the_active_launch(
    config_payload: dict[str, Any], runtime_payload: dict[str, Any],
) -> None:
    occurrence = runtime_occurrence(runtime_payload)
    occurrence.apps.clear()
    quota = AppQuota(occurrence, configured_limit(config_payload, max_launches=1, max_time=None))

    assert quota.reconcile((41, 42), process_active=True).allowed
    quota.spend(10)
    assert quota.reconcile((), process_active=True).allowed
    quota.spend(20)
    assert quota.reconcile((43,)).allowed
    usage, = occurrence.apps
    assert usage.launches == 1
    assert usage.spent == 30

    quota.reconcile(())
    quota.spend(90)
    assert not usage.active
    assert usage.spent == 30

    restarted = quota.reconcile((44, 45))
    assert usage.launches == 2
    assert restarted.launch_blocked == (44, 45)

@pytest.mark.parametrize(
    ("launches", "seconds"),
    [pytest.param(0, None, id="no-launches"), pytest.param(None, 0, id="no-time")],
)
def test_zero_limit_applies_before_a_window_appears_and_does_not_stop_accounting(
    config_payload: dict[str, Any], runtime_payload: dict[str, Any], launches: int | None, seconds: int | None,
) -> None:
    occurrence = runtime_occurrence(runtime_payload)
    occurrence.apps.clear()
    rule = configured_limit(config_payload, max_launches=launches, max_time=seconds)
    quota = AppQuota(occurrence, rule)

    background = quota.reconcile((), process_active=True)
    assert background.exhausted
    assert not background.allowed
    assert background.blocked_wnds == ()

    quota.spend(15)
    visible = quota.reconcile((41, 42))
    assert visible.blocked_wnds == (41, 42)
    assert visible.usage is not None
    assert visible.usage.launches == 1
    assert visible.usage.spent == 15
