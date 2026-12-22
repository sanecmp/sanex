"""Check the installer without contacting package sources or changing the host."""

import os
import pty
import subprocess
from pathlib import Path

import pytest

INSTALLER = Path(__file__).parents[2] / "install.sh"

@pytest.mark.parametrize("installed", [False, True])
def test_installer_delegates_to_uma(tmp_path: Path, installed: bool) -> None:
    app = tmp_path / "sanex"
    script = INSTALLER.read_text().replace("/opt/$app", f"{app}")

    if installed:
        app.mkdir()

    program = tmp_path / "uma"
    program.write_text("#!/bin/sh\nprintf \"%s\\n\" \"$@\"\n")
    program.chmod(0o700)
    master, terminal = pty.openpty()
    try:
        result = subprocess.run(
            ["sh", "-c", script, "install.sh", "--set", "update=false"],
            env={"PATH": f"{tmp_path}:/usr/bin"}, stdin=terminal, capture_output=True, text=True, check=True,
        )
    finally:
        os.close(terminal)
        os.close(master)

    target = "sanex" if installed else "pypi:sanecmp-sanex"
    assert result.stdout.splitlines() == ["up", target, "--set", "update=false"]

def test_installer_rejects_source_overrides() -> None:
    result = subprocess.run(["sh", INSTALLER, "--index-url", "https://example.org"], capture_output=True, text=True)

    assert result.returncode != 0
    assert "Expected --set" in result.stderr
