"""Minimal GitHub release client.

The workflows use the ``gh`` CLI, but it is not installed everywhere and the
engine should not require it. This module talks to the REST API directly:

    * resolve a token from the environment
    * create or find a release by tag
    * upload an asset (streamed, so a 1.9 GiB volume never sits in RAM)
    * delete an asset so a re-upload can replace it

Only the endpoints the engine needs are implemented.
"""

from __future__ import annotations

import http.client
import json
import os
import time
import urllib.error
import urllib.parse
import urllib.request
from pathlib import Path

from . import log

API = "https://api.github.com"
UPLOADS = "https://uploads.github.com"
CHUNK = 4 * 1024 * 1024
ATTEMPTS = 3


class GitHubError(RuntimeError):
    pass


def token() -> str:
    for name in ("GH_TOKEN", "GITHUB_TOKEN", "PORTENGINE_TOKEN"):
        value = os.environ.get(name, "").strip()
        if value:
            return value
    raise GitHubError(
        "no GitHub token found; set GH_TOKEN (a fine-grained token with "
        "Contents: read and write on this repository is enough)")


def _request(method: str, url: str, *, headers: dict | None = None,
             body: bytes | None = None) -> tuple[int, dict]:
    merged = {
        "Authorization": f"Bearer {token()}",
        "Accept": "application/vnd.github+json",
        "User-Agent": "portengine",
        "X-GitHub-Api-Version": "2022-11-28",
    }
    merged.update(headers or {})
    request = urllib.request.Request(url, data=body, headers=merged, method=method)
    try:
        with urllib.request.urlopen(request) as response:
            payload = response.read()
            return response.status, (json.loads(payload) if payload else {})
    except urllib.error.HTTPError as error:
        payload = error.read()
        try:
            detail = json.loads(payload)
        except Exception:
            detail = {"message": payload[:400].decode("utf-8", "replace")}
        return error.code, detail


def release(repo: str, tag: str, *, create: bool = False, body: str = "",
            name: str = "") -> dict:
    status, data = _request("GET", f"{API}/repos/{repo}/releases/tags/{tag}")
    if status == 200:
        return data
    if status != 404:
        raise GitHubError(f"cannot read release {tag}: {status} {data}")
    if not create:
        raise GitHubError(f"release '{tag}' does not exist in {repo}")
    log.info(f"creating release '{tag}' in {repo}")
    status, data = _request(
        "POST", f"{API}/repos/{repo}/releases",
        headers={"Content-Type": "application/json"},
        body=json.dumps({"tag_name": tag, "name": name or tag,
                         "body": body or f"Assets for {tag}"}).encode("utf-8"))
    if status not in (200, 201):
        raise GitHubError(f"cannot create release {tag}: {status} {data}")
    return data


def assets(repo: str, release_id: int) -> list[dict]:
    result: list[dict] = []
    page = 1
    while True:
        status, data = _request(
            "GET", f"{API}/repos/{repo}/releases/{release_id}/assets?per_page=100&page={page}")
        if status != 200:
            raise GitHubError(f"cannot list assets: {status} {data}")
        batch = data if isinstance(data, list) else []
        result.extend(batch)
        if len(batch) < 100:
            return result
        page += 1


def delete_asset(repo: str, asset_id: int) -> None:
    status, data = _request("DELETE", f"{API}/repos/{repo}/releases/assets/{asset_id}")
    if status not in (204, 200):
        raise GitHubError(f"cannot delete asset {asset_id}: {status} {data}")


def upload(repo: str, release_id: int, path: Path, *, clobber: bool = True) -> dict:
    """Stream ``path`` to the uploads endpoint, replacing an existing asset."""
    name = path.name
    if clobber:
        for asset in assets(repo, release_id):
            if asset.get("name") == name:
                log.info(f"replacing existing asset '{name}'")
                delete_asset(repo, asset["id"])

    url = (f"{UPLOADS}/repos/{repo}/releases/{release_id}/assets"
           f"?name={urllib.parse.quote(name)}")
    size = path.stat().st_size
    last: str = ""
    for attempt in range(1, ATTEMPTS + 1):
        connection = http.client.HTTPSConnection("uploads.github.com", timeout=1800)
        try:
            connection.putrequest("POST", url.split("uploads.github.com", 1)[1])
            connection.putheader("Authorization", f"Bearer {token()}")
            connection.putheader("Accept", "application/vnd.github+json")
            connection.putheader("User-Agent", "portengine")
            connection.putheader("Content-Type", "application/octet-stream")
            connection.putheader("Content-Length", str(size))
            connection.endheaders()
            sent = 0
            with path.open("rb") as handle:
                while True:
                    block = handle.read(CHUNK)
                    if not block:
                        break
                    connection.send(block)
                    sent += len(block)
            response = connection.getresponse()
            payload = response.read()
            if response.status in (200, 201):
                log.ok(f"uploaded {name} ({size:,} bytes)")
                return json.loads(payload) if payload else {}
            last = f"{response.status} {payload[:300].decode('utf-8', 'replace')}"
        except (OSError, http.client.HTTPException) as error:
            last = str(error)
        finally:
            connection.close()
        if attempt < ATTEMPTS:
            log.warn(f"upload of {name} failed ({last}), retrying")
            time.sleep(5 * attempt)
    raise GitHubError(f"cannot upload {name}: {last}")


def publish_assets(assets_to_upload: list[Path], *, tag: str, repo: str,
                   notes: str = "", name: str = "") -> list[str]:
    if not repo:
        raise GitHubError("no repository given; pass --repo owner/name")
    info = release(repo, tag, create=True, body=notes, name=name)
    release_id = int(info["id"])
    uploaded = []
    for asset in assets_to_upload:
        upload(repo, release_id, asset)
        uploaded.append(asset.name)
    return uploaded


def repo_from_env() -> str:
    return os.environ.get("GITHUB_REPOSITORY", "")


def whoami() -> str:
    status, data = _request("GET", f"{API}/user")
    if status != 200:
        raise GitHubError(f"cannot authenticate ({status}): {data}")
    return str(data.get("login", ""))
