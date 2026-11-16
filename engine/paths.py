"""Shared layout of the port engine workspace.

Directories that hold build state honour environment overrides so CI can point
them at a large scratch volume without touching the checkout:

    PORTENGINE_WORK    scratch images (several GiB)
    PORTENGINE_OUT     finished packages
    PORTENGINE_INPUTS  downloaded GSI / donor archives
    PORTENGINE_CACHE   downloaded patch archives
    PORTENGINE_LOGS    logs
"""

from __future__ import annotations

import os
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent


def _resolve(env: str, default: Path) -> Path:
    value = os.environ.get(env)
    return Path(value).expanduser().resolve() if value else default


PROFILES = ROOT / "profiles"
PATCHES = ROOT / "patches"
STORE = PATCHES / "store"
REGISTRY = PATCHES / "registry.toml"
ARCHIVES = PATCHES / "archives"

CACHE = _resolve("PORTENGINE_CACHE", PATCHES / "cache")
OUT = _resolve("PORTENGINE_OUT", ROOT / "out")
WORK = _resolve("PORTENGINE_WORK", ROOT / "work")
LOGS = _resolve("PORTENGINE_LOGS", ROOT / "logs")
INPUTS = _resolve("PORTENGINE_INPUTS", ROOT / "inputs")


def ensure_dirs() -> None:
    """Best-effort creation: a read-only checkout must not abort a read-only command."""
    for directory in (PROFILES, STORE, CACHE, ARCHIVES, OUT, WORK, LOGS, INPUTS):
        try:
            directory.mkdir(parents=True, exist_ok=True)
        except OSError:
            pass


def build_work(profile_id: str) -> Path:
    """Per-profile scratch space, wipes nothing by itself.

    Creation is best-effort: read-only commands (``status``, ``patches --list``)
    must still work when the directory belongs to another user, e.g. a checkout
    where a privileged step already ran.
    """
    directory = WORK / profile_id
    try:
        directory.mkdir(parents=True, exist_ok=True)
    except OSError:
        pass
    return directory
