"""Low-level AT-SPI discovery and top-level window actions."""

import logging
from asyncio import get_running_loop as current_loop
from asyncio import timeout as limit_time
from asyncio import wait_for as wait_for_timeout
from collections.abc import Callable
from contextlib import AbstractContextManager, nullcontext
from dataclasses import dataclass, field
from types import TracebackType
from typing import Self, TypeVar

from dbus_fast import Message
from dbus_fast.aio import MessageBus
from dbus_fast.auth import UID_NOT_SPECIFIED, AuthExternal

from ..exceptions import AtspiError
from ..model.window import (
    AtspiWindow,
    AtspiWindowReference,
    AtspiWindowSnapshot,
    WindowRole,
)
from ..utils.resources import close_async_resources
from .dbus import DBUS_OPERATION_ERRORS, SystemBus, disconnect_bus, property_value, raise_dbus_error

_SESSION_DESTINATION = "org.a11y.Bus"
_SESSION_PATH = "/org/a11y/bus"
_SESSION_INTERFACE = "org.a11y.Bus"
_REGISTRY_DESTINATION = "org.a11y.atspi.Registry"
_ROOT_PATH = "/org/a11y/atspi/accessible/root"
_ACCESSIBLE_INTERFACE = "org.a11y.atspi.Accessible"
_ACTION_INTERFACE = "org.a11y.atspi.Action"
_PROPERTIES_INTERFACE = "org.freedesktop.DBus.Properties"
_DBUS_DESTINATION = "org.freedesktop.DBus"
_DBUS_PATH = "/org/freedesktop/DBus"
_DBUS_INTERFACE = "org.freedesktop.DBus"
_WINDOW_ROLES = frozenset(WindowRole)
DBUS_CALL_TIMEOUT = 1.0
CONNECT_TIMEOUT = 1.0
# Leave time for reconnecting, X11 and IPC before the manager's five-second deadline.
SNAPSHOT_TIMEOUT = 3.0
_UNSUPPORTED_ACTION_ERRORS = frozenset(
    {
        "org.freedesktop.DBus.Error.UnknownInterface",
        "org.freedesktop.DBus.Error.UnknownMethod",
    }
)

ValueT = TypeVar("ValueT")

logger = logging.getLogger(__name__)

def create_session_bus() -> SystemBus:
    """Create an unconnected user session bus."""
    return MessageBus()

def create_addressed_bus(address: str) -> SystemBus:
    """Create an unconnected bus for an explicit address."""
    # A window agent changes EUID but keeps its real UID as root.
    return MessageBus(bus_address=address, auth=AuthExternal(uid=UID_NOT_SPECIFIED))

@dataclass(slots=True)
class AtspiClient:
    """Discover and act on windows through a user's accessibility bus."""

    session_bus_factory: Callable[[], SystemBus] = create_session_bus
    atspi_bus_factory: Callable[[str], SystemBus] = create_addressed_bus
    connection_scope: Callable[[], AbstractContextManager[None]] = nullcontext
    _bus: SystemBus | None = field(default=None, init=False, repr=False)

    async def __aenter__(self) -> Self:
        await self.connect()
        return self

    async def __aexit__(
        self,
        exception_type: type[BaseException] | None,
        exception: BaseException | None,
        traceback: TracebackType | None,
    ) -> None:
        await self.close()

    async def connect(self) -> None:
        """Discover and connect to the AT-SPI bus."""

        reconnecting = self._bus is not None

        if self._bus is not None and self._bus.connected:
            return

        if reconnecting:
            logger.warning("AT-SPI bus disconnected; reconnecting")
            await self.close()

        with self.connection_scope():
            discovery_bus = self.session_bus_factory()
            discovery_owned = True
            discovery_connected = False
            bus = None
            bus_connected = False

            try:

                async with limit_time(CONNECT_TIMEOUT):
                    await discovery_bus.connect()
                    discovery_connected = True
                    reply = await self._call(
                        discovery_bus,
                        Message(
                            destination=_SESSION_DESTINATION,
                            path=_SESSION_PATH,
                            interface=_SESSION_INTERFACE,
                            member="GetAddress",
                        ),
                    )
                    raise_dbus_error(reply)
                    address = self._single_value(reply.body, str, "GetAddress")
                    bus = self.atspi_bus_factory(address)
                    await bus.connect()
                    bus_connected = True
                    discovery_owned = False
                    await disconnect_bus(discovery_bus)

            except BaseException as error:
                operations = []

                if discovery_owned:
                    operations.append((
                        "disconnect discovery bus", lambda: disconnect_bus(discovery_bus, wait=discovery_connected),
                    ))

                if bus is not None:
                    operations.append(("disconnect accessibility bus", lambda: disconnect_bus(bus, wait=bus_connected)))

                await close_async_resources(*operations)

                if isinstance(error, DBUS_OPERATION_ERRORS):
                    raise AtspiError("connect", error) from error

                raise

            self._bus = bus

        if reconnecting:
            logger.info("AT-SPI connection restored")

    async def close(self) -> None:
        """Disconnect from the accessibility bus and wait for its release."""

        if self._bus is None:
            return

        bus = self._bus
        self._bus = None
        try:
            await disconnect_bus(bus)

        except DBUS_OPERATION_ERRORS as error:
            raise AtspiError("disconnect", error) from error

    async def read_windows(self) -> AtspiWindowSnapshot:
        """Return top-level windows and mark each inaccessible snapshot part."""
        bus = self._connected_bus()
        deadline = current_loop().time() + SNAPSHOT_TIMEOUT
        try:
            applications = await self._children(bus, _REGISTRY_DESTINATION, _ROOT_PATH, deadline)

        except DBUS_OPERATION_ERRORS as error:
            raise AtspiError("list applications", error) from error

        pids: dict[str, int] = {}
        windows: list[AtspiWindow] = []
        unavailable_buses: set[str] = set()
        unavailable_windows: set[tuple[str, str]] = set()

        for app_bus, app_path in applications:
            # Several frozen windows from one application must share the same budget.
            app_deadline = min(deadline, current_loop().time() + DBUS_CALL_TIMEOUT)
            try:
                children = await self._children(bus, app_bus, app_path, app_deadline)

            except DBUS_OPERATION_ERRORS as error:
                logger.debug("Unable to inspect AT-SPI application %s: %s", app_bus, error)
                unavailable_buses.add(app_bus)
                continue

            for window_bus, window_path in children:
                try:
                    window = await self._read_window(bus, window_bus, window_path, pids, app_deadline)

                except DBUS_OPERATION_ERRORS as error:
                    logger.debug(
                        "Unable to inspect AT-SPI object %s%s: %s",
                        window_bus,
                        window_path,
                        error,
                    )
                    unavailable_windows.add((window_bus, window_path))
                    continue

                if window is not None:
                    windows.append(window)

        return AtspiWindowSnapshot(
            windows=tuple(sorted(windows, key=lambda window: (window.bus, window.path))),
            unavailable_buses=tuple(sorted(unavailable_buses)),
            unavailable_windows=tuple(
                AtspiWindowReference(bus=window_bus, path=window_path)
                for window_bus, window_path in sorted(unavailable_windows)
            ),
        )

    async def close_window(self, window: AtspiWindow) -> bool:
        """Invoke a generic close action when the window exposes one."""
        bus = self._connected_bus()
        try:
            reply = await self._call(
                bus,
                Message(
                    destination=window.bus,
                    path=window.path,
                    interface=_ACTION_INTERFACE,
                    member="GetActions",
                )
            )

            if reply.error_name in _UNSUPPORTED_ACTION_ERRORS:
                return False

            raise_dbus_error(reply)
            actions = self._action_names(reply.body)
            action_index = next(
                (
                    index
                    for index, name in enumerate(actions)
                    if name.casefold() == "close" or name.casefold().endswith(".close")
                ),
                None,
            )

            if action_index is None:
                return False

            reply = await self._call(
                bus,
                Message(
                    destination=window.bus,
                    path=window.path,
                    interface=_ACTION_INTERFACE,
                    member="DoAction",
                    signature="i",
                    body=[action_index],
                )
            )
            raise_dbus_error(reply)

            if not self._single_value(reply.body, bool, "DoAction"):
                raise ValueError("DoAction rejected the close request")

            return True

        except DBUS_OPERATION_ERRORS as error:
            raise AtspiError(f"close window {window.bus}{window.path}", error) from error

    async def _read_window(
        self,
        bus: SystemBus,
        destination: str,
        path: str,
        pids: dict[str, int],
        deadline: float,
    ) -> AtspiWindow | None:
        reply = await self._call(
            bus,
            Message(
                destination=destination,
                path=path,
                interface=_ACCESSIBLE_INTERFACE,
                member="GetRole",
            ),
            deadline,
        )
        raise_dbus_error(reply)
        role_value = self._single_value(reply.body, int, "GetRole")
        try:
            role = WindowRole(role_value)

        except ValueError:
            return None

        if role not in _WINDOW_ROLES:
            return None

        reply = await self._call(
            bus,
            Message(
                destination=destination,
                path=path,
                interface=_PROPERTIES_INTERFACE,
                member="GetAll",
                signature="s",
                body=[_ACCESSIBLE_INTERFACE],
            ),
            deadline,
        )
        raise_dbus_error(reply)
        properties = self._single_value(reply.body, dict, "GetAll")
        title = property_value(properties, "Name", str)
        pid = pids.get(destination)

        if pid is None:
            pid = await self._process_id(bus, destination, deadline)
            pids[destination] = pid

        return AtspiWindow(bus=destination, path=path, pid=pid, title=title, role=role)

    async def _process_id(self, bus: SystemBus, destination: str, deadline: float) -> int:
        reply = await self._call(
            bus,
            Message(
                destination=_DBUS_DESTINATION,
                path=_DBUS_PATH,
                interface=_DBUS_INTERFACE,
                member="GetConnectionUnixProcessID",
                signature="s",
                body=[destination],
            ),
            deadline,
        )
        raise_dbus_error(reply)
        pid = self._single_value(reply.body, int, "GetConnectionUnixProcessID")

        if isinstance(pid, bool) or pid <= 0:
            raise ValueError("GetConnectionUnixProcessID returned an invalid PID")

        return pid

    async def _children(
        self,
        bus: SystemBus,
        destination: str,
        path: str,
        deadline: float,
    ) -> tuple[tuple[str, str], ...]:
        reply = await self._call(
            bus,
            Message(
                destination=destination,
                path=path,
                interface=_ACCESSIBLE_INTERFACE,
                member="GetChildren",
            ),
            deadline,
        )
        raise_dbus_error(reply)
        references = self._single_value(reply.body, list, "GetChildren")

        if not all(
            isinstance(reference, list | tuple)
            and len(reference) == 2
            and isinstance(reference[0], str)
            and reference[0]
            and isinstance(reference[1], str)
            and reference[1]
            for reference in references
        ):
            raise ValueError("GetChildren returned an invalid object reference")

        return tuple((reference[0], reference[1]) for reference in references)

    async def _call(self, bus: SystemBus, message: Message, deadline: float | None = None) -> Message:
        timeout = DBUS_CALL_TIMEOUT

        if deadline is not None:
            timeout = min(timeout, deadline - current_loop().time())

        if timeout <= 0:
            raise TimeoutError(f"{message.member}: snapshot deadline exceeded")

        try:
            return await wait_for_timeout(bus.call(message), timeout=timeout)

        except TimeoutError as error:
            raise TimeoutError(f"{message.member} timed out after {timeout:g} seconds") from error

    @staticmethod
    def _single_value(
        body: list[object],
        expected_type: type[ValueT],
        operation: str,
    ) -> ValueT:

        if len(body) != 1 or not isinstance(body[0], expected_type):
            raise ValueError(f"{operation} returned an invalid body")

        return body[0]

    @staticmethod
    def _action_names(body: list[object]) -> tuple[str, ...]:
        actions = AtspiClient._single_value(body, list, "GetActions")

        if not all(
            isinstance(action, list | tuple)
            and len(action) == 3
            and all(isinstance(value, str) for value in action)
            for action in actions
        ):
            raise ValueError("GetActions returned an invalid action")

        return tuple(action[0] for action in actions)

    def _connected_bus(self) -> SystemBus:

        if self._bus is None or not self._bus.connected:
            raise AtspiError("access", RuntimeError("client is not connected"))

        return self._bus
