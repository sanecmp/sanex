"""User-visible state derived from session accounting data."""

from dataclasses import dataclass

from sanelib.protocol import Account

from ..accounting.runtime import AccountRuntime
from ..accounting.schedule import ScheduleResolver
from ..accounting.session import SessionQuota
from ..model.indicator import IndicatorStatus
from ..model.state import RangeOccurrence


@dataclass(frozen=True, slots=True)
class IndicatorStatusBuilder:
    """Build indicator state for one account runtime and configuration."""

    runtime: AccountRuntime
    resolver: ScheduleResolver

    def build(self, account: Account, sess_ident: str, timestamp: int) -> IndicatorStatus:
        """Return the effective current-session allowance and future break."""

        if not account.apply:
            return IndicatorStatus(remaining=None, break_duration=0)

        limits = self.resolver.config.get_schedule(account)

        if limits is None or self.runtime.break_remaining(timestamp):
            return IndicatorStatus(remaining=0, break_duration=0)

        selected = self.resolver.resolve(limits, timestamp)

        if selected is None:
            return IndicatorStatus(remaining=0, break_duration=0)

        remaining = self.resolver.calculate_remaining(selected, timestamp)
        rule = selected.interval

        occurrence = self.runtime.find_occurrence(rule.ident, selected.occurrence_date) or RangeOccurrence(
            range_ident=rule.ident, date=selected.occurrence_date, sessions=[], apps=[],
        )
        check = SessionQuota(occurrence, rule).check(sess_ident)

        if not check.allowed:
            return IndicatorStatus(remaining=0, break_duration=rule.break_duration)

        usage = check.usage
        max_duration = rule.max_duration

        if max_duration is not None:
            spent = usage.spent if usage is not None else 0
            remaining = min(remaining, max(0, max_duration - spent))

        return IndicatorStatus(
            remaining=remaining,
            break_duration=rule.break_duration,
        )
