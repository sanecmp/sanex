"""Tests for application-rule matching."""

from typing import Any

import pytest
from sanelib.protocol import MatchType

from sanex.accounting.app import AppRuleMatcher
from tests.sanex.accounting.factories import configured_detection


def test_application_id_is_an_exact_condition_combined_with_raw_conditions(config_payload: dict[str, Any]) -> None:
    matcher = AppRuleMatcher(configured_detection(config_payload, app_id="steam:client"))

    assert matcher.matches("yandex_browser", "/opt/yandex/browser/yandex_browser", "", "steam:client")
    assert not matcher.matches("yandex_browser", "/opt/yandex/browser/yandex_browser", "", "steam:game:123")
    assert not matcher.matches("yandex_browser", "/opt/yandex/browser/yandex_browser", "")
    assert not matcher.matches("other", "/opt/yandex/browser/yandex_browser", "", "steam:client")

def test_filled_conditions_are_combined_with_and(config_payload: dict[str, Any]) -> None:
    matcher = AppRuleMatcher(configured_detection(config_payload))

    assert matcher.matches(
        "yandex_browser",
        "/opt/yandex/browser/yandex_browser",
        "Any title",
    )
    assert not matcher.matches(
        "other",
        "/opt/yandex/browser/yandex_browser",
        "Any title",
    )
    assert not matcher.matches(
        "yandex_browser",
        "/usr/bin/other",
        "Any title",
    )

@pytest.mark.parametrize(
    ("match_type", "condition", "title", "expected"),
    [
        (MatchType.EXACT, "School portal", "School portal", True),
        (MatchType.EXACT, "School portal", "School portal — homework", False),
        (MatchType.CONTAINS, "School portal", "School portal — homework", True),
        (MatchType.CONTAINS, "school portal", "School portal — homework", False),
        (MatchType.REGEX, r"^Lesson \d+$", "Lesson 42", True),
        (MatchType.REGEX, r"^Lesson \d+$", "Current Lesson 42", False),
        pytest.param(MatchType.REGEX, "^$", "", True, id="empty-title"),
        pytest.param(MatchType.REGEX, "^$", None, False, id="unknown-title"),
    ],
)
def test_supported_match_types_are_case_sensitive(
    config_payload: dict[str, Any],
    match_type: MatchType,
    condition: str,
    title: str | None,
    expected: bool,
) -> None:
    rule = configured_detection(
        config_payload,
        prc_name=None,
        prc_name_match=None,
        exe=None,
        exe_match=None,
        wnd_title=condition,
        wnd_title_match=match_type,
    )

    assert AppRuleMatcher(rule).matches("process", "/usr/bin/process", title) is expected

def test_slow_regex_is_disabled_after_first_timeout(
    config_payload: dict[str, Any],
    caplog: pytest.LogCaptureFixture,
) -> None:
    rule = configured_detection(
        config_payload,
        prc_name=None,
        prc_name_match=None,
        exe=None,
        exe_match=None,
        wnd_title=r"(a+)+$",
        wnd_title_match=MatchType.REGEX,
    )
    matcher = AppRuleMatcher(rule)
    title = f"{"a" * 1_000}!"

    assert not matcher.matches("process", "/usr/bin/process", title)
    assert not matcher.matches("process", "/usr/bin/process", title)
    assert caplog.messages == [
        "Application condition wnd_title timed out and was disabled",
    ]
