"""Application-rule matching and per-occurrence quota accounting."""

import logging
from collections.abc import Iterable
from dataclasses import dataclass, field

import regex
from sanelib.protocol import AppLimit, Config, DetectionRule, MatchType

from ..exceptions import AccountingError
from ..model.state import AppUsage, RangeOccurrence
from .validation import require_nonnegative

_REGEX_MATCH_TIMEOUT = 0.005
logger = logging.getLogger(__name__)

@dataclass(frozen=True, slots=True)
class AppRuleMatcher:
    """Prepared matcher for one immutable application rule."""

    rule: DetectionRule
    _prc_name_regex: regex.Pattern[str] | None = field(init=False, repr=False)
    _exe_regex: regex.Pattern[str] | None = field(init=False, repr=False)
    _wnd_title_regex: regex.Pattern[str] | None = field(init=False, repr=False)
    _timed_out_conditions: set[str] = field(
        default_factory=set,
        init=False,
        repr=False,
        compare=False,
    )

    def __post_init__(self) -> None:
        rule = self.rule
        object.__setattr__(
            self,
            "_prc_name_regex",
            _compile_regex(rule.prc_name, rule.prc_name_match),
        )
        object.__setattr__(
            self,
            "_exe_regex",
            _compile_regex(rule.exe, rule.exe_match),
        )
        object.__setattr__(
            self,
            "_wnd_title_regex",
            _compile_regex(rule.wnd_title, rule.wnd_title_match),
        )

    def matches(self, prc_name: str, exe: str, wnd_title: str | None, app_id: str | None = None) -> bool:
        """Match a process and its optional window against all configured conditions."""
        rule = self.rule

        if rule.app_id is not None and rule.app_id != app_id:
            return False

        return (
            self._matches_condition(
                "prc_name",
                prc_name,
                rule.prc_name,
                rule.prc_name_match,
                self._prc_name_regex,
            )
            and self._matches_condition(
                "exe",
                exe,
                rule.exe,
                rule.exe_match,
                self._exe_regex,
            )
            and self._matches_condition(
                "wnd_title",
                wnd_title,
                rule.wnd_title,
                rule.wnd_title_match,
                self._wnd_title_regex,
            )
        )

    def _matches_condition(
        self,
        name: str,
        actual: str | None,
        expected: str | None,
        match_type: MatchType | None,
        pattern: regex.Pattern[str] | None,
    ) -> bool:
        timed_out = self._timed_out_conditions

        if actual is None:
            return expected is None

        if name in timed_out:
            return False

        try:
            return _matches(actual, expected, match_type, pattern)

        except TimeoutError:
            timed_out.add(name)
            logger.warning(
                "Application condition %s timed out and was disabled",
                name,
            )
            return False

type ApplicationIndex = dict[int, tuple[AppRuleMatcher, ...]]

def build_application_index(config: Config) -> ApplicationIndex:
    """Compile each alternative once for both process discovery and window accounting."""
    return {
        app.ident: tuple(AppRuleMatcher(rule) for rule in app.detections)
        for app in config.applications
    }

def _compile_regex(
    expected: str | None,
    match_type: MatchType | None,
) -> regex.Pattern[str] | None:

    if expected is not None and match_type is MatchType.REGEX:
        return regex.compile(expected)

    return None

def _matches(
    actual: str,
    expected: str | None,
    match_type: MatchType | None,
    pattern: regex.Pattern[str] | None,
) -> bool:

    if expected is None:
        return True

    if match_type is MatchType.EXACT:
        return actual == expected

    if match_type is MatchType.CONTAINS:
        return expected in actual

    if match_type is MatchType.REGEX:
        assert pattern is not None
        return pattern.search(actual, timeout=_REGEX_MATCH_TIMEOUT) is not None

    return False

@dataclass(frozen=True, slots=True)
class AppCheck:
    """Application usage and windows blocked by each quota."""

    usage: AppUsage | None
    exhausted: bool = False
    launch_blocked: tuple[int, ...] = ()
    time_blocked: tuple[int, ...] = ()

    @property
    def allowed(self) -> bool:
        """Whether the application is within both limits, even when windowless."""
        return not self.exhausted

    @property
    def blocked_wnds(self) -> tuple[int, ...]:
        """Return each blocked window once in stable order."""
        return tuple(dict.fromkeys((*self.launch_blocked, *self.time_blocked)))

@dataclass(frozen=True, slots=True)
class AppQuota:
    """Application quota bound to one configured range occurrence."""

    occurrence: RangeOccurrence
    rule: AppLimit

    @property
    def usage(self) -> AppUsage | None:
        """Return previously recorded usage for this rule, if any."""
        return next(
            (entry for entry in self.occurrence.apps if entry.ident == self.rule.application),
            None,
        )

    def reconcile(self, matching_wnds: Iterable[int], *, process_active: bool = False) -> AppCheck:
        """Charge one launch on a transition from absent to observed by any source."""

        if not isinstance(process_active, bool):
            raise AccountingError("application activity flag is invalid")

        observed = tuple(matching_wnds)

        if any(
            not isinstance(ident, int) or isinstance(ident, bool) or ident < 0
            for ident in observed
        ):
            raise AccountingError("matching window ident is invalid")

        active = process_active or bool(observed)
        usage = self.usage

        if usage is None:

            if not active:
                return AppCheck(usage=None)

            usage = AppUsage(
                ident=self.rule.application,
                spent=0,
                launches=0,
                active=False,
                active_wnds=[],
            )
            self.occurrence.apps.append(usage)

        if active and not usage.active:
            usage.launches += 1

        if active:
            usage.active = True
            usage.active_wnds = sorted(set(observed))

        else:
            usage.deactivate()

        return _check_app_limits(usage, self.rule)

    def spend(self, seconds: int) -> AppCheck:
        """Spend active time once, regardless of the active window count."""
        require_nonnegative(seconds, "application elapsed time")
        usage = self.usage

        if usage is None:
            return AppCheck(usage=None)

        if usage.active:
            usage.spent += seconds

        return _check_app_limits(usage, self.rule)

def _check_app_limits(usage: AppUsage, rule: AppLimit) -> AppCheck:

    over_launches = rule.max_launches is not None and usage.launches > rule.max_launches
    out_of_time = rule.max_time is not None and usage.spent >= rule.max_time
    windows = tuple(usage.active_wnds)
    return AppCheck(
        usage=usage,
        exhausted=over_launches or out_of_time,
        launch_blocked=windows if over_launches else (),
        time_blocked=windows if out_of_time else (),
    )
