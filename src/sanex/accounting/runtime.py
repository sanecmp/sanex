"""Mutable accounting aggregate for one local operating-system account."""

from collections.abc import Iterable
from dataclasses import dataclass
from datetime import date
from itertools import islice

from sanelib.protocol import Actor, ApplicationSnapshot, SessionSnapshot

from ..model.session import LoginSession
from ..model.state import (
    ProcessRun,
    RangeOccurrence,
    RuntimeState,
    SessionRun,
    SessionUsage,
)
from ..model.window import AtspiWindowSnapshot
from ..platform.process import ProcessWindowGroup
from .login import SessionReconciliation, _reconcile_login_sessions
from .process import (
    ProcessReconciliation,
    _create_process_records,
    _reconcile_session_windows,
)
from .schedule import ActiveRange
from .validation import require_nonnegative

_RECENT_DAYS = 14

@dataclass(slots=True)
class AccountRuntime:
    """Own all mutable accounting state for one UID."""

    uid: int
    state: RuntimeState

    def __post_init__(self) -> None:
        require_nonnegative(self.uid, "account runtime UID")

    def find_occurrence(
        self,
        range_ident: int,
        occurrence_date: date,
    ) -> RangeOccurrence | None:
        """Find existing quota consumption for one range occurrence."""
        return next(
            (
                occurrence
                for occurrence in self.state.occurrences
                if occurrence.range_ident == range_ident
                and occurrence.date == occurrence_date
            ),
            None,
        )

    def ensure_occurrence(self, selected: ActiveRange) -> RangeOccurrence:
        """Return existing quota consumption or append an empty occurrence."""
        occurrences = self.state.occurrences

        if occurrences and occurrences[-1].date != selected.occurrence_date:
            self._retain_recent_occurrences(selected.occurrence_date)

        occurrence = self.find_occurrence(
            selected.interval.ident,
            selected.occurrence_date,
        )

        if occurrence is not None:
            return occurrence

        occurrence = RangeOccurrence(
            range_ident=selected.interval.ident,
            date=selected.occurrence_date,
            sessions=[],
            apps=[],
        )
        self.state.occurrences.append(occurrence)
        return occurrence

    def _retain_recent_occurrences(self, current: date) -> None:
        # Keep days by last use, not calendar distance: a single clock jump
        # must not erase the budget that applies when the clock is corrected.
        occurrences = self.state.occurrences
        previous = dict.fromkeys(entry.date for entry in reversed(occurrences) if entry.date != current)
        recent = set(islice(previous, _RECENT_DAYS - 1))
        self.state.occurrences = [
            entry for entry in occurrences
            if entry.date != current and (
                entry.date in recent
                or any(usage.active for usage in entry.sessions)
                or any(usage.active for usage in entry.apps)
            )
        ]
        self.state.occurrences.extend(entry for entry in occurrences if entry.date == current)

    def reconcile_sessions(
        self,
        sessions: Iterable[LoginSession],
        timestamp: int,
        elapsed: int,
        *,
        existing: bool = False,
        accounted_until: int | None = None,
    ) -> SessionReconciliation:
        """Reconcile a complete graphical-session snapshot."""
        return _reconcile_login_sessions(
            self,
            sessions,
            timestamp,
            elapsed,
            existing=existing,
            accounted_until=accounted_until,
        )

    def reconcile_windows(
        self,
        sess_ident: str,
        groups: Iterable[ProcessWindowGroup],
        snapshot: AtspiWindowSnapshot,
        timestamp: int,
        elapsed: int,
        *,
        accounted_until: int | None = None,
        existing: bool = False,
    ) -> ProcessReconciliation:
        """Reconcile a complete window snapshot for one login session."""
        return _reconcile_session_windows(
            self,
            sess_ident,
            groups,
            snapshot,
            timestamp,
            elapsed,
            accounted_until=accounted_until,
            existing=existing,
        )

    def advance_unobserved_processes(
        self,
        sess_ident: str,
        elapsed: int,
        *,
        timestamp: int,
        accounted_until: int | None = None,
    ) -> None:
        """Advance known runs while preserving an unavailable window snapshot."""
        require_nonnegative(elapsed, "unobserved process elapsed time")
        require_nonnegative(timestamp, "unobserved process timestamp")
        window_idents = {window.ident for window in self.state.wnds if window.sess_ident == sess_ident}

        for run in self.state.prc_runs:

            if run.awaiting_observation:
                continue

            if run.sess_ident == sess_ident or any(wnd_ident in window_idents for wnd_ident in run.wnds):
                run.advance(timestamp, elapsed, accounted_until=accounted_until)

    def list_window_idents(self, sess_ident: str) -> tuple[int, ...]:
        """Return stable identities of current windows in one login session."""
        return tuple(
            window.ident
            for window in self.state.wnds
            if window.sess_ident == sess_ident
        )

    def create_process_records(
        self,
        ended: Iterable[ProcessRun],
        min_duration: int,
        timestamp: int,
        actor: Actor = Actor.UNKNOWN,
    ) -> tuple[ApplicationSnapshot, ...]:
        """Report threshold crossings and completed application runs."""
        return _create_process_records(
            self,
            ended,
            min_duration,
            timestamp,
            actor,
        )

    def get_session_run(self, sess_ident: str) -> SessionRun | None:
        """Return the active statistical run for a login session."""
        return next(
            (entry for entry in self.state.sess_runs if entry.sess_ident == sess_ident),
            None,
        )

    def get_active_session_usages(self, sess_ident: str) -> tuple[SessionUsage, ...]:
        """Return active quota usages for a login session across occurrences."""
        return tuple(
            usage
            for occurrence in self.state.occurrences
            for usage in occurrence.sessions
            if usage.ident == sess_ident and usage.active
        )

    def get_latest_break_duration(self, sess_ident: str) -> int:
        """Return the latest active usage's configured mandatory break."""
        usages = self.get_active_session_usages(sess_ident)

        if not usages:
            return 0

        return max(usages, key=lambda usage: usage.started).break_duration

    def finish_login(self, run: SessionRun) -> SessionSnapshot | None:
        """End a login and start its break at the last confirmed observation."""
        usages = self.get_active_session_usages(run.sess_ident)
        forced = run.terminate_requested is not None or any(usage.terminate_requested is not None for usage in usages)

        for usage in usages:
            self.finish_session(usage, run.observed_at)

        if run.terminate_requested is not None and run.break_duration > 0:
            self.state.break_till = max(self.state.break_till or 0, run.observed_at + run.break_duration)

        if not run.reported:
            return None

        record = run.finish(run.observed_at, Actor.SANEX if forced else Actor.UNKNOWN)
        self.state.pending.append(record)
        return record

    def finish_session(self, usage: SessionUsage, timestamp: int) -> int | None:
        """Finish a session usage and extend the account break when required."""
        require_nonnegative(timestamp, "session finish timestamp")

        if not usage.active:
            return self.state.break_till

        usage.active = False
        forced = usage.terminate_requested is not None
        voluntary_threshold_reached = (
            usage.max_duration is not None
            and usage.spent * 5 > usage.max_duration * 4
        )

        if (forced or voluntary_threshold_reached) and usage.break_duration > 0:
            candidate = timestamp + usage.break_duration
            self.state.break_till = max(self.state.break_till or 0, candidate)

        return self.state.break_till

    def break_remaining(self, timestamp: int) -> int:
        """Return whole seconds remaining in the account-wide mandatory break."""
        require_nonnegative(timestamp, "break timestamp")
        return max(0, (self.state.break_till or 0) - timestamp)

    def suspend_collection(self) -> None:
        """Discard live observations without sending activity or spending quotas."""
        self.state.sess_runs = []
        self.state.prc_runs = []
        self.state.wnds = []

        for occurrence in self.state.occurrences:

            for usage in occurrence.sessions:

                if usage.active:
                    usage.active = False
                    usage.terminate_requested = None

        self.clear_active_windows()

    def clear_active_windows(self) -> None:
        """End active applications, including windowless ones, without refunding quotas."""

        for occurrence in self.state.occurrences:

            for usage in occurrence.apps:
                usage.deactivate()
