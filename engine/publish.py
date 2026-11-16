"""Publishing finished packages as GitHub release assets.

GitHub caps a single release asset at 2 GiB, and a full OEM port is well past
that, so large artifacts are split into fixed-size volumes plus a manifest and a
two-line reassembly script. Everything is hash-pinned so a broken download is
detectable before flashing.
"""

from __future__ import annotations

import json
import os
import shutil
import subprocess
from pathlib import Path

from . import gh as ghlib
from . import log
from .patches import digest, repository as _repository
from .paths import OUT

ASSET_LIMIT = 1900 * 1024 * 1024  # stay clear of the 2 GiB hard cap


def _default_repo(repo: str) -> str:
    return repo or _repository()


def _write_manifest(package: Path, parts: list[Path], total_sha: str) -> Path:
    manifest = package.with_suffix(".manifest.json")
    manifest.write_text(json.dumps({
        "artifact": package.name,
        "sha256": total_sha,
        "size": package.stat().st_size,
        "parts": [{"name": part.name, "size": part.stat().st_size,
                   "sha256": digest(part)} for part in parts],
        "reassemble": "cat " + " ".join(part.name for part in parts) + f" > {package.name}",
    }, indent=2), encoding="utf-8")
    return manifest


def split(package: Path) -> list[Path]:
    parts: list[Path] = []
    with package.open("rb") as source:
        index = 1
        while True:
            block = source.read(ASSET_LIMIT)
            if not block:
                break
            part = package.with_name(f"{package.name}.part{index:03d}")
            part.write_bytes(block)
            parts.append(part)
            index += 1
    return parts


def _gh(*command: str) -> bool:
    if shutil.which("gh") is None:
        log.warn("the gh CLI is not available; assets were prepared but not uploaded")
        return False
    result = subprocess.run(["gh", *command], check=False)
    if result.returncode != 0:
        log.warn(f"gh {' '.join(command)} failed with {result.returncode}")
        return False
    return True


def publish(
    package: Path,
    *,
    tag: str,
    split_large: bool = False,
    repo: str = "",
    notes_file: Path | None = None,
    title: str = "",
) -> dict:
    if not package.is_file():
        raise FileNotFoundError(package)
    total_sha = digest(package)
    log.info(f"artifact {package.name} sha256={total_sha} "
             f"({package.stat().st_size / 2**30:.2f} GiB)")

    parts: list[Path] = []
    if split_large and package.stat().st_size > ASSET_LIMIT:
        log.step("splitting into release-sized volumes")
        parts = split(package)
        for part in parts:
            log.info(f"{part.name}: {part.stat().st_size:,} bytes")
    else:
        parts = [package]

    manifest = _write_manifest(package, parts, total_sha)
    assets = [str(part) for part in parts] + [str(manifest)]
    for suffix in (".zip.sha256", ".BOOT-STATUS.txt", ".BOOT-STATUS.json"):
        candidate = package.with_suffix(suffix) if package.suffix else Path(str(package) + suffix)
        if candidate.is_file():
            assets.append(str(candidate))

    status = {}
    status_file = package.with_suffix(".BOOT-STATUS.json")
    if status_file.is_file():
        status = json.loads(status_file.read_text(encoding="utf-8"))

    if repo:
        arguments = [f"--repo={repo}"]
    else:
        arguments = []

    notes_path = str(notes_file) if notes_file and notes_file.is_file() else None
    notes_text = (notes_file.read_text(encoding="utf-8")
                  if notes_file and notes_file.is_file() else f"Build {tag}")
    if shutil.which("gh"):
        created = _gh("release", "create", tag, *assets, *arguments,
                      *(("--notes-file", notes_path) if notes_path
                        else ("--notes", notes_text)))
        if not created:
            # The release probably exists already: upload into it.
            _gh("release", "upload", tag, *assets, "--clobber", *arguments)
    else:
        ghlib.publish_assets([Path(asset) for asset in assets],
                             tag=tag, repo=repo or _repository(), notes=notes_text)

    result = {
        "tag": tag,
        "artifact": package.name,
        "sha256": total_sha,
        "status": status.get("status", ""),
        "parts": [part.name for part in parts],
        "manifest": manifest.name,
        "assets": [Path(asset).name for asset in assets],
    }

    output = os.environ.get("GITHUB_OUTPUT")
    if output:
        with open(output, "a", encoding="utf-8") as handle:
            for key, value in result.items():
                if isinstance(value, list):
                    value = ",".join(value)
                handle.write(f"{key}={value}\n")

    summary = os.environ.get("GITHUB_STEP_SUMMARY")
    if summary:
        with open(summary, "a", encoding="utf-8") as handle:
            handle.write(f"### {package.name}\n\n")
            handle.write(f"- boot status: `{result['status'] or 'unknown'}`\n")
            handle.write(f"- sha256: `{total_sha}`\n")
            handle.write(f"- parts: {len(parts)}\n")
    return result


def reassembly_hint(parts: list[str]) -> str:
    return "cat " + " ".join(parts) + " > artifact.zip"


def publish_parts(
    artifact: Path,
    *,
    tag: str,
    repo: str = "",
    toml_key: str = "parts",
) -> dict:
    """Split an oversized input into volumes and publish them as a release.

    Used for GSI/donor archives that exceed the 2 GiB release asset cap. The
    printed TOML snippet is what goes into the profile so CI can reassemble the
    file on every run.
    """
    if not artifact.is_file():
        raise FileNotFoundError(artifact)
    checksum = digest(artifact)
    parts = split(artifact)
    manifest = _write_manifest(artifact, parts, checksum)
    assets = [str(part) for part in parts] + [str(manifest)]

    notes = f"Split input {artifact.name} ({len(parts)} volumes)"
    arguments = [f"--repo={repo}"] if repo else []
    if shutil.which("gh"):
        created = _gh("release", "create", tag, *assets, *arguments, "--notes", notes)
        if not created:
            _gh("release", "upload", tag, *assets, "--clobber", *arguments)
    else:
        ghlib.publish_assets([Path(asset) for asset in assets], tag=tag,
                             repo=_default_repo(repo), notes=notes)

    snippet = ",\n    ".join(
        f'"gh:{tag}/{part.name}"' for part in parts)
    toml = (f"{toml_key} = [\n    {snippet},\n]\n"
            f"size = {artifact.stat().st_size}\n"
            f'sha256 = "{checksum}"')

    summary = os.environ.get("GITHUB_STEP_SUMMARY")
    if summary:
        with open(summary, "a", encoding="utf-8") as handle:
            handle.write(f"### {artifact.name} published as `{tag}`\n\n")
            handle.write(f"{len(parts)} volumes, sha256 `{checksum}`\n\n")
            handle.write("Paste into the profile:\n\n```toml\n" + toml + "\n```\n")

    return {"tag": tag, "artifact": artifact.name, "sha256": checksum,
            "parts": [part.name for part in parts], "toml": toml,
            "manifest": manifest.name}
