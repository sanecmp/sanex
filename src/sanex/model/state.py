"""Mutable per-account runtime state and JSON validation."""

from datetime import date
from typing import Annotated, Self
from uuid import UUID

from pydantic import BaseModel, ConfigDict, Field, model_validator
from sanelib.protocol import (
    ActivityRecord,
    Actor,
    ApplicationIdentity,
    ApplicationSnapshot,
    EnforcementFailureReason,
    ObservationSource,
    SessionSnapshot,
)

from ..accounting.history import RunHistory
from ..exceptions import RuntimeStateError
from .validation import (
    NonEmptyString,
    NonNegativeInt,
    decode_json_model,
    parse_json_model,
    require_unique,
)

PositiveInt = Annotated[int, Field(gt=0)]

class _RuntimeModel(BaseModel):
    model_config = ConfigDict(extra="forbid", strict=True)

class SessionRun(RunHistory[SessionSnapshot]):
    """Active statistical observation and enforcement state of a login session."""

    sess_ident: NonEmptyString
    reported: bool = True
    terminate_requested: NonNegativeInt | None
    break_duration: NonNegativeInt

    def build_snapshot(self, *, finished: int | None = None, actor: Actor | None = None) -> SessionSnapshot:
        """Freeze session metadata and the observed segments."""
        return SessionSnapshot(
            ident=self.run_ident, revision=self.revision, started=self.started, observed_at=self.observed_at,
            segments=tuple(self.segments), sess_ident=self.sess_ident, finished=finished, actor=actor,
        )

    @model_validator(mode="after")
    def validate_termination(self) -> Self:
        """Keep an unused break snapshot at zero until termination is requested."""

        if self.terminate_requested is None and self.break_duration != 0:
            raise ValueError("break_duration must be zero without terminate_requested")

        return self

class ProcessRun(RunHistory[ApplicationSnapshot]):
    """Active statistical observation of an application process group."""

    session_ident: UUID | None = None
    group_ident: NonEmptyString
    sess_ident: NonEmptyString | None = None
    observed_via: ObservationSource = ObservationSource.ATSPI
    prc_name: NonEmptyString
    exe: NonEmptyString
    application: ApplicationIdentity | None = None
    name_changed: bool = False
    reported: bool
    wnds: list[NonNegativeInt]

    @property
    def awaiting_observation(self) -> bool:
        """A restored, unreported process without usage still needs confirmation."""
        return self.interrupted and not self.reported and not self.segments

    def build_snapshot(self, *, finished: int | None = None, actor: Actor | None = None) -> ApplicationSnapshot:
        """Freeze application identity without exposing window or command-line data."""
        return ApplicationSnapshot(
            ident=self.run_ident, revision=self.revision, started=self.started, observed_at=self.observed_at,
            segments=tuple(self.segments), session_ident=self.session_ident, observed_via=self.observed_via,
            prc_name=self.prc_name, exe=self.exe, application=self.application, finished=finished, actor=actor,
        )

    @model_validator(mode="after")
    def validate_windows(self) -> Self:
        """Require each tracked window to occur only once."""
        require_unique(self.wnds, "window ident")

        if self.name_changed and (not self.reported or self.application is None):
            raise ValueError("pending application update requires a reported application")

        return self

class CloseAttempt(_RuntimeModel):
    """Durable request for one window and the already reported policy failures."""

    failure: EnforcementFailureReason | None = None
    reported_applications: list[NonNegativeInt] = Field(default_factory=list)

class WindowState(_RuntimeModel):
    """Currently observed top-level window."""

    ident: NonNegativeInt
    sess_ident: NonEmptyString
    bus: NonEmptyString
    path: NonEmptyString
    pid: PositiveInt
    prc_started: NonNegativeInt
    source: ObservationSource = ObservationSource.ATSPI
    close_attempt: CloseAttempt | None = None

class SessionUsage(_RuntimeModel):
    """Session quota consumption in one range occurrence."""

    # logind identifiers are meaningful only within one OS boot.
    ident: NonEmptyString | None
    started: NonNegativeInt
    spent: NonNegativeInt
    active: bool
    max_duration: NonNegativeInt | None
    break_duration: NonNegativeInt
    terminate_requested: NonNegativeInt | None

class AppUsage(_RuntimeModel):
    """Application launches and elapsed usage, independent of the window count."""

    ident: NonNegativeInt
    spent: NonNegativeInt
    launches: NonNegativeInt
    active: bool
    active_wnds: list[NonNegativeInt]
    windowless_reported: bool = Field(default=False, exclude_if=lambda reported: not reported)

    @model_validator(mode="after")
    def validate_activity(self) -> Self:
        """Only an active launch can have current windows; it need not have any."""
        require_unique(self.active_wnds, "active window ident")

        if self.active and not self.launches:
            raise ValueError("active application requires a launch")

        if not self.active and self.active_wnds:
            raise ValueError("inactive application cannot have active windows")

        return self

    def deactivate(self) -> None:
        """End this launch without resetting the interval's consumed allowance."""
        self.active = False
        self.active_wnds = []
        self.windowless_reported = False

class RangeOccurrence(_RuntimeModel):
    """Quota consumption for one local occurrence of a configured range."""

    range_ident: NonNegativeInt
    date: date
    sessions: list[SessionUsage]
    apps: list[AppUsage]

    @model_validator(mode="after")
    def validate_usage_identities(self) -> Self:
        """Keep each session and application counter unique in an occurrence."""

        if any(session.active and session.ident is None for session in self.sessions):
            raise ValueError("active session usage requires a session ident")

        require_unique((session.ident for session in self.sessions if session.ident is not None), "session ident")
        require_unique((app.ident for app in self.apps), "Application ident")
        return self

class RuntimeState(_RuntimeModel):
    """Complete mutable runtime state for one local account."""

    config_ident: NonNegativeInt
    boot_ident: NonEmptyString
    observed_at: NonNegativeInt | None = None
    wnd_seq: NonNegativeInt
    pending: list[ActivityRecord] = Field(default_factory=list, exclude=True)
    break_till: NonNegativeInt | None
    sess_runs: list[SessionRun]
    prc_runs: list[ProcessRun]
    wnds: list[WindowState]
    occurrences: list[RangeOccurrence]

    @model_validator(mode="after")
    def validate_identities_and_sequences(self) -> Self:
        """Validate unique identities and monotonic sequence watermarks."""
        require_unique((run.sess_ident for run in self.sess_runs), "active session ident")
        run_idents = [run.run_ident for run in self.sess_runs]
        run_idents.extend(run.run_ident for run in self.prc_runs)
        require_unique(run_idents, "run ident")
        require_unique((window.ident for window in self.wnds), "window ident")
        require_unique(
            ((occurrence.range_ident, occurrence.date) for occurrence in self.occurrences),
            "range occurrence",
        )

        if self.wnds and self.wnd_seq < max(window.ident for window in self.wnds):
            raise ValueError("wnd_seq is lower than an active window ident")

        return self

def parse_runtime_state(data: str | bytes | bytearray) -> RuntimeState:
    """Decode and validate a complete JSON runtime state."""
    return parse_json_model(RuntimeState, data, RuntimeStateError)

def decode_runtime_state(value: object) -> RuntimeState:
    """Validate a JSON-compatible Python value as runtime state."""
    return decode_json_model(RuntimeState, value, RuntimeStateError)
