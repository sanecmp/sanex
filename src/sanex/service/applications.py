"""Service composition: explicitly select application recognition providers."""

from functools import partial
from pathlib import Path

from sanelib.protocol import Config

from ..accounting.app import ApplicationIndex, AppRuleMatcher, build_application_index
from ..applications import ApplicationResolver
from ..applications.appimage import ENVIRONMENT_KEYS as APPIMAGE_ENVIRONMENT_KEYS
from ..applications.appimage import identify_appimage
from ..applications.common import ApplicationProvider, MetadataReader
from ..applications.desktop import ENVIRONMENT_KEYS as DESKTOP_ENVIRONMENT_KEYS
from ..applications.desktop import DesktopCatalog, identify_desktop
from ..applications.flatpak import ENVIRONMENT_KEYS as FLATPAK_ENVIRONMENT_KEYS
from ..applications.flatpak import identify_flatpak
from ..applications.gjs import identify_gjs
from ..applications.steam import ENVIRONMENT_KEYS as STEAM_ENVIRONMENT_KEYS
from ..applications.steam import identify_steam


def get_process_rules(config: Config, index: ApplicationIndex | None = None) -> dict[int, tuple[AppRuleMatcher, ...]]:
    """Search only for configured applications identifiable without a window title."""
    rules = {}
    index = build_application_index(config) if index is None else index

    for account in config.accounts:
        schedule = config.get_schedule(account)

        if schedule is None:
            continue

        applications = dict.fromkeys(limit.application for interval in schedule.intervals for limit in interval.apps)
        candidates = tuple(
            matcher
            for ident in applications
            for matcher in index[ident]
            if matcher.rule.wnd_title is None
        )

        if candidates:
            rules[account.uid] = candidates

    return rules

def create_application_resolver(
    proc_root: Path = Path("/proc"), *, catalog: DesktopCatalog | None = None,
) -> ApplicationResolver:
    """Wire the supported providers without coupling the generic resolver to them."""
    catalog = DesktopCatalog() if catalog is None else catalog
    return ApplicationResolver(
        metadata=MetadataReader(proc_root),
        providers=(
            ApplicationProvider(identify_steam, STEAM_ENVIRONMENT_KEYS),
            ApplicationProvider(partial(identify_flatpak, find_name=catalog.find_name), FLATPAK_ENVIRONMENT_KEYS),
            ApplicationProvider(identify_appimage, APPIMAGE_ENVIRONMENT_KEYS),
            ApplicationProvider(partial(identify_desktop, catalog=catalog), DESKTOP_ENVIRONMENT_KEYS),
            ApplicationProvider(identify_gjs),
        ),
    )
