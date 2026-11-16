"""Direct-link downloading with resume, mirror fallback and hash pinning.

The engine never trusts a downloaded artifact: size and SHA-256 are checked
against the profile before anything is unpacked.
"""

from __future__ import annotations

import hashlib
import json
import os
import shutil
import sys
import time
import urllib.error
import urllib.parse
import urllib.request
from pathlib import Path

from . import log

CHUNK = 4 * 1024 * 1024
USER_AGENT = "portengine/1.0 (+local build tool)"
RETRIES = 3
_PROGRESS: dict[str, int] = {}


class DownloadError(RuntimeError):
    pass


def _token() -> str:
    for name in ("GH_TOKEN", "GITHUB_TOKEN", "PORTENGINE_TOKEN"):
        value = os.environ.get(name, "").strip()
        if value:
            return value
    return ""


def _is_github(url: str) -> bool:
    host = urllib.parse.urlsplit(url).hostname or ""
    return host == "github.com" or host.endswith(".github.com")


_ASSET_CACHE: dict[str, str] = {}


def _auth_headers() -> dict[str, str]:
    token = _token()
    return {"Authorization": f"Bearer {token}"} if token else {}


def _api_json(url: str) -> dict:
    headers = {"User-Agent": USER_AGENT, "Accept": "application/vnd.github+json"}
    headers.update(_auth_headers())
    request = urllib.request.Request(url, headers=headers)
    with urllib.request.urlopen(request, timeout=60) as response:
        return json.loads(response.read() or b"{}")


def _release_asset_api(url: str) -> str:
    """Resolve a private release asset to an API download URL.

    ``github.com/<owner>/<repo>/releases/download/<tag>/<asset>`` answers 404 for
    a private repository even with a token. The API asset endpoint works and
    redirects to a short-lived signed URL instead.
    """
    parts = urllib.parse.urlsplit(url)
    if parts.hostname != "github.com":
        return ""
    segments = [piece for piece in parts.path.split("/") if piece]
    if len(segments) < 6 or segments[2:4] != ["releases", "download"]:
        return ""
    owner, repo, tag, asset = segments[0], segments[1], segments[4], segments[5]
    key = f"{owner}/{repo}/{tag}/{asset}"
    if key in _ASSET_CACHE:
        return _ASSET_CACHE[key]
    if not _token():
        return ""
    try:
        release = _api_json(f"https://api.github.com/repos/{owner}/{repo}/releases/tags/{tag}")
        listing = _api_json(
            f"https://api.github.com/repos/{owner}/{repo}/releases/{release['id']}/assets"
            "?per_page=100")
    except (urllib.error.HTTPError, urllib.error.URLError, KeyError, ValueError):
        return ""
    for item in listing if isinstance(listing, list) else []:
        if item.get("name") == asset:
            resolved = (f"https://api.github.com/repos/{owner}/{repo}"
                        f"/releases/assets/{item['id']}")
            _ASSET_CACHE[key] = resolved
            return resolved
    return ""


class _SafeRedirect(urllib.request.HTTPRedirectHandler):
    """Follow redirects but never leak the token to a different host.

    GitHub release downloads redirect to a signed object-storage URL; sending the
    bearer token there would break the signature, so the header is dropped the
    moment the host changes.
    """

    def redirect_request(self, req, fp, code, msg, headers, newurl):
        new = super().redirect_request(req, fp, code, msg, headers, newurl)
        if new is not None:
            old_host = urllib.parse.urlsplit(req.full_url).hostname
            new_host = urllib.parse.urlsplit(newurl).hostname
            if old_host != new_host:
                new.remove_header("Authorization")
        return new


def _open(url: str, *, range_from: int = 0):
    """Open a URL, authenticating to GitHub when a token is available."""
    if _token() and _is_github(url):
        url = _release_asset_api(url) or url
    request = urllib.request.Request(url, headers={"User-Agent": USER_AGENT})
    token = _token()
    if token and _is_github(url):
        request.add_header("Authorization", f"Bearer {token}")
        # Required for release assets: otherwise the API answers with JSON.
        request.add_header("Accept", "application/octet-stream")
    if range_from:
        request.add_header("Range", f"bytes={range_from}-")
    opener = urllib.request.build_opener(_SafeRedirect)
    return opener.open(request, timeout=120)


def sha256_file(path: Path, progress_label: str | None = None) -> str:
    digest = hashlib.sha256()
    total = path.stat().st_size
    done = 0
    with path.open("rb") as handle:
        while True:
            block = handle.read(CHUNK)
            if not block:
                break
            digest.update(block)
            done += len(block)
            if progress_label:
                _progress(progress_label, done, total)
    if progress_label:
        _progress_done(progress_label)
    return digest.hexdigest()


def _progress(label: str, done: int, total: int) -> None:
    if total <= 0:
        return
    percent = done * 100.0 / total
    if not sys.stdout.isatty():
        # Keep non-interactive logs readable: one line per 10 percent.
        step = int(percent // 10)
        if step != _PROGRESS.get(label, -1):
            _PROGRESS[label] = step
            print(f"    {label}: {percent:5.1f}%  ({done / 2**30:.2f}/{total / 2**30:.2f} GiB)",
                  flush=True)
        return
    width = 28
    filled = int(width * done / total)
    bar = "#" * filled + "-" * (width - filled)
    print(f"\r    {label}: [{bar}] {percent:5.1f}%  "
          f"{done / 2**30:6.2f}/{total / 2**30:.2f} GiB", end="", flush=True)


def _progress_done(label: str) -> None:
    if sys.stdout.isatty():
        print("", flush=True)
    _PROGRESS.pop(label, None)


def _existing_size(path: Path) -> int:
    return path.stat().st_size if path.exists() else 0


def _one_attempt(url: str, dest: Path, expected: int) -> None:
    have = _existing_size(dest)
    if expected and have == expected:
        return
    if expected and have > expected:
        log.warn(f"{dest.name} is larger than expected, restarting the download")
        dest.unlink()
        have = 0

    request_url = url
    try:
        response = _open(request_url, range_from=have)
    except urllib.error.HTTPError as error:
        if error.code == 416 and expected and have == expected:
            return
        raise

    with response:
        status = getattr(response, "status", 200)
        if have and status != 206:
            log.warn("server ignored the range request, restarting from zero")
            have = 0
            mode = "wb"
        else:
            mode = "ab" if have else "wb"
        total = expected or (
            have + int(response.headers.get("Content-Length", "0") or 0)
        )
        written = have
        with dest.open(mode) as output:
            while True:
                block = response.read(CHUNK)
                if not block:
                    break
                output.write(block)
                written += len(block)
                _progress(dest.name, written, total)
    _progress_done(dest.name)

    if expected and dest.stat().st_size != expected:
        raise DownloadError(
            f"incomplete download: {dest.stat().st_size:,} of {expected:,} bytes")


def download(
    url: str,
    dest: Path,
    *,
    expected_size: int = 0,
    expected_sha256: str = "",
    mirrors: tuple[str, ...] = (),
) -> Path:
    """Fetch ``url`` into ``dest``. Returns the verified path."""
    dest.parent.mkdir(parents=True, exist_ok=True)
    part = dest.with_name(dest.name + ".part")

    if dest.is_file():
        if expected_size and dest.stat().st_size != expected_size:
            log.warn(f"{dest.name} has the wrong size, re-downloading")
            dest.unlink()
        elif expected_sha256 and sha256_file(dest) != expected_sha256:
            log.warn(f"{dest.name} failed its SHA-256 check, re-downloading")
            dest.unlink()
        else:
            log.ok(f"{dest.name} already present and valid")
            return dest

    candidates = [url, *mirrors]
    if not any(candidates):
        raise DownloadError(f"no download URL for {dest.name}")

    if expected_size and _existing_size(part) == expected_size:
        part.replace(dest)
        candidates = []

    last_error: Exception | None = None
    for candidate in candidates:
        for attempt in range(1, RETRIES + 1):
            try:
                log.info(f"downloading {candidate} (attempt {attempt}/{RETRIES})")
                _one_attempt(candidate, part, expected_size)
                last_error = None
                break
            except Exception as error:  # network errors are many-shaped
                last_error = error
                log.warn(f"attempt failed: {error}")
                time.sleep(min(2 ** attempt, 10))
        if last_error is None:
            break

    if last_error is not None:
        raise DownloadError(f"could not download {url}: {last_error}")

    if expected_size and part.stat().st_size != expected_size:
        raise DownloadError(
            f"{part.name}: expected {expected_size:,} bytes, got {part.stat().st_size:,}")
    if expected_sha256:
        actual = sha256_file(part, "verifying")
        if actual != expected_sha256:
            part.unlink()
            raise DownloadError(
                f"SHA-256 mismatch for {dest.name}\n  expected {expected_sha256}\n  actual   {actual}")
        log.ok(f"SHA-256 verified for {dest.name}")
    part.replace(dest)
    return dest


def download_parts(urls: tuple[str, ...], dest: Path, *, expected_size: int = 0,
                   expected_sha256: str = "") -> Path:
    """Download a split artifact and reassemble it into ``dest``.

    GitHub caps a release asset at 2 GiB, so anything bigger ships as volumes.
    Each volume is fetched with resume, then concatenated and verified as a
    whole before it is allowed to replace the destination.
    """
    if dest.is_file():
        if expected_size and dest.stat().st_size != expected_size:
            log.warn(f"{dest.name} has the wrong size, rebuilding it")
            dest.unlink()
        elif expected_sha256 and sha256_file(dest) != expected_sha256:
            log.warn(f"{dest.name} failed its SHA-256 check, rebuilding it")
            dest.unlink()
        else:
            log.ok(f"{dest.name} already present and valid")
            return dest

    dest.parent.mkdir(parents=True, exist_ok=True)
    volumes: list[Path] = []
    for index, url in enumerate(urls, start=1):
        volume = dest.with_name(f"{dest.name}.part{index:03d}")
        log.info(f"volume {index}/{len(urls)}")
        download(url, volume)
        volumes.append(volume)

    log.info(f"reassembling {len(volumes)} volume(s) into {dest.name}")
    partial = dest.with_name(dest.name + ".joining")
    with partial.open("wb") as output:
        for volume in volumes:
            with volume.open("rb") as handle:
                shutil.copyfileobj(handle, output, 8 * 1024 * 1024)

    if expected_size and partial.stat().st_size != expected_size:
        size = partial.stat().st_size
        partial.unlink()
        raise DownloadError(
            f"reassembled {dest.name} is {size:,} bytes, expected {expected_size:,}")
    if expected_sha256:
        actual = sha256_file(partial, "verifying")
        if actual != expected_sha256:
            partial.unlink()
            raise DownloadError(
                f"SHA-256 mismatch for {dest.name}\n"
                f"  expected {expected_sha256}\n  actual   {actual}")
        log.ok(f"SHA-256 verified for the reassembled {dest.name}")
    partial.replace(dest)
    for volume in volumes:
        volume.unlink(missing_ok=True)
    return dest


def copy_local(source: Path, dest: Path, *, expected_sha256: str = "") -> Path:
    """Cache a already-present file (donor ROM on disk) into the workspace."""
    dest.parent.mkdir(parents=True, exist_ok=True)
    if dest.is_file() and (not expected_sha256 or sha256_file(dest) == expected_sha256):
        return dest
    log.info(f"linking {source} -> {dest}")
    try:
        dest.unlink()
        dest.hardlink_to(source)
    except OSError:
        shutil.copyfile(source, dest)
    if expected_sha256:
        actual = sha256_file(dest, "verifying")
        if actual != expected_sha256:
            raise DownloadError(f"SHA-256 mismatch for local {source}")
    return dest
