"""Repository self-check: everything that must be consistent in git.

CI cannot build a port in a few minutes, but it can prove that the catalog and
the profiles are internally coherent before a 5-hour build is started:

  * every Python file imports cleanly
  * every profile parses and references known patches
  * every registry patch has an archive whose size and SHA-256 match
  * ``gh:`` URLs can be expanded (a repository is configured)
  * no build output or patch cache leaked into the commit
"""

from __future__ import annotations

import re
import subprocess
import sys
from pathlib import Path

from . import log, patches as patchlib, profile as profilelib
from .paths import ARCHIVES, ROOT, STORE

REFUSED_TRACKED = re.compile(
    r"^(patches/store/|patches/cache/|work/|out/|inputs/|logs/|\.portengine/)")


def _problems_for_patch(patch) -> list[str]:
    problems: list[str] = []
    if not (patch.files or patch.installer or patch.props):
        problems.append(f"{patch.id}: nothing to install")
    if patch.boot_impact not in ("required", "recommended", "optional"):
        problems.append(f"{patch.id}: bad boot_impact '{patch.boot_impact}'")
    for name in {op.src for op in patch.files} | (
            {patch.installer.src} if patch.installer else set()):
        if Path(name).name != name:
            problems.append(f"{patch.id}: '{name}' must be a bare file name")

    archive = ARCHIVES / f"{patch.id}.zip"
    if not archive.is_file():
        if not patch.archive_url:
            problems.append(f"{patch.id}: no committed archive and no archive_url")
        else:
            log.info(f"{patch.id}: archived remotely only ({patch.archive_url})")
        return problems

    actual_size = archive.stat().st_size
    actual_hash = patchlib.digest(archive)
    if patch.archive_size and patch.archive_size != actual_size:
        problems.append(
            f"{patch.id}: archive_size is {patch.archive_size:,} but the file is {actual_size:,}")
    if not patch.archive_sha256:
        problems.append(f"{patch.id}: archive_sha256 is not pinned")
    elif patch.archive_sha256 != actual_hash:
        problems.append(
            f"{patch.id}: archive_sha256 mismatch\n"
            f"    registry {patch.archive_sha256}\n    archive  {actual_hash}")
    if patch.archive_url.startswith("http") and not patch.archive_url.startswith("https"):
        problems.append(f"{patch.id}: archive_url should use https")
    return problems


def check(*, full: bool = False) -> bool:
    problems: list[str] = []
    log.step("python syntax")
    result = subprocess.run(
        [sys.executable, "-m", "compileall", "-q", str(ROOT / "engine"), str(ROOT / "port.py")],
        capture_output=True, text=True)
    if result.returncode != 0:
        problems.append("compileall failed:\n" + (result.stderr or result.stdout))
    else:
        log.ok("all modules compile")

    log.step("profiles")
    profiles = profilelib.all_profiles()
    if not profiles:
        problems.append("no profiles found in profiles/")
    registry = patchlib.load_registry()
    for profile in profiles:
        log.ok(f"{profile.id}: {profile.device}, {len(profile.patches)} patch(es)")
        unknown = [item for item in profile.patches if item not in registry]
        if unknown:
            problems.append(f"{profile.id}: unknown patch ids {', '.join(unknown)}")
        if not profile.gsi.url and not profile.gsi.parts and not profile.gsi.local:
            problems.append(f"{profile.id}: [gsi] has no url, parts or local")
        if not (profile.donor.url or profile.donor.parts or profile.donor.local):
            log.warn(f"{profile.id}: [donor] has no url, parts or local - "
                     "only usable with a --donor-url at run time")
        if profile.gsi.sha256 and len(profile.gsi.sha256) != 64:
            problems.append(f"{profile.id}: [gsi] sha256 is not 64 hex characters")
        if profile.donor.sha256 and len(profile.donor.sha256) != 64:
            problems.append(f"{profile.id}: [donor] sha256 is not 64 hex characters")
        for item in profile.boot.known_good_sha256:
            if len(item) != 64:
                problems.append(f"{profile.id}: [boot] known_good_sha256 entry is not a hash")

    log.step("patch catalog")
    for patch in registry.values():
        problems.extend(_problems_for_patch(patch))
        if not any(profile for profile in profiles if patch.applies(profile.oem, profile.device)):
            log.warn(f"{patch.id}: applies to no profile")

    log.step("release URLs")
    if patchlib.repository():
        log.ok(f"repository is {patchlib.repository()}")
        for patch in registry.values():
            if patch.archive_url.startswith("gh:"):
                log.info(f"{patch.id}: {patchlib.expand_source(patch.archive_url)}")
    else:
        log.warn("no [meta] repository and no GITHUB_REPOSITORY: "
                 "gh: URLs cannot be expanded outside Actions")

    log.step("working tree")
    try:
        tracked = subprocess.run(["git", "ls-files"], cwd=ROOT, capture_output=True, text=True)
    except OSError:
        tracked = None
    if tracked is not None and tracked.returncode == 0:
        leaked = [line for line in tracked.stdout.splitlines()
                  if REFUSED_TRACKED.match(line)]
        if leaked:
            problems.append("build output is tracked in git:\n  " + "\n  ".join(leaked))
        else:
            log.ok("no scratch directories are tracked")
    else:
        log.info("git is unavailable; skipped the tracking check")

    if full:
        log.step("patch stores")
        for patch in registry.values():
            if not patch.is_cached():
                continue
            issues = patch.verify_cached()
            if issues:
                problems.extend(f"{patch.id}: {issue}" for issue in issues)
            else:
                log.ok(f"{patch.id}: store matches its file hashes")

    if problems:
        log.block("repository problems\n" + "\n".join(f"  - {item}" for item in problems))
        log.fail(f"{len(problems)} problem(s) found")
        return False
    log.ok("repository is consistent")
    return True


def doctor() -> bool:
    """Small wrapper so the workflow reads clearly."""
    return check()


if __name__ == "__main__":  # pragma: no cover
    raise SystemExit(0 if check() else 1)
