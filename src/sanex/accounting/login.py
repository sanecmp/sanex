"""Reconciliation and snapshot reporting for graphical login sessions."""

from collections.abc import Iterable
from dataclasses import dataclass
from typing import TYPE_CHECKING
from uuid import uuid4

from sanelib.protocol import SessionSnapshot

from ..exceptions import AccountingError
from ..model.session import LoginSession
from ..model.state import SessionRun
from .validation import require_nonnegative

if TYPE_CHECKING:
    from .runtime import AccountRuntime

@dataclass(frozen=True, slots=True)
class SessionReconciliation:
    """Session runs and snapshots changed by one complete logind snapshot."""

    started: tuple[SessionRun, ...]
    ended: tuple[SessionRun, ...]
    records: tuple[SessionSnapshot, ...]

def _reconcile_login_sessions(
    runtime: "AccountRuntime",
    sessions: Iterable[LoginSession],
    timestamp: int,
    elapsed: int,
    existing: bool = False,
    *,
    accounted_until: int | None = None,
) -> SessionReconciliation:
    """Reconcile graphical sessions for one account and emit changed snapshots."""
    state = runtime.state
    require_nonnegative(timestamp, "session timestamp")
    require_nonnegative(elapsed, "session elapsed time")

    if not isinstance(existing, bool):
        raise AccountingError("existing session flag is invalid")

    current = tuple(sorted(sessions, key=lambda session: session.ident))

    if len({session.ident for session in current}) != len(current):
        raise AccountingError("logind snapshot contains duplicate session ident")

    previous = {run.sess_ident: run for run in state.sess_runs}

    for run in previous.values():

        if run.reported and not (existing and run.interrupted):
            run.advance(timestamp, elapsed, accounted_until=accounted_until)

    current_runs: list[SessionRun] = []
    started_runs: list[SessionRun] = []
    records: list[SessionSnapshot] = []

    for session in current:
        run = previous.pop(session.ident, None)

        if run is None:
            run = SessionRun(
                run_ident=uuid4(),
                sess_ident=session.ident,
                started=session.started,
                observed_at=timestamp,
                terminate_requested=None,
                break_duration=0,
            )
            started_runs.append(run)
            records.append(run.build_snapshot())

        elif not run.reported:
            # Imported quota state is not evidence that the session survived.
            run.observed_at = timestamp
            run.reported = True
            run.revision += 1
            records.append(run.build_snapshot())

        elif existing and run.interrupted:
            run.advance(timestamp, 0)

        if existing and run.interrupted and session.is_ready() and run.terminate_requested is not None:
            # The previous service stopped between persisting the intent and
            # observing its outcome. Re-evaluate only a still-live session.
            run.terminate_requested = None
            run.break_duration = 0

        current_runs.append(run)

    ended_runs = tuple(sorted(previous.values(), key=lambda run: run.sess_ident))

    for run in ended_runs:

        if (record := runtime.finish_login(run)) is not None:
            records.append(record)

    state.sess_runs = current_runs
    return SessionReconciliation(
        started=tuple(started_runs),
        ended=ended_runs,
        records=tuple(records),
    )
