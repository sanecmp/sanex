"""Discover configured applications in a synthetic session without windows."""

from collections.abc import Callable
from dataclasses import replace
from pathlib import Path
from typing import Any
from unittest.mock import Mock

import pytest
from sanelib.protocol import DetectionRule, MatchType, ObservationSource, decode_config

from sanex.accounting.app import AppRuleMatcher
from sanex.model.process import ProcessIdentity
from sanex.platform.process import ProcessReader, WindowProcessResolver
from sanex.service.applications import get_process_rules
from sanex.service.process_observation import ProcessObserver

SESSION = {"XDG_SESSION_ID": "3"}
DESKTOP = {"GIO_LAUNCHED_DESKTOP_FILE": "/apps/org.example.Game.desktop"}

def _observe_rule(
    resolver: WindowProcessResolver, scan: Callable[[], tuple[int, ...]], **conditions: object,
) -> WindowProcessResolver:
    rule = AppRuleMatcher(DetectionRule.model_validate(conditions))
    observer = ProcessObserver(scan, resolver.applications, rules_by_uid={1001: (rule,)})
    return replace(resolver, observer=observer)

@pytest.mark.parametrize(
    ("conditions", "environment", "process"),
    [
        pytest.param(
            {"app_id": "desktop:org.example.Game"}, {**DESKTOP, "GIO_LAUNCHED_DESKTOP_FILE_PID": "100"}, {},
            id="desktop",
        ),
        pytest.param(
            {"app_id": "flatpak:org.example.Game"}, {"FLATPAK_ID": "org.example.Game"},
            {"flatpak_id": "org.example.Game"}, id="flatpak",
        ),
        pytest.param({"app_id": "steam:game:440"}, {"SteamAppId": "440"}, {}, id="steam-without-client"),
        pytest.param(
            {"app_id": "appimage:/apps/Game.AppImage"},
            {"APPIMAGE": "/apps/Game.AppImage", "APPDIR": "/tmp/.mount_Game"},
            {"exe": "/tmp/.mount_Game/bin/game"}, id="appimage",
        ),
        pytest.param(
            {"app_id": "gjs:/apps/game.js"}, {},
            {"exe": "/usr/bin/gjs-console", "arguments": ("gjs", "/apps/game.js")}, id="gjs",
        ),
        pytest.param({"exe": "/apps/game", "exe_match": MatchType.EXACT}, {}, {"exe": "/apps/game"}, id="path"),
        pytest.param({"prc_name": "game", "prc_name_match": MatchType.EXACT}, {}, {"name": "game"}, id="name"),
    ],
)
def test_discovers_only_matching_process_without_windows(
    process_create: Callable[..., ProcessIdentity], resolver: WindowProcessResolver, tmp_path: Path,
    conditions: dict[str, str], environment: dict[str, str], process: dict[str, object],
) -> None:
    target = process_create(environment=SESSION | environment, **process)
    process_create(pid=101, environment=SESSION)
    resolver = _observe_rule(resolver, ProcessReader(tmp_path).list_pids, **conditions)

    groups = resolver.resolve((), 1001, sess_ident="3")

    assert [group.process for group in groups] == [target]
    assert groups[0].source is ObservationSource.PROCESS
    assert groups[0].windows == ()
    assert (groups[0].application.ident if groups[0].application else None) == conditions.get("app_id")

def test_windowless_helpers_do_not_start_independent_launches(
    process_create: Callable[..., ProcessIdentity], resolver: WindowProcessResolver, tmp_path: Path,
) -> None:
    process_create(name="helper", environment=SESSION | DESKTOP)
    process_create(pid=101, name="worker", environment=SESSION | DESKTOP | {"GIO_LAUNCHED_DESKTOP_FILE_PID": "99"})
    process_create(pid=102, exe="/usr/bin/xdg-dbus-proxy", flatpak_id="org.example.Game", environment=SESSION)
    scan = ProcessReader(tmp_path).list_pids
    desktop = _observe_rule(resolver, scan, app_id="desktop:org.example.Game")
    flatpak = _observe_rule(resolver, scan, app_id="flatpak:org.example.Game")

    assert desktop.resolve((), 1001, sess_ident="3") == ()
    assert flatpak.resolve((), 1001, sess_ident="3") == ()

def test_window_title_rule_does_not_trigger_process_search(
    process_create: Callable[..., ProcessIdentity], resolver: WindowProcessResolver, tmp_path: Path,
    config_payload: dict[str, Any],
) -> None:
    process_create(environment=SESSION)
    config_payload["applications"][0]["detections"] = [{"wnd_title": "^$", "wnd_title_match": "regex"}]
    scan = Mock(side_effect=ProcessReader(tmp_path).list_pids)
    observer = ProcessObserver(scan, resolver.applications, get_process_rules(decode_config(config_payload)))
    resolver = replace(resolver, observer=observer)

    assert resolver.resolve((), 1001, sess_ident="3") == ()
    scan.assert_not_called()
