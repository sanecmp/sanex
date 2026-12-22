"""System-wide orchestration of per-account accounting cycles."""

import asyncio
import logging
from collections.abc import Mapping
from dataclasses import dataclass
from typing import Protocol

from ..accounting.clock import AccountingStep, ActiveTimeClock
from ..accounting.cycle import AccountCycle, AccountCycleResult, SessionObservation
from ..exceptions import AccountingError
from ..model.session import LoginSession
from ..model.window import AtspiWindowSnapshot
from ..platform.process import ProcessObserver

logger = logging.getLogger(__name__)

class SessionSource(Protocol):
    """Complete source of current graphical login sessions."""

    async def read_sessions(self) -> tuple[LoginSession, ...]:
        """Read the graphical sessions currently available to the service."""
        ...

class SessionWindowSource(Protocol):
    """Lifecycle and snapshots for per-session window observers."""

    async def reconcile(self, sessions: tuple[LoginSession, ...]) -> None: ...

    async def read_windows(self, session: LoginSession) -> AtspiWindowSnapshot:
        """Read an accessibility snapshot for one reconciled session."""
        ...

@dataclass(frozen=True, slots=True)
class AccountWalkResult:
    """Result or isolated failure of one account cycle."""

    uid: int
    result: AccountCycleResult | None = None
    error: Exception | None = None

@dataclass(frozen=True, slots=True)
class SupervisorResult:
    """Results produced from one shared logind snapshot."""

    timestamp: int
    elapsed: int
    sessions: tuple[LoginSession, ...]
    accounts: tuple[AccountWalkResult, ...]

@dataclass(slots=True)
class Supervisor:
    """Take one system snapshot and advance every configured account once."""

    session_source: SessionSource
    window_source: SessionWindowSource
    cycles: Mapping[int, AccountCycle]
    clock: ActiveTimeClock
    process_observer: ProcessObserver | None = None

    def __post_init__(self) -> None:

        for uid, cycle in self.cycles.items():

            if not isinstance(uid, int) or isinstance(uid, bool) or uid < 0:
                raise AccountingError("supervisor account UID is invalid")

            if cycle.runtime.uid != uid:
                raise AccountingError(
                    f"supervisor key UID {uid} does not match cycle UID "
                    f"{cycle.runtime.uid}"
                )

    async def walk(
        self,
        *,
        existing: bool = False,
        step: AccountingStep | None = None,
    ) -> SupervisorResult:
        """Advance all account cycles from one complete logind snapshot."""

        if not isinstance(existing, bool):
            raise AccountingError("existing supervisor flag is invalid")

        if step is None:
            step = self.clock.sample()

        sessions = await self.session_source.read_sessions()
        observations = await self._observe_windows(sessions)
        by_uid: dict[int, list[SessionObservation]] = {
            uid: []
            for uid in self.cycles
        }

        for observation in observations:
            account_observations = by_uid.get(observation.session.uid)

            if account_observations is not None:
                account_observations.append(observation)

        results: list[AccountWalkResult] = []

        if self.process_observer is not None:
            self.process_observer.begin_walk()

        for uid, cycle in sorted(self.cycles.items()):
            try:
                result = await cycle.run(
                    tuple(by_uid[uid]),
                    step,
                    existing=existing,
                )

            except Exception as error:
                logger.exception("Account cycle failed for UID %s", uid)
                results.append(AccountWalkResult(uid=uid, error=error))

            else:
                results.append(AccountWalkResult(uid=uid, result=result))

        return SupervisorResult(
            timestamp=step.timestamp,
            elapsed=step.elapsed,
            sessions=sessions,
            accounts=tuple(results),
        )

    async def _observe_windows(
        self,
        sessions: tuple[LoginSession, ...],
    ) -> tuple[SessionObservation, ...]:
        relevant = tuple(
            session
            for session in sessions
            if session.uid in self.cycles and self.cycles[session.uid].collect
        )
        ready = tuple(session for session in relevant if session.is_ready())
        try:
            await self.window_source.reconcile(ready)

        except Exception:
            logger.exception("Cannot prepare window observers; continuing with session data")
            return tuple(SessionObservation(session, None) for session in relevant)

        snapshots = await asyncio.gather(
            *(self.window_source.read_windows(session) for session in ready),
            return_exceptions=True,
        )
        snapshots_by_ident = dict(zip((session.ident for session in ready), snapshots, strict=True))
        observations: list[SessionObservation] = []

        for session in relevant:
            # Transitional sessions remain present for accounting, without starting observers.
            snapshot = snapshots_by_ident.get(session.ident)

            if isinstance(snapshot, asyncio.CancelledError):
                raise snapshot

            if isinstance(snapshot, Exception):
                logger.warning(
                    "Window observation failed for session %s of UID %s: %s",
                    session.ident,
                    session.uid,
                    snapshot,
                )
                observations.append(SessionObservation(session, None))

            else:
                observations.append(SessionObservation(session, snapshot))

        return tuple(observations)
