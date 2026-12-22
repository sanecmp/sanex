"""Shared factories for accounting tests."""

from typing import Any

from sanelib.protocol import AppLimit, DetectionRule, decode_config

from sanex.model.state import RangeOccurrence, decode_runtime_state


def configured_detection(config_payload: dict[str, Any], **changes: object) -> DetectionRule:
    """Build a detection alternative from the shared configuration."""
    payload = decode_config(config_payload).applications[0].detections[0].model_dump()
    return DetectionRule.model_validate(payload | changes)

def configured_limit(config_payload: dict[str, Any], **changes: object) -> AppLimit:
    """Build a quota from the shared configuration."""
    payload = decode_config(config_payload).schedules[0].intervals[0].apps[0].model_dump()
    return AppLimit.model_validate(payload | changes)

def runtime_occurrence(runtime_payload: dict[str, Any]) -> RangeOccurrence:
    """Load the range occurrence from the shared runtime fixture."""
    return decode_runtime_state(runtime_payload).occurrences[0]
