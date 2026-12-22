"""Shared fixtures for sanex tests."""

import asyncio
import json
import os
from collections.abc import Awaitable, Callable
from pathlib import Path
from types import SimpleNamespace
from typing import Any

import pytest

from tests.sanex.resource_fakes import MemoryWriter

from sanex.indicator import server as server_module
from sanex.model.process import ProcessIdentity
from sanex.platform.process import ProcessReader

@pytest.fixture
def datafix_dir() -> Path:
    """Share the same sample files across all Sanex test modules."""
    return Path(__file__).parents[1] / "datafixtures"

@pytest.fixture
def config_payload(datafix_read: Callable[[str], str]) -> dict[str, Any]:
    """Load one complete valid configuration payload."""
    return json.loads(datafix_read("config.json"))

@pytest.fixture
def runtime_payload(datafix_read: Callable[[str], str]) -> dict[str, Any]:
    """Load one complete valid runtime-state payload."""
    return json.loads(datafix_read("runtime.json"))

@pytest.fixture
def account_discovery_payload(datafix_read: Callable[[str], str]) -> dict[str, Any]:
    """Load AccountsService and NSS discovery samples."""
    return json.loads(datafix_read("accounts.json"))

@pytest.fixture
def session_payload(datafix_read: Callable[[str], str]) -> list[dict[str, Any]]:
    """Load representative systemd-logind session records."""
    return json.loads(datafix_read("sessions.json"))

@pytest.fixture
def atspi_payload(datafix_read: Callable[[str], str]) -> dict[str, Any]:
    """Load representative AT-SPI object references and windows."""
    return json.loads(datafix_read("atspi.json"))

@pytest.fixture
def process_payload(datafix_read: Callable[[str], str]) -> dict[str, Any]:
    """Load representative procfs process identity fields."""
    return json.loads(datafix_read("process.json"))

@pytest.fixture
def sync_payload(datafix_read: Callable[[str], str]) -> dict[str, Any]:
    """Load representative synchronization protocol messages."""
    return json.loads(datafix_read("sync.json"))

@pytest.fixture
def stream_pair() -> Callable[[], tuple[asyncio.StreamReader, MemoryWriter, asyncio.StreamReader, MemoryWriter]]:
    """Create connected in-memory stream boundaries for the real channel protocol."""
    def create() -> tuple[asyncio.StreamReader, MemoryWriter, asyncio.StreamReader, MemoryWriter]:
        root_reader = asyncio.StreamReader()
        agent_reader = asyncio.StreamReader()
        return root_reader, MemoryWriter(agent_reader), agent_reader, MemoryWriter(root_reader)

    return create

@pytest.fixture
def protected_ancestors(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    """Represent trusted OS metadata without depending on host UID remapping."""
    original_stat = Path.stat
    ancestors = set(tmp_path.parents)

    def metadata(path: Path, *args: object, **kwargs: object) -> os.stat_result:
        result = original_stat(path, *args, **kwargs)

        if path in ancestors:
            values = list(result)
            values[4] = 0
            values[0] &= ~0o022
            return os.stat_result(values)

        return result

    monkeypatch.setattr(Path, "stat", metadata)

@pytest.fixture
def unix_listener(monkeypatch: pytest.MonkeyPatch) -> SimpleNamespace:
    """Expose real server handlers through a fake listener, not a Unix socket."""

    listener = SimpleNamespace(handler=None, closed=False, waited=False, permissions=[])

    def close() -> None:
        listener.closed = True

    async def wait_closed() -> None:
        listener.waited = True

    async def start(handler: Callable[..., Awaitable[None]], **kwargs: object) -> SimpleNamespace:
        listener.handler = handler
        return SimpleNamespace(close=close, wait_closed=wait_closed)

    monkeypatch.setattr(server_module.asyncio, "start_unix_server", start)
    monkeypatch.setattr(server_module, "os", SimpleNamespace(chmod=lambda path, mode: listener.permissions.append((path, mode))))
    return listener

@pytest.fixture
def process_create(tmp_path: Path) -> Callable[..., ProcessIdentity]:
    def create(
        pid: int = 100, parent_pid: int = 1, exe: str = "/usr/bin/example", name: str = "example",
        uid: int = 1001, started: int | None = None, environment: dict[str, str] | None = None,
        arguments: tuple[str, ...] = (), flatpak_id: str | None = None,
    ) -> ProcessIdentity:
        directory = tmp_path / f"{pid}"
        directory.mkdir(exist_ok=True)
        ticks = pid if started is None else started
        fields = ["S", f"{parent_pid}", *("0" for _ in range(17)), f"{ticks}"]
        (directory / "stat").write_text(f"{pid} ({name}) {" ".join(fields)}\n")
        (directory / "status").write_text(f"Uid:\t{uid}\t{uid}\t{uid}\t{uid}\n")
        (directory / "comm").write_text(f"{name}\n")
        (directory / "cgroup").write_text("0::/synthetic/shared-desktop.service\n")
        executable = directory / "exe"
        executable.unlink(missing_ok=True)
        executable.symlink_to(exe)
        (directory / "environ").write_bytes(b"\0".join(f"{key}={value}".encode() for key, value in (environment or {}).items()))
        (directory / "cmdline").write_bytes(b"\0".join(argument.encode() for argument in arguments))

        if flatpak_id is not None:
            root = directory / "root"
            root.mkdir(exist_ok=True)
            (root / ".flatpak-info").write_text(f"[Application]\nname={flatpak_id}\n")

        process = ProcessReader(tmp_path).read(pid)
        assert process is not None
        return process

    return create
