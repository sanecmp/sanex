"""Discover selected applications periodically and check known launches every walk."""

import logging
import time
from collections.abc import Callable
from dataclasses import dataclass, field
from pathlib import PurePosixPath

from ..accounting.app import AppRuleMatcher
from ..applications import ApplicationResolver
from ..applications.common import ApplicationContext, ApplicationMatch
from ..applications.steam import identify_steam, is_steam_game, refresh_steam_clients
from ..exceptions import ProcessError
from ..model.process import ProcessIdentity

logger = logging.getLogger(__name__)
SEARCH_SECONDS = 5

@dataclass(slots=True)
class _Session:
    clients: tuple[ProcessIdentity, ...] = ()
    known: dict[int, ApplicationMatch] = field(default_factory=dict)
    next_search: float = 0

@dataclass(slots=True)
class ProcessObserver:
    """Share one PID enumeration between all accounts participating in a supervisor walk."""

    list_pids: Callable[[], tuple[int, ...]]
    applications: ApplicationResolver | None = None
    rules_by_uid: dict[int, tuple[AppRuleMatcher, ...]] = field(default_factory=dict)
    clock: Callable[[], float] = time.monotonic
    _sessions: dict[int, dict[str, _Session]] = field(default_factory=dict, init=False)
    _shared: bool = field(default=False, init=False)
    _pids: tuple[int, ...] | None = field(default=None, init=False)

    def begin_walk(self) -> None:
        """Invalidate the shared snapshot before processing the first account."""
        self._shared = True
        self._pids = None

    def retain_sessions(self, uid: int, sess_idents: frozenset[str]) -> None:
        """Forget ended sessions and track ambiguity even before their first observation."""

        if not sess_idents:
            self._sessions.pop(uid, None)
            return

        sessions = self._sessions.setdefault(uid, {})

        for ident in sessions.keys() - sess_idents:
            del sessions[ident]

        for ident in sess_idents - sessions.keys():
            sessions[ident] = _Session()

    def _list_candidates(self) -> tuple[int, ...]:

        if self._shared and self._pids is not None:
            return self._pids

        try:
            candidates = self.list_pids()

        except ProcessError:
            logger.warning("Cannot list processes; checking known launches only")
            candidates = ()

        if self._shared:
            self._pids = candidates

        return candidates

    def observe(
        self, uid: int, sess_ident: str, context: ApplicationContext, matches: tuple[ApplicationMatch, ...],
    ) -> tuple[ApplicationMatch, ...]:
        """Combine visible launch roots, known processes and occasional discovery."""
        sessions = self._sessions.setdefault(uid, {})
        session = sessions.setdefault(sess_ident, _Session())
        matchers = self.rules_by_uid.get(uid, ())
        previous_clients = session.clients
        session.clients = refresh_steam_clients(uid, previous_clients, matches, context)
        visible = {match.process.pid for match in matches}
        discovered = set()

        if matchers or session.clients:
            # A window can vanish before the next search; remember its root immediately.
            discovered.update(visible)
            now = self.clock()

            if now >= session.next_search or (session.clients and not previous_clients):
                discovered.update(self._list_candidates())
                session.next_search = now + SEARCH_SECONDS

        current = {}

        for pid in sorted(session.known.keys() | discovered):
            previous = session.known.get(pid)
            try:
                process = context.read_process(pid)

            except ProcessError:

                if previous is not None:
                    current[pid] = previous

                continue

            if process is None or process.uid != uid or process.pid != pid:
                continue

            if previous is not None and process.started != previous.process.started:
                # PID reuse alone is not evidence that the new process belongs to this launch.

                if pid not in discovered:
                    continue

                previous = None

            game = bool(session.clients) or (previous is not None and is_steam_game(previous))
            match = self._identify(process, context, sess_ident, matchers, game=game, unique=len(sessions) == 1)

            if match is not None:
                current[match.process.pid] = match

            elif previous is not None and previous.process.exe == process.exe and process in context.unavailable:
                current[pid] = previous

        session.known = current
        # A visible root is already grouped by the window resolver, possibly with a richer identity.
        return tuple(match for pid, match in current.items() if pid not in visible)

    def _identify(
        self, process: ProcessIdentity, context: ApplicationContext, sess_ident: str,
        matchers: tuple[AppRuleMatcher, ...],
        *, game: bool, unique: bool,
    ) -> ApplicationMatch | None:
        environment = context.read_environment(process)
        session = environment.get("XDG_SESSION_ID")

        if session and session != sess_ident:
            return None

        if not session and not (game and unique):
            return None

        if PurePosixPath(process.exe).name == "xdg-dbus-proxy":
            return None

        if not matchers or self.applications is None:
            match = identify_steam(process, context)

        else:
            match = self.applications.resolve(process, context)

        if match is None:
            return None

        root = match.process
        environment = context.read_environment(root)
        root_session = environment.get("XDG_SESSION_ID")

        if game and is_steam_game(match) and (root_session == sess_ident or (not root_session and unique)):
            return match

        if not matchers or session != sess_ident or root_session != sess_ident:
            return None

        # A launcher hint without its matching launch PID may be inherited by a helper.

        if match.app_id and match.app_id.startswith("desktop:") and (
            environment.get("GIO_LAUNCHED_DESKTOP_FILE_PID") != f"{root.pid}"
            or not environment.get("GIO_LAUNCHED_DESKTOP_FILE", "").endswith(".desktop")
        ):
            match = ApplicationMatch(root)

        if any(matcher.matches(root.prc_name, root.exe, None, match.app_id) for matcher in matchers):
            return match

        return None
