"""One monotonic accounting timeline with calendar anchors for reporting."""

import time
from collections.abc import Callable
from dataclasses import dataclass, field

from ..exceptions import AccountingError
from .validation import require_nonnegative

_SECOND = 1_000_000_000
# Compare clock offsets in nanoseconds, not independently truncated Unix seconds.
# Allow for platform clock resolution in addition to the measured read window.
_OFFSET_TOLERANCE = 10_000_000

def _read_boottime() -> int:
    return time.clock_gettime_ns(time.CLOCK_BOOTTIME)

@dataclass(frozen=True, slots=True)
class AccountingStep:
    """One observation shared by every account; a break follows the counted span."""

    timestamp: int
    started: int
    ended: int
    interrupted: bool = False

    def __post_init__(self) -> None:
        require_nonnegative(self.timestamp, "calendar timestamp")
        require_nonnegative(self.started, "accounting start")
        require_nonnegative(self.ended, "accounting end")

        if self.ended < self.started:
            raise AccountingError("accounting end precedes start")

    @property
    def elapsed(self) -> int:
        """Whole active seconds charged both to usage and applicable quotas."""
        return self.ended - self.started

@dataclass(frozen=True, slots=True)
class _Reading:
    monotonic: int
    wall: int
    boottime: int
    uncertainty: int

    def differs_from(self, anchor: "_Reading", *, boot: bool) -> bool:
        current = self.boottime if boot else self.wall
        previous = anchor.boottime if boot else anchor.wall
        discrepancy = (current - previous) - (self.monotonic - anchor.monotonic)
        return abs(discrepancy) > self.uncertainty + anchor.uncertainty + _OFFSET_TOLERANCE

@dataclass(slots=True)
class ActiveTimeClock:
    """Anchor a continuous monotonic counter to one Unix second per observation period."""

    now: Callable[[], int] = time.monotonic_ns
    wall: Callable[[], int] = time.time_ns
    boottime: Callable[[], int] = _read_boottime
    _anchor: _Reading = field(init=False, repr=False)
    _last: int = field(init=False, default=0, repr=False)
    _boundary: int = field(init=False, repr=False)
    _remainder: int = field(default=0, init=False, repr=False)
    _sleeping: bool = field(default=False, init=False, repr=False)

    def __post_init__(self) -> None:
        self._anchor = self._read()
        self._last = self._anchor.monotonic
        self._boundary = self._anchor.wall // _SECOND

    @property
    def sleeping(self) -> bool:
        """Whether the system is currently suspending observation."""
        return self._sleeping

    def sample(self) -> AccountingStep:
        """Measure active time and retain the fractional remainder between observations."""
        reading = self._read()
        timestamp = reading.wall // _SECOND
        started = self._boundary
        elapsed = reading.monotonic - self._last
        self._last = reading.monotonic

        if self._sleeping or reading.differs_from(self._anchor, boot=True):
            # Without a sleep notification the pre/post-sleep split is unknown.
            self._anchor = reading
            self._boundary = timestamp
            return AccountingStep(timestamp, timestamp, timestamp, interrupted=True)

        seconds, self._remainder = divmod(elapsed + self._remainder, _SECOND)
        ended = started + seconds
        interrupted = reading.differs_from(self._anchor, boot=False)

        if interrupted:
            self._anchor = reading

        self._boundary = timestamp if interrupted else ended
        return AccountingStep(timestamp, started, ended, interrupted)

    def set_sleeping(self, *, sleeping: bool) -> AccountingStep:
        """Capture a transition before waiting for the account lock."""
        step = self.sample()
        self._sleeping = sleeping
        return AccountingStep(step.timestamp, step.started, step.ended, interrupted=True)

    def _read(self) -> _Reading:
        before = self.now()
        wall = self.wall()
        boottime = self.boottime()
        after = self.now()
        require_nonnegative(before, "monotonic clock")
        require_nonnegative(after, "monotonic clock")
        require_nonnegative(wall, "calendar clock")
        require_nonnegative(boottime, "boot clock")

        if before < self._last or after < before:
            raise AccountingError("monotonic clock moved backwards")

        return _Reading((before + after) // 2, wall, boottime, (after - before + 1) // 2)
