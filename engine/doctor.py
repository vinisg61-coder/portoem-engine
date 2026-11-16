"""Environment checks.

The engine is Linux-native: loop mounts, ext4 tools and brotli. ``doctor`` says
exactly what is missing and, when it can, installs it.
"""

from __future__ import annotations

import os
import platform
import shutil
import subprocess
from pathlib import Path

from . import log, mount
from .paths import WORK

TOOLS = {
    "brotli": "brotli",
    "e2fsck": "e2fsprogs",
    "resize2fs": "e2fsprogs-extra (alpine) / e2fsprogs (debian)",
    "mke2fs": "e2fsprogs",
    "rsync": "rsync",
    "mount": "util-linux",
    "umount": "util-linux",
    "find": "findutils",
    "du": "coreutils",
}

PACKAGE_HINT = {
    "apk": ("apk add --no-cache python3 brotli e2fsprogs e2fsprogs-extra rsync "
            "findutils coreutils util-linux"),
    "apt-get": "apt-get install -y python3 brotli e2fsprogs rsync findutils coreutils util-linux",
    "dnf": "dnf install -y python3 brotli e2fsprogs rsync findutils coreutils util-linux",
    "pacman": "pacman -S --needed python brotli e2fsprogs rsync findutils coreutils util-linux",
}

MIN_FREE_GB = 30


def _wsl_hint() -> None:
    """On Windows, explain how to get a Linux build environment."""
    if platform.system() != "Windows":
        return
    try:
        result = subprocess.run(["wsl.exe", "-l", "-q"], capture_output=True, text=True)
        distros = [line.strip().strip("\0") for line in result.stdout.splitlines() if line.strip()]
    except FileNotFoundError:
        distros = []
    if distros:
        log.info("WSL distributions available: " + ", ".join(distros))
    else:
        log.warn("no WSL distribution is registered")
        log.info("the build needs real Linux; inside WSL run:")
        log.info("  wsl --import portengine C:\\\\portengine-wsl "
                 "C:\\\\Users\\\\Administrator\\\\Desktop\\\\cos17\\\\work\\\\"
                 "alpine-minirootfs-3.23.4-x86_64.tar.gz")
        log.info("  wsl -d portengine -u root -- apk add --no-cache python3 brotli "
                 "e2fsprogs rsync findutils coreutils util-linux")
        log.info("then: wsl -d portengine -u root -- python3 "
                 "/mnt/c/Users/Administrator/Desktop/portengine/port.py build <profile>")


def _package_manager() -> str:
    for manager in PACKAGE_HINT:
        if shutil.which(manager):
            return manager
    return ""


def check(*, bootstrap: bool = False) -> bool:
    healthy = True

    if platform.system() != "Linux":
        log.warn(f"host is {platform.system()}, not Linux")
        _wsl_hint()
        healthy = False
    else:
        log.ok(f"Linux {platform.release()} ({platform.machine()})")

    missing = [tool for tool in TOOLS if not mount.have(tool)]
    if missing:
        healthy = False
        log.warn("missing tools: " + ", ".join(missing))
        manager = _package_manager()
        if manager:
            log.info(f"install with: {PACKAGE_HINT[manager]}")
        if bootstrap and manager:
            log.step(f"installing missing tools via {manager}")
            subprocess.run(PACKAGE_HINT[manager].split(), check=False)
            still = [tool for tool in TOOLS if not mount.have(tool)]
            healthy = not still
            if still:
                log.fail("still missing: " + ", ".join(still))
    else:
        log.ok("all filesystem tools present")

    if platform.system() == "Linux":
        if os.geteuid() == 0:
            log.ok("running as root (loop mounts available)")
        else:
            healthy = False
            log.warn("not root: mounting images will fail; use sudo (or the WSL root shell)")

    free = shutil.disk_usage(WORK).free
    if free < MIN_FREE_GB * 1024 ** 3:
        healthy = False
        log.warn(f"only {free / 1024 ** 3:.1f} GiB free in {WORK}; "
                 f"a 6.5 GiB GSI plus intermediates needs ~{MIN_FREE_GB} GiB")
    else:
        log.ok(f"{free / 1024 ** 3:.0f} GiB free in {WORK}")

    return healthy
