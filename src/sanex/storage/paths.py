"""Shared persistent-state paths."""

from pathlib import Path

# UMA's state directory is writable by the unprivileged application account.
PRIVATE_ROOT = Path("/opt/sanex/private")
REGISTRATION_ROOT = PRIVATE_ROOT / "registration"
DEFAULT_ACCOUNTS_STATE_ROOT = PRIVATE_ROOT / "accounts"
