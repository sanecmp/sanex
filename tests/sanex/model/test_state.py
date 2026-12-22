"""Tests for the public sanex runtime-state contract."""

from datetime import date
from functools import partial
from typing import Any

import pytest

from sanex.exceptions import RuntimeStateError
from sanex.model.state import decode_runtime_state
from tests.sanex.assertions import assert_invalid_model

assert_invalid = partial(assert_invalid_model, decode_runtime_state, RuntimeStateError)

def test_valid_state_is_typed_and_mutable(runtime_payload: dict[str, Any]) -> None:
    state = decode_runtime_state(runtime_payload)

    assert state.occurrences[0].date == date(2026, 10, 1)
    assert state.prc_runs[0].wnds == [42]
    assert state.prc_runs[0].group_ident == "6443:5753094"
    state.wnd_seq += 1
    assert state.wnd_seq == 43

def test_process_run_requires_group_identity(runtime_payload: dict[str, Any]) -> None:
    del runtime_payload["prc_runs"][0]["group_ident"]

    assert_invalid(runtime_payload, "Field required", "$.prc_runs[0].group_ident")

@pytest.mark.parametrize(
    ("group_ident", "message"),
    [
        (None, "Input should be a valid string"),
        ("", "String should have at least 1 character"),
    ],
)
def test_process_group_identity_must_be_nonempty(
    runtime_payload: dict[str, Any],
    group_ident: object,
    message: str,
) -> None:
    runtime_payload["prc_runs"][0]["group_ident"] = group_ident

    assert_invalid(runtime_payload, message, "$.prc_runs[0].group_ident")

@pytest.mark.parametrize(
    ("reported", "run_ident"),
    [
        (False, 121),
        (True, None),
    ],
)
def test_process_reporting_requires_a_stable_identity(
    runtime_payload: dict[str, Any],
    reported: bool,
    run_ident: int | None,
) -> None:
    run = runtime_payload["prc_runs"][0]
    run["reported"] = reported
    run["run_ident"] = run_ident

    assert_invalid(
        runtime_payload,
        "UUID",
        "$.prc_runs[0].run_ident",
    )

def test_current_windows_require_an_active_application(runtime_payload: dict[str, Any]) -> None:
    runtime_payload["occurrences"][0]["apps"][0]["active"] = False

    assert_invalid(
        runtime_payload,
        "inactive application cannot have active windows",
        "$.occurrences[0].apps[0]",
    )

@pytest.mark.parametrize("reported", [False, True])
def test_pending_name_update_requires_a_reported_application(runtime_payload: dict[str, Any], reported: bool) -> None:
    run = runtime_payload["prc_runs"][0]
    run.update(reported=reported, name_changed=True)

    if not reported:
        run["application"] = {"ident": "steam:game:440", "name": "Team Fortress 2"}

    assert_invalid(runtime_payload, "pending application update requires a reported application", "$.prc_runs[0]")

@pytest.mark.parametrize(
    ("field", "value", "message", "path"),
    [
        ("wnd_seq", 41, "wnd_seq is lower than an active window ident", "$"),
        ("break_till", -1, "Input should be greater than or equal to 0", "$.break_till"),
        ("unexpected", True, "Extra inputs are not permitted", "$.unexpected"),
    ],
)
def test_root_contract_rejects_invalid_values(
    runtime_payload: dict[str, Any],
    field: str,
    value: object,
    message: str,
    path: str,
) -> None:
    runtime_payload[field] = value

    assert_invalid(runtime_payload, message, path)

def test_run_identifiers_are_unique_across_snapshot_types(
    runtime_payload: dict[str, Any],
) -> None:
    ident = runtime_payload["sess_runs"][0]["run_ident"]
    runtime_payload["prc_runs"][0]["run_ident"] = ident

    assert_invalid(runtime_payload, f"duplicate run ident UUID('{ident}')", "$")

def test_range_occurrences_are_unique(runtime_payload: dict[str, Any]) -> None:
    runtime_payload["occurrences"].append(runtime_payload["occurrences"][0].copy())

    assert_invalid(
        runtime_payload,
        "duplicate range occurrence (501, datetime.date(2026, 10, 1))",
        "$",
    )

def test_session_run_break_snapshot_requires_termination(
    runtime_payload: dict[str, Any],
) -> None:
    runtime_payload["sess_runs"][0]["break_duration"] = 120

    assert_invalid(
        runtime_payload,
        "break_duration must be zero without terminate_requested",
        "$.sess_runs[0]",
    )

@pytest.mark.parametrize("collection", ["sess_runs", "prc_runs"])
def test_known_run_segments_must_cover_its_recorded_duration(
    runtime_payload: dict[str, Any], collection: str,
) -> None:
    run = runtime_payload[collection][0]
    run["segments"] = [[run["started"], run["started"] + run["duration"] - 1]]

    assert_invalid(runtime_payload, "segment durations must sum to duration", f"$.{collection}[0]")

@pytest.mark.parametrize("collection", ["sess_runs", "prc_runs"])
def test_invalid_revision_or_empty_segment(runtime_payload: dict[str, Any], collection: str) -> None:
    run = runtime_payload[collection][0]
    run["revision"] = 0
    assert_invalid(runtime_payload, "Input should be greater than 0", f"$.{collection}[0].revision")
    run["revision"] = 1
    run["segments"] = [[1, 1]]
    assert_invalid(runtime_payload, "segments must have positive duration", f"$.{collection}[0]")

def test_active_session_requires_current_boot_ident(runtime_payload: dict[str, Any]) -> None:
    runtime_payload["occurrences"][0]["sessions"][0]["ident"] = None

    assert_invalid(runtime_payload, "active session usage requires a session ident", "$.occurrences[0]")
