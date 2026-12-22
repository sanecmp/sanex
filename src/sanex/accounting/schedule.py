"""Selection of the currently applicable configured range."""

from collections.abc import Iterator
from dataclasses import dataclass, field
from datetime import date, datetime
from typing import Self
from zoneinfo import ZoneInfo

from sanelib.protocol import Config, Interval, Schedule

from ..exceptions import AccountingError
from .validation import require_nonnegative


@dataclass(frozen=True, slots=True)
class ActiveRange:
    """A configured range occurrence selected for one local moment."""

    occurrence_date: date
    interval: Interval

@dataclass(frozen=True, slots=True)
class ScheduleSpan:
    """Part of an observed step lying in one scheduled interval."""

    selected: ActiveRange
    started: int
    seconds: int

@dataclass(frozen=True, slots=True)
class ScheduleStep:
    """Calendar decision and quota spans shared by all policies for the same observation."""

    current: ActiveRange | None
    spans: tuple[ScheduleSpan, ...]

@dataclass(slots=True)
class ScheduleResolver:
    """Resolve Unix timestamps using the configured local timezone."""

    config: Config
    timezone: ZoneInfo
    _last_key: tuple[int, int, int, int] | None = field(default=None, init=False)
    _last_step: ScheduleStep | None = field(default=None, init=False)

    @classmethod
    def for_config(cls, config: Config) -> Self:
        """Create a resolver from a validated configuration snapshot."""
        return cls(config=config, timezone=ZoneInfo(config.timezone))

    def select_step(
        self, schedule: Schedule, timestamp: int, elapsed: int, accounted_until: int | None,
    ) -> ScheduleStep:
        """Resolve the current moment separately from elapsed time before a clock correction."""
        end = timestamp if accounted_until is None else accounted_until
        key = (schedule.ident, timestamp, elapsed, end)

        if self._last_key == key and self._last_step is not None:
            return self._last_step

        result = ScheduleStep(
            self.resolve(schedule, timestamp), tuple(self.split_elapsed(schedule, end - elapsed, end)),
        )
        self._last_key = key
        self._last_step = result
        return result

    def resolve(self, schedule: Schedule, timestamp: int) -> ActiveRange | None:
        """Return the applied half-open range containing the timestamp."""
        return self._resolve_local(schedule, self._get_local_datetime(timestamp))

    @staticmethod
    def _resolve_local(schedule: Schedule, local: datetime) -> ActiveRange | None:
        minute = local.hour * 60 + local.minute
        selected = next(
            (
                entry
                for entry in schedule.intervals
                if local.weekday() in entry.weekdays
                and entry.since <= minute < entry.till
            ),
            None,
        )

        if selected is None:
            return None

        return ActiveRange(occurrence_date=local.date(), interval=selected)

    def split_elapsed(self, schedule: Schedule, started: int, ended: int) -> Iterator[ScheduleSpan]:
        """Yield elapsed seconds per contiguous scheduled part of [started, ended)."""
        require_nonnegative(started, "accounting start")
        require_nonnegative(ended, "accounting end")

        if ended < started:
            raise AccountingError("accounting end precedes start")

        cursor = started
        previous = None
        elapsed = 0

        while cursor < ended:
            local = self._get_local_datetime(cursor)
            selected = self._resolve_local(schedule, local)
            minute = local.hour * 60 + local.minute

            if selected is not None:
                boundary = selected.interval.till

            else:
                boundary = min(
                    (
                        entry.since
                        for entry in schedule.intervals
                        if local.weekday() in entry.weekdays and entry.since > minute
                    ),
                    default=1_440,
                )

            stop = self._get_next_boundary(cursor, local, boundary - minute, ended)

            if previous is not None and previous != selected:
                yield ScheduleSpan(previous, cursor - elapsed, elapsed)
                elapsed = 0

            if selected is not None:
                elapsed += stop - cursor

            previous = selected
            cursor = stop

        if previous is not None:
            yield ScheduleSpan(previous, cursor - elapsed, elapsed)

    def _get_next_boundary(self, started: int, local: datetime, minutes: int, until: int | None = None) -> int:
        """Stop at a clock change if it can skip or repeat the next local boundary."""
        ended = started + minutes * 60 - local.second

        if until is not None:
            ended = min(ended, until)

        if ended - started == 1:
            return ended

        offset = local.utcoffset()
        last = ended - 1

        if self._get_local_datetime(last).utcoffset() == offset:
            return ended

        while last - started > 1:
            middle = (started + last) // 2

            if self._get_local_datetime(middle).utcoffset() == offset:
                started = middle

            else:
                last = middle

        return last

    def calculate_remaining(self, selected: ActiveRange, timestamp: int) -> int:
        """Return whole seconds until the selected range occurrence ends."""
        cursor = timestamp
        interval = selected.interval

        while (local := self._get_local_datetime(cursor)).date() == selected.occurrence_date:
            minute = local.hour * 60 + local.minute

            if not interval.since <= minute < interval.till:
                break

            cursor = self._get_next_boundary(cursor, local, interval.till - minute)

        return cursor - timestamp

    def _get_local_datetime(self, timestamp: int) -> datetime:

        if not isinstance(timestamp, int) or isinstance(timestamp, bool) or timestamp < 0:
            raise AccountingError("range timestamp is invalid")

        try:
            return datetime.fromtimestamp(timestamp, self.timezone)

        except (OverflowError, OSError, ValueError) as error:
            raise AccountingError(f"range timestamp is invalid: {error}") from error
