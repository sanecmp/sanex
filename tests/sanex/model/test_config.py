"""Tests for the public sanex configuration contract."""

import json
from typing import Any

import pytest
from pydantic import ValidationError
from sanelib.protocol import MatchType

from sanex.exceptions import ConfigError
from sanex.model.config import parse_config
from tests.sanex.assertions import assert_invalid_model


def assert_invalid(value: object, message: str, path: str) -> None:
    """Validate fixture data through the production JSON parser."""
    assert_invalid_model(parse_config, ConfigError, json.dumps(value), message, path)

def test_valid_configuration_is_typed_and_frozen(config_payload: dict[str, Any]) -> None:
    config = parse_config(json.dumps(config_payload).encode())

    assert isinstance(config.accounts, tuple)
    limits = config.get_schedule(config.accounts[0])
    assert limits is not None
    assert config.applications[0].detections[0].prc_name_match is MatchType.EXACT

    with pytest.raises(ValidationError, match="Instance is frozen"):
        config.ident = 1

@pytest.mark.parametrize(
    ("field", "value", "message", "path"),
    [
        ("walk_interval", True, "Input should be a valid integer", "$.walk_interval"),
        ("timezone", "Not/A_Timezone", "unknown IANA timezone", "$.timezone"),
        ("discovery_interval", 301, "discovery_interval must not exceed sync_interval", "$"),
        ("walk_interval", 6, "walk_interval must not exceed save_interval", "$"),
    ],
)
def test_root_contract_rejects_invalid_values(
    config_payload: dict[str, Any],
    field: str,
    value: object,
    message: str,
    path: str,
) -> None:
    config_payload[field] = value
    assert_invalid(config_payload, message, path)

def test_unknown_and_missing_keys_are_rejected(config_payload: dict[str, Any]) -> None:
    config_payload["unexpected"] = True
    assert_invalid(config_payload, "Extra inputs are not permitted", "$.unexpected")

    config_payload.pop("unexpected")
    config_payload.pop("accounts")
    assert_invalid(config_payload, "Field required", "$.accounts")

def test_restricted_account_requires_assigned_schedule(config_payload: dict[str, Any]) -> None:
    config_payload["accounts"][0]["schedule"] = None
    assert_invalid(config_payload, "a schedule is required", "$.accounts[0]")

    config_payload["accounts"][0]["schedule"] = 999
    assert_invalid(config_payload, "references unknown Schedule 999", "$")

def test_schedule_overlap_has_the_schedule_path(config_payload: dict[str, Any]) -> None:
    intervals = config_payload["schedules"][0]["intervals"]
    intervals.append(dict(intervals[0], ident=502, since=1380))
    assert_invalid(config_payload, "Interval 502 overlaps Interval 501", "$.schedules[0]")

def test_invalid_application_references_have_distinct_paths(config_payload: dict[str, Any]) -> None:
    limit = config_payload["schedules"][0]["intervals"][0]["apps"][0]
    limit["application"] = 999
    assert_invalid(config_payload, "references unknown Application 999", "$")

    limit["application"] = 701
    detection = config_payload["applications"][0]["detections"][0]
    detection.update(prc_name="[", prc_name_match="regex")
    assert_invalid(config_payload, "not a valid regular expression", "$.applications[0].detections[0]")

@pytest.mark.parametrize(
    ("data", "message"),
    [
        ("{\"ident\": 1, \"ident\": 2}", "duplicate object key 'ident'"),
        ("{\"ident\":", "invalid JSON"),
        ("{\"ident\": NaN}", "invalid JSON constant NaN"),
    ],
)
def test_invalid_json_is_reported_as_config_error(data: str, message: str) -> None:
    assert_invalid_model(parse_config, ConfigError, data, message, "$")
