"""Complete accounting and enforcement cycle for one local account."""

import logging
from dataclasses import dataclass, field

from sanelib.protocol import Account, ActivityRecord, ApplicationSnapshot, Config, ObservationSource

from ..enforcement.app import AppEnforcer, WindowCloser
from ..enforcement.session import SessionEnforcer, SessionTerminator, StateSaver
from ..exceptions import AccountingError, ProcessError
from ..model.session import LoginSession
from ..model.window import AtspiWindowReference, AtspiWindowSnapshot
from ..platform.process import WindowProcessResolver
from .app import ApplicationIndex
from .app_policy import AppPolicyDecision, AppPolicyEvaluator
from .clock import AccountingStep
from .policy import SessionDecision, SessionPolicyEvaluator
from .runtime import AccountRuntime
from .schedule import ScheduleResolver

logger = logging.getLogger(__name__)
_TERMINATION_GRACE = 30

@dataclass(frozen=True, slots=True)
class SessionObservation:
    """One current login session and its available AT-SPI snapshot."""

    session: LoginSession
    snapshot: AtspiWindowSnapshot | None

@dataclass(frozen=True, slots=True)
class SessionCycleDecision:
    """Policy decision associated with one concrete login session."""

    sess_ident: str
    decision: SessionDecision

@dataclass(frozen=True, slots=True)
class AccountCycleResult:
    """Observable result of one completed account-processing cycle."""

    records: tuple[ActivityRecord, ...]
    session_decisions: tuple[SessionCycleDecision, ...]
    app_decision: AppPolicyDecision
    saved: bool

@dataclass(slots=True)
class AccountCycle:
    """Orchestrate observation, accounting, enforcement and persistence."""

    runtime: AccountRuntime
    config: Config
    process_resolver: WindowProcessResolver
    terminator: SessionTerminator
    window_closer: WindowCloser
    state_saver: StateSaver
    enforcement_enabled: bool = True
    matchers: ApplicationIndex = field(default_factory=dict)
    _account: Account = field(init=False, repr=False)
    _session_policy: SessionPolicyEvaluator = field(init=False, repr=False)
    _app_policy: AppPolicyEvaluator = field(init=False, repr=False)
    _session_enforcer: SessionEnforcer = field(init=False, repr=False)
    _app_enforcer: AppEnforcer = field(init=False, repr=False)
    _termination_wait: dict[str, int] = field(default_factory=dict, init=False, repr=False)
    _unsaved_elapsed: int = field(default=0, init=False, repr=False)
    _saved_once: bool = field(default=False, init=False, repr=False)

    def __post_init__(self) -> None:
        account = next(
            (entry for entry in self.config.accounts if entry.uid == self.runtime.uid),
            None,
        )

        if account is None:
            raise AccountingError(
                f"configuration has no account for UID {self.runtime.uid}"
            )

        if self.runtime.state.config_ident != self.config.ident:
            raise AccountingError("runtime state does not match configuration ident")

        resolver = ScheduleResolver.for_config(self.config)
        self._account = account
        self._session_policy = SessionPolicyEvaluator(self.runtime, resolver)
        self._app_policy = AppPolicyEvaluator(self.runtime, resolver, self.matchers)
        self._session_enforcer = SessionEnforcer(
            self.runtime,
            self.terminator,
            self.state_saver,
        )
        self._app_enforcer = AppEnforcer(self.runtime, self.window_closer, self.state_saver)

    @property
    def collect(self) -> bool:
        """Whether this account currently requires window observation."""
        return self._account.collect

    async def run(
        self,
        observations: tuple[SessionObservation, ...],
        step: AccountingStep,
        *,
        existing: bool = False,
    ) -> AccountCycleResult:
        """Process one complete, internally consistent account snapshot."""
        timestamp = step.timestamp
        elapsed = step.elapsed

        if not isinstance(existing, bool):
            raise AccountingError("existing account-cycle flag is invalid")

        if existing and any(run.interrupted for run in self.runtime.state.sess_runs):
            elapsed = 0

        observations = tuple(sorted(observations, key=lambda item: item.session.ident))
        self._validate_observations(observations)
        self._unsaved_elapsed += elapsed

        if not self._account.collect:
            self.process_resolver.retain_sessions(self.runtime.uid, frozenset())
            self.runtime.suspend_collection()
            saved = self._save_if_due()
            return AccountCycleResult(
                records=(),
                session_decisions=(),
                app_decision=AppPolicyDecision(),
                saved=saved,
            )

        sessions = tuple(item.session for item in observations)
        observations_by_ident = {item.session.ident: item for item in observations}
        self._session_policy.charge_departures(
            self._account, set(observations_by_ident), timestamp, elapsed, step.ended,
        )
        session_result = self.runtime.reconcile_sessions(
            sessions,
            timestamp,
            elapsed,
            existing=existing,
            accounted_until=step.ended,
        )
        started = {run.sess_ident for run in session_result.started}
        decisions = tuple(
            SessionCycleDecision(
                sess_ident=observation.session.ident,
                decision=self._session_policy.evaluate(
                    self._account,
                    observation.session.ident,
                    timestamp,
                    0 if observation.session.ident in started else elapsed,
                    accounted_until=step.ended,
                ),
            )
            for observation in observations
        )
        records: list[ActivityRecord] = [*session_result.records]
        saved = False
        try:
            applications, app_decision, unavailable = self._observe_applications(
                observations_by_ident, step, elapsed, existing=existing,
            )
            records.extend(applications)

        finally:

            if observations or records or self.runtime.state.observed_at is None:
                self.runtime.state.observed_at = timestamp

            if step.interrupted:

                for run in (*self.runtime.state.sess_runs, *self.runtime.state.prc_runs):
                    run.interrupt()

            # A failed application observer must not disable session limits.

            if self.enforcement_enabled:

                for run in session_result.ended:
                    self._termination_wait.pop(run.sess_ident, None)

                for item in decisions:

                    if await self._session_enforcer.enforce(item.sess_ident, item.decision):
                        saved = True
                        self._termination_wait[item.sess_ident] = 0

                    elif item.sess_ident in self._termination_wait:
                        session = observations_by_ident[item.sess_ident].session
                        self._check_termination(session, elapsed)

                if saved:
                    self._mark_saved()

        if self.enforcement_enabled:
            records.extend(await self._app_enforcer.enforce(app_decision, timestamp, unavailable))

        if not saved or self.runtime.state.pending:
            saved = self._save_if_due(force=bool(records) or step.interrupted)

        return AccountCycleResult(
            records=tuple(records),
            session_decisions=decisions,
            app_decision=app_decision,
            saved=saved,
        )

    def _check_termination(self, session: LoginSession, elapsed: int) -> None:
        waited = self._termination_wait[session.ident] + elapsed

        if not session.is_ready():
            del self._termination_wait[session.ident]

        elif waited >= _TERMINATION_GRACE:
            del self._termination_wait[session.ident]
            logger.warning(
                "Session %s for UID %d remains available %d seconds after termination request",
                session.ident, session.uid, waited,
            )

        else:
            self._termination_wait[session.ident] = waited

    def _observe_applications(
        self,
        observations_by_ident: dict[str, SessionObservation],
        step: AccountingStep,
        elapsed: int,
        *,
        existing: bool,
    ) -> tuple[tuple[ApplicationSnapshot, ...], AppPolicyDecision, tuple[int, ...]]:
        timestamp = step.timestamp
        session_idents = set(observations_by_ident)
        self.process_resolver.retain_sessions(self.runtime.uid, frozenset(session_idents))
        session_idents.update(window.sess_ident for window in self.runtime.state.wnds)
        session_idents.update(run.sess_ident for run in self.runtime.state.prc_runs if run.sess_ident is not None)

        if not session_idents and not self.runtime.state.prc_runs:
            self.runtime.clear_active_windows()
            return (), AppPolicyDecision(), ()

        resolved_windows = []
        processes = []
        unavailable_wnds = []
        ended_processes = []

        for sess_ident in sorted(session_idents):
            observation = observations_by_ident.get(sess_ident)
            snapshot = AtspiWindowSnapshot() if observation is None else None
            groups = ()

            if observation is not None and observation.session.is_ready():
                snapshot = observation.snapshot

                if snapshot is None and self.process_resolver.observer is not None:
                    # Check processes independently without treating inaccessible windows as closed.
                    snapshot = AtspiWindowSnapshot(
                        unavailable_sources=(ObservationSource.ATSPI, ObservationSource.EWMH),
                    )

            if observation is not None and snapshot is not None:
                inaccessible: list[AtspiWindowReference] = []
                try:
                    groups = self.process_resolver.resolve(
                        snapshot.windows, self.runtime.uid, self.config.ignored_prcs,
                        sess_ident=sess_ident, unavailable=inaccessible,
                    )

                    if inaccessible:
                        snapshot = snapshot.model_copy(update={
                            "unavailable_windows": (*snapshot.unavailable_windows, *inaccessible),
                        })

                except ProcessError as error:
                    logger.warning("Cannot inspect process %d in session %s", error.pid, sess_ident)
                    snapshot = None

            if snapshot is None:
                unavailable_wnds.extend(self.runtime.list_window_idents(sess_ident))
                self.runtime.advance_unobserved_processes(
                    sess_ident, elapsed, timestamp=timestamp, accounted_until=step.ended,
                )
                continue

            processes.extend(group for group in groups if not group.windows)
            process_result = self.runtime.reconcile_windows(
                sess_ident,
                groups,
                snapshot,
                timestamp,
                elapsed,
                accounted_until=step.ended,
                existing=existing,
            )

            if not snapshot.complete:
                unavailable_wnds.extend(process_result.unavailable_wnds)

            resolved_windows.extend(process_result.windows)
            ended_processes.extend(process_result.ended)

        records = self.runtime.create_process_records(ended_processes, self.config.min_prc_duration, timestamp)
        unavailable = tuple(unavailable_wnds)
        decision = self._app_policy.evaluate(
            self._account, tuple(resolved_windows), unavailable, timestamp, elapsed,
            processes=tuple(processes), accounted_until=step.ended,
        )
        return records, decision, unavailable

    def _validate_observations(
        self,
        observations: tuple[SessionObservation, ...],
    ) -> None:
        idents = [item.session.ident for item in observations]

        if len(set(idents)) != len(idents):
            raise AccountingError("account snapshot contains duplicate session ident")

        foreign = next(
            (
                item.session
                for item in observations
                if item.session.uid != self.runtime.uid
            ),
            None,
        )

        if foreign is not None:
            raise AccountingError(
                f"session {foreign.ident} belongs to UID {foreign.uid}, "
                f"not {self.runtime.uid}"
            )

    def _save_if_due(self, *, force: bool = False) -> bool:

        if (
            not force and not self.runtime.state.pending and self._saved_once
            and self._unsaved_elapsed < self.config.save_interval
        ):
            return False

        self.state_saver.save(self.runtime.uid, self.runtime.state)
        self._mark_saved()
        return True

    def _mark_saved(self) -> None:
        self._saved_once = True
        self._unsaved_elapsed = 0
