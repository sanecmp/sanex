"""Synthetic procfs entries: never inspect the test runner's real processes."""

from collections.abc import Callable
from pathlib import Path

import pytest

from sanex.applications.desktop import DesktopCatalog
from sanex.model.window import AtspiWindow, WindowRole
from sanex.platform.process import ProcessReader, WindowProcessResolver
from sanex.service.applications import create_application_resolver


@pytest.fixture
def window_create() -> Callable[..., AtspiWindow]:
    def create(pid: int = 100, number: int = 1) -> AtspiWindow:
        return AtspiWindow(
            bus=f":1.{pid}", path=f"/window/{number}", pid=pid, title="Synthetic window", role=WindowRole.FRAME,
        )

    return create

@pytest.fixture
def resolver(tmp_path: Path) -> WindowProcessResolver:
    return WindowProcessResolver(
        ProcessReader(tmp_path),
        applications=create_application_resolver(tmp_path, catalog=DesktopCatalog(directories=())),
    )
