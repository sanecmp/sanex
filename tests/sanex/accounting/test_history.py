"""Continuous accounting across saves, uploads and explicit interruptions."""

from typing import Any
from uuid import uuid4

import pytest
from sanelib.protocol import Actor

from sanex.accounting.clock import ActiveTimeClock
from sanex.model.state import SessionRun, decode_runtime_state

_START = 1_790_000_000

@pytest.mark.parametrize("checkpoint_every", [1, 5, 300])
def test_continuous_fractional_steps_extend_a_single_segment(checkpoint_every: int) -> None:
    elapsed = 0
    clock = ActiveTimeClock(
        now=lambda: elapsed, boottime=lambda: elapsed,
        wall=lambda: _START * 1_000_000_000 + 400_000_000 + elapsed,
    )
    run = SessionRun(
        run_ident=uuid4(), started=_START, observed_at=_START, sess_ident="3", terminate_requested=None,
        break_duration=0,
    )
    initial = run.build_snapshot()

    for index in range(1, 38_141):
        elapsed += 1_050_000_000
        step = clock.sample()
        run.advance(step.timestamp, step.elapsed, accounted_until=step.ended)

        if index % checkpoint_every == 0:
            snapshot = run.build_snapshot()
            assert snapshot.segments == ((_START, _START + elapsed // 1_000_000_000),)
            assert snapshot.ident == initial.ident

    final = run.finish(step.timestamp, Actor.USER)
    assert final.segments == ((_START, _START + 40_047),)
    assert run.duration == 40_047
    assert initial.segments == ()
    assert final.ident == initial.ident
    assert final.revision > snapshot.revision > initial.revision

@pytest.mark.parametrize("collection", ["sess_runs", "prc_runs"])
def test_restart_even_at_same_second_prevents_segment_extension(
    runtime_payload: dict[str, Any], collection: str,
) -> None:
    run = getattr(decode_runtime_state(runtime_payload), collection)[0]
    previous = run.build_snapshot()
    boundary = previous.segments[-1][1]
    run.interrupt()
    run.advance(boundary, 0)
    assert run.build_snapshot() == previous
    run.advance(boundary + 5, 5)
    assert run.build_snapshot().segments == (*previous.segments, (boundary, boundary + 5))

def test_repeated_calendar_segment_is_not_deduplicated(runtime_payload: dict[str, Any]) -> None:
    run = decode_runtime_state(runtime_payload).sess_runs[0]
    previous = run.build_snapshot()
    boundary = previous.segments[-1][1]
    run.interrupt()
    run.advance(boundary, 10, accounted_until=boundary + 10)
    run.interrupt()
    run.advance(boundary + 10, 10)
    repeated = (boundary, boundary + 10)
    assert run.build_snapshot().segments == (*previous.segments, repeated, repeated)
    assert run.duration == sum(end - start for start, end in previous.segments) + 20

def test_discovery_after_midnight_does_not_charge_previous_day() -> None:
    midnight = 1_790_899_200
    elapsed = 0
    clock = ActiveTimeClock(
        now=lambda: elapsed, boottime=lambda: elapsed,
        wall=lambda: midnight * 1_000_000_000 - 100_000_000 + elapsed,
    )
    elapsed += 200_000_000
    discovery = clock.sample()
    assert discovery.elapsed == 0
    run = SessionRun(
        run_ident=uuid4(), started=discovery.timestamp, observed_at=discovery.timestamp,
        sess_ident="3", terminate_requested=None, break_duration=0,
    )

    for change in (1_000_000_000, 1_050_000_000, 1_950_000_000):
        elapsed += change
        step = clock.sample()
        run.advance(step.timestamp, step.elapsed, accounted_until=step.ended)

    assert run.segments == [(midnight, midnight + 4)]
    assert run.duration == 4
