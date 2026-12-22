"""Unified per-account application quota evaluation."""

from dataclasses import dataclass, field

from sanelib.protocol import Account, AppLimit

from ..exceptions import AccountingError
from ..model.state import RangeOccurrence
from ..platform.process import ProcessWindowGroup
from .app import ApplicationIndex, AppQuota, AppRuleMatcher, build_application_index
from .process import ResolvedWindow
from .runtime import AccountRuntime
from .schedule import ActiveRange, ScheduleResolver, ScheduleSpan
from .validation import require_nonnegative


@dataclass(frozen=True, slots=True)
class BlockedWindow:
    """One concrete window blocked by one or more application limits."""

    window: ResolvedWindow
    application_idents: tuple[int, ...]

@dataclass(frozen=True, slots=True)
class AppPolicyDecision:
    """Concrete windows to close and exhausted quotas with no reachable window."""

    blocked: tuple[BlockedWindow, ...] = ()
    windowless_over_limit: tuple[int, ...] = ()

@dataclass(frozen=True, slots=True)
class _Observation:
    """Keep the previous sample in memory for steps crossing a schedule boundary."""

    windows: tuple[ResolvedWindow, ...] = ()
    processes: tuple[ProcessWindowGroup, ...] = ()

    def matching_windows(self, matchers: tuple[AppRuleMatcher, ...]) -> list[int]:
        return [
            window.state.ident
            for window in self.windows
            if any(
                matcher.matches(
                    window.process.prc_name, window.process.exe, window.observed.title,
                    window.application.ident if window.application else None,
                )
                for matcher in matchers
            )
        ]

    def has_process(self, matchers: tuple[AppRuleMatcher, ...]) -> bool:
        return any(
            matcher.matches(
                group.process.prc_name,
                group.process.exe,
                None,
                group.application.ident if group.application else None,
            )
            for group in self.processes
            for matcher in matchers
        )

@dataclass(slots=True)
class AppPolicyEvaluator:
    """Evaluate application policy using one configuration-bound resolver."""

    runtime: AccountRuntime
    resolver: ScheduleResolver
    _previous: _Observation = field(default_factory=_Observation, init=False, repr=False)
    _previous_occurrence: RangeOccurrence | None = field(default=None, init=False, repr=False)
    matchers: ApplicationIndex = field(default_factory=dict)

    def __post_init__(self) -> None:

        if not self.matchers:
            self.matchers = build_application_index(self.resolver.config)

    def evaluate(
        self,
        account: Account,
        windows: tuple[ResolvedWindow, ...],
        unavailable_wnds: tuple[int, ...],
        timestamp: int,
        elapsed: int,
        *,
        processes: tuple[ProcessWindowGroup, ...] = (),
        accounted_until: int | None = None,
    ) -> AppPolicyDecision:
        """Update current AppUsage values and return concrete blocked windows."""
        require_nonnegative(elapsed, "application policy elapsed time")
        by_ident = {window.state.ident: window for window in windows}

        if len(by_ident) != len(windows):
            raise AccountingError("application snapshot contains duplicate window ident")

        unavailable = frozenset(unavailable_wnds)

        if len(unavailable) != len(unavailable_wnds) or any(
            not isinstance(ident, int) or isinstance(ident, bool) or ident < 0
            for ident in unavailable
        ):
            raise AccountingError("unavailable window ident is invalid")

        if unavailable & by_ident.keys():
            raise AccountingError("window cannot be both observed and unavailable")

        if not account.apply:
            self.runtime.clear_active_windows()
            self._previous = _Observation()
            self._previous_occurrence = None
            return AppPolicyDecision()

        schedule = self.resolver.config.get_schedule(account)

        if schedule is None:
            raise AccountingError("restricted account has no schedule")

        step = self.resolver.select_step(schedule, timestamp, elapsed, accounted_until)
        self._charge_elapsed(step.spans)
        context = self._quota_context(step.current)
        # A failed read is not a close. Retain the last evidence across interval
        # boundaries, but only address windows in the current readable snapshot.
        retained = tuple(window for window in self._previous.windows if window.state.ident in unavailable)
        self._previous = observation = _Observation(windows + retained, processes)
        self._previous_occurrence = context[0] if context is not None else None

        if context is None:
            return AppPolicyDecision()

        occurrence, rules = context

        blocked_applications: dict[int, set[int]] = {}
        windowless_over_limit = []

        for rule in rules:
            quota = AppQuota(occurrence, rule)
            matchers = self.matchers[rule.application]
            matching = observation.matching_windows(matchers)
            reachable = any(ident in by_ident for ident in matching)
            usage = quota.usage

            if usage is not None:
                matching.extend(
                    wnd_ident
                    for wnd_ident in usage.active_wnds
                    if wnd_ident in unavailable and wnd_ident not in matching
                )

            check = quota.reconcile(matching, process_active=observation.has_process(matchers))

            if not reachable and check.exhausted and check.usage is not None and check.usage.active:
                windowless_over_limit.append(rule.application)

            elif check.usage is not None:
                check.usage.windowless_reported = False

            for wnd_ident in check.blocked_wnds:

                if wnd_ident in by_ident:
                    blocked_applications.setdefault(wnd_ident, set()).add(rule.application)

        return AppPolicyDecision(
            windowless_over_limit=tuple(windowless_over_limit),
            blocked=tuple(
                BlockedWindow(
                    window=by_ident[wnd_ident],
                    application_idents=tuple(sorted(application_idents)),
                )
                for wnd_ident, application_idents in sorted(blocked_applications.items())
            )
        )

    def _charge_elapsed(self, spans: tuple[ScheduleSpan, ...]) -> None:

        # Elapsed time belongs to the last sample, not the process that just appeared.
        for span in spans:
            occurrence = self.runtime.ensure_occurrence(span.selected)

            for rule in span.selected.interval.apps:
                quota = AppQuota(occurrence, rule)

                if occurrence is not self._previous_occurrence and (self._previous.windows or self._previous.processes):
                    matchers = self.matchers[rule.application]
                    quota.reconcile(
                        self._previous.matching_windows(matchers),
                        process_active=self._previous.has_process(matchers),
                    )

                quota.spend(span.seconds)

    def _quota_context(
        self, selected: ActiveRange | None,
    ) -> tuple[RangeOccurrence, tuple[AppLimit, ...]] | None:

        if selected is None:
            self.runtime.clear_active_windows()
            return None

        occurrence = self.runtime.ensure_occurrence(selected)

        for other in self.runtime.state.occurrences:

            if other is not occurrence:

                for usage in other.apps:
                    usage.deactivate()

        rules = selected.interval.apps
        configured = {rule.application for rule in rules}

        for usage in occurrence.apps:

            if usage.ident not in configured:
                usage.deactivate()

        return occurrence, rules
