"""Account session policy evaluation and persistent termination decisions."""

from dataclasses import dataclass
from enum import StrEnum

from sanelib.protocol import Account

from ..exceptions import AccountingError
from ..model.state import SessionRun, SessionUsage
from .runtime import AccountRuntime
from .schedule import ScheduleResolver, ScheduleSpan
from .session import SessionQuota
from .validation import require_nonnegative


class SessionDenial(StrEnum):
    """Reason why one observed login session must be terminated."""

    MANDATORY_BREAK = "mandatory_break"
    OUTSIDE_RANGE = "outside_range"
    MAX_SESSIONS = "max_sessions"
    MAX_DURATION = "max_duration"

@dataclass(frozen=True, slots=True)
class SessionDecision:
    """Current policy result and whether a new terminate call is required."""

    allowed: bool
    reason: SessionDenial | None = None
    terminate_at: int | None = None
    break_duration: int = 0
    usage: SessionUsage | None = None

    @property
    def terminate(self) -> bool:
        """Whether the enforcer should persist and issue a new request."""
        return self.terminate_at is not None

@dataclass(frozen=True, slots=True)
class SessionPolicyEvaluator:
    """Evaluate session policy using one configuration-bound schedule resolver."""

    runtime: AccountRuntime
    resolver: ScheduleResolver

    def charge_departures(
        self, account: Account, present: set[str], timestamp: int, elapsed: int, accounted_until: int,
    ) -> None:
        """Charge departing sessions before their final break is calculated."""
        schedule = self.resolver.config.get_schedule(account)

        if not elapsed or schedule is None:
            return

        for run in self.runtime.state.sess_runs:

            if run.sess_ident not in present and run.reported:
                step = self.resolver.select_step(schedule, timestamp, elapsed, accounted_until)
                self._charge_elapsed(run.sess_ident, step.spans)

    def _charge_elapsed(self, sess_ident: str, spans: tuple[ScheduleSpan, ...]) -> None:
        # Only a login with prior observation can consume time before this step.

        if not spans or not self.runtime.get_active_session_usages(sess_ident):
            return

        for span in spans:
            selected = span.selected
            quota = SessionQuota(self.runtime.ensure_occurrence(selected), selected.interval)
            check = quota.start(sess_ident, span.started)

            if check.allowed and check.usage is not None:
                quota.spend(check.usage, span.seconds)

    def evaluate(
        self,
        account: Account,
        sess_ident: str,
        timestamp: int,
        elapsed: int,
        *,
        accounted_until: int | None = None,
    ) -> SessionDecision:
        """Apply current account schedule and quotas to one live session."""
        require_nonnegative(timestamp, "policy timestamp")
        require_nonnegative(elapsed, "policy elapsed time")
        run = self.runtime.get_session_run(sess_ident)

        if run is None:
            raise AccountingError(f"session {sess_ident} has no active SessionRun")

        if not account.apply:
            return SessionDecision(allowed=True)

        schedule = self.resolver.config.get_schedule(account)

        if schedule is None:
            raise AccountingError("restricted account has no schedule")

        remaining_break = self.runtime.break_remaining(timestamp)

        if remaining_break > 0:
            return _deny(run, timestamp, 0, SessionDenial.MANDATORY_BREAK)

        step = self.resolver.select_step(schedule, timestamp, elapsed, accounted_until)
        self._charge_elapsed(sess_ident, step.spans)
        selected = step.current

        if selected is None:
            break_duration = self.runtime.get_latest_break_duration(sess_ident)
            return _deny(run, timestamp, break_duration, SessionDenial.OUTSIDE_RANGE)

        occurrence = self.runtime.ensure_occurrence(selected)
        quota = SessionQuota(occurrence, selected.interval)
        check = quota.start(sess_ident, timestamp)

        if check.limit is not None:
            return _deny(
                run,
                timestamp,
                selected.interval.break_duration,
                SessionDenial(check.limit.value),
                usage=check.usage,
            )

        return SessionDecision(allowed=True, usage=check.usage)

def _deny(
    run: SessionRun,
    timestamp: int,
    break_duration: int,
    reason: SessionDenial,
    usage: SessionUsage | None = None,
) -> SessionDecision:
    return SessionDecision(
        allowed=False,
        reason=reason,
        terminate_at=timestamp if run.terminate_requested is None else None,
        break_duration=break_duration,
        usage=usage,
    )
