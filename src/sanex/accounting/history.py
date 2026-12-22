"""Accounting shared by the persisted state of sessions and application runs."""

from abc import ABC, abstractmethod
from typing import Annotated, Self
from uuid import UUID

from pydantic import BaseModel, ConfigDict, Field, model_validator
from sanelib.protocol import Actor, ApplicationSnapshot, SessionSnapshot

from ..exceptions import AccountingError
from ..model.validation import NonNegativeInt


class RunHistory[Snapshot: SessionSnapshot | ApplicationSnapshot](BaseModel, ABC):
    """Persist one stable identity and only its continuous observation spans."""

    model_config = ConfigDict(extra="forbid", strict=True)
    run_ident: UUID
    revision: Annotated[int, Field(gt=0)] = 1
    started: NonNegativeInt
    observed_at: NonNegativeInt
    duration: NonNegativeInt = 0
    segments: list[tuple[NonNegativeInt, NonNegativeInt]] = Field(default_factory=list)
    interrupted: bool = False

    @model_validator(mode="after")
    def validate_history(self) -> Self:
        """Reject inconsistent saved counters before restoring an active run."""

        if any(end <= start for start, end in self.segments):
            raise ValueError("segments must have positive duration")

        if sum(end - start for start, end in self.segments) != self.duration:
            raise ValueError("segment durations must sum to duration")

        return self

    def advance(self, timestamp: int, elapsed: int, *, accounted_until: int | None = None) -> None:
        """Append or extend known usage; the calendar may jump at the end of this step."""
        end = timestamp if accounted_until is None else accounted_until
        start = end - elapsed

        if start < 0 or elapsed < 0:
            raise AccountingError("invalid accounting span")

        if elapsed:
            segments = self.segments
            boundary = segments[-1][1] if segments and not self.interrupted else self.observed_at

            # Clock and launch can start at different fractions of a second.
            # Carry that phase through this segment without changing the charge.
            if accounted_until is not None and boundary == start + 1:
                start, end = boundary, boundary + elapsed

            if not self.interrupted and segments and segments[-1][1] == start:
                segments[-1] = segments[-1][0], end

            else:
                segments.append((start, end))

            self.interrupted = False
            self.duration += elapsed

        if elapsed or self.observed_at != timestamp:
            self.observed_at = timestamp
            self.revision += 1

    def interrupt(self) -> None:
        """Prevent merging across a restart, sleep or clock correction."""
        self.interrupted = True

    def finish(self, timestamp: int, actor: Actor) -> Snapshot:
        """Return the final snapshot after the last accounted step."""
        self.revision += 1
        return self.build_snapshot(finished=timestamp, actor=actor)

    @abstractmethod
    def build_snapshot(self, *, finished: int | None = None, actor: Actor | None = None) -> Snapshot:
        """Freeze one complete history for persistence or synchronization."""
