"""Best-effort closing of concrete windows blocked by application rules."""

import logging
from dataclasses import dataclass
from typing import Protocol
from uuid import uuid4

from sanelib.protocol import EnforcementFailure, EnforcementFailureReason

from ..accounting.app_policy import AppPolicyDecision, BlockedWindow
from ..accounting.runtime import AccountRuntime
from ..accounting.validation import require_nonnegative
from ..exceptions import AccountingError, AtspiError, WindowAgentError, X11Error
from ..model.state import CloseAttempt
from ..model.window import AtspiWindow
from .session import StateSaver

logger = logging.getLogger(__name__)

class WindowCloser(Protocol):
    """Minimal interface for requesting closure of one concrete window."""

    async def close_window(
        self,
        uid: int,
        sess_ident: str,
        window: AtspiWindow,
    ) -> bool: ...

@dataclass(slots=True)
class AppEnforcer:
    """Persist each window close request and verify it on the next readable snapshot."""

    runtime: AccountRuntime
    closer: WindowCloser
    state_saver: StateSaver

    async def enforce(
        self,
        decision: AppPolicyDecision,
        timestamp: int,
        unavailable: tuple[int, ...] = (),
    ) -> tuple[EnforcementFailure, ...]:
        """Apply one complete policy snapshot and queue newly created failures."""
        require_nonnegative(timestamp, "application enforcement timestamp")
        blocked_idents = {blocked.window.state.ident for blocked in decision.blocked}

        if len(blocked_idents) != len(decision.blocked):
            raise AccountingError("application decision contains duplicate window ident")

        state = self.runtime.state
        failures: list[EnforcementFailure] = []

        if decision.windowless_over_limit:
            active = {
                usage.ident: usage for occurrence in state.occurrences for usage in occurrence.apps if usage.active
            }

            for ident in decision.windowless_over_limit:
                usage = active[ident]

                if usage.windowless_reported:
                    continue

                logger.warning(
                    "Application limit %d reached for UID %d without a reachable window", ident, self.runtime.uid,
                )
                issue = EnforcementFailure(
                    ident=uuid4(), timestamp=timestamp, application_ident=ident, wnd_ident=None,
                    reason=EnforcementFailureReason.WINDOW_UNAVAILABLE,
                )
                failures.append(issue)
                state.pending.append(issue)
                usage.windowless_reported = True

        for window in state.wnds:

            if window.ident not in blocked_idents and window.ident not in unavailable:
                window.close_attempt = None

        for blocked in decision.blocked:
            window = blocked.window.state
            attempt = window.close_attempt

            if attempt is None:
                attempt = CloseAttempt()
                window.close_attempt = attempt
                try:
                    self.state_saver.save(self.runtime.uid, state)

                except Exception:
                    window.close_attempt = None
                    raise

                attempt.failure = await self._request_close(blocked)

            elif attempt.failure is None:
                attempt.failure = EnforcementFailureReason.CLOSE_TIMEOUT

            records = self._failures(blocked, attempt, timestamp)
            state.pending.extend(records)
            failures.extend(records)

        return tuple(failures)

    async def _request_close(
        self,
        blocked: BlockedWindow,
    ) -> EnforcementFailureReason | None:
        try:
            accepted = await self.closer.close_window(
                self.runtime.uid,
                blocked.window.state.sess_ident,
                blocked.window.observed,
            )

        except (AtspiError, WindowAgentError, X11Error, OSError) as error:
            logger.warning(
                "Unable to close window %s for applications %s: %s",
                blocked.window.state.ident,
                blocked.application_idents,
                error,
            )
            return EnforcementFailureReason.CLOSE_FAILED

        if not accepted:
            return EnforcementFailureReason.CLOSE_UNSUPPORTED

        return None

    def _failures(
        self,
        blocked: BlockedWindow,
        attempt: CloseAttempt,
        timestamp: int,
    ) -> tuple[EnforcementFailure, ...]:

        if attempt.failure is None:
            return ()

        failures: list[EnforcementFailure] = []

        for application_ident in blocked.application_idents:

            if application_ident in attempt.reported_applications:
                continue

            failures.append(
                EnforcementFailure(
                    ident=uuid4(),
                    timestamp=timestamp,
                    application_ident=application_ident,
                    wnd_ident=blocked.window.state.ident,
                    reason=attempt.failure,
                )
            )
            attempt.reported_applications.append(application_ident)

        return tuple(failures)
