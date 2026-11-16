"""Patch registry: the downloadable fix catalog.

A patch is data, never code: which files it drops where (with mode, owner and
SELinux label), what it expects to replace, optional installer hooks, and
optional property overrides. Missing patches are downloaded from a pinned
archive URL into ``patches/store/<id>/`` and cached by SHA-256.
"""

from __future__ import annotations

import hashlib
import os
import shutil
import tempfile
import tomllib
import zipfile
from dataclasses import dataclass, field
from pathlib import Path

from . import fetch, log
from .paths import ARCHIVES, CACHE, REGISTRY, STORE


class PatchError(RuntimeError):
    pass


@dataclass(frozen=True)
class FileOp:
    src: str
    dst: str
    mode: int = 0o644
    label: str = "system_file"
    owner: str = "0:0"
    sha256: str = ""
    replace: bool = False
    replaces_sha256: str = ""

    @property
    def uid(self) -> int:
        return int(self.owner.split(":")[0])

    @property
    def gid(self) -> int:
        return int(self.owner.split(":")[1])

    @property
    def selinux(self) -> str:
        return f"u:object_r:{self.label}:s0"


@dataclass(frozen=True)
class InstallerOp:
    src: str
    dest: str


@dataclass(frozen=True)
class PropOp:
    key: str
    value: str
    partition: str = "vendor"
    replace: bool = True


@dataclass(frozen=True)
class Patch:
    id: str
    title: str
    boot_impact: str = "optional"  # required | recommended | optional
    oem: tuple[str, ...] = ()
    devices: tuple[str, ...] = ()
    target: str = "vendor"
    files: tuple[FileOp, ...] = ()
    installer: InstallerOp | None = None
    props: tuple[PropOp, ...] = ()
    archive_url: str = ""
    archive_sha256: str = ""
    archive_size: int = 0
    notes: str = ""

    def applies(self, oem: str, device: str) -> bool:
        if self.oem and oem not in self.oem:
            return False
        if self.devices and device not in self.devices:
            return False
        return True

    @property
    def store(self) -> Path:
        return STORE / self.id

    def source(self, name: str) -> Path:
        return self.store / name

    def is_cached(self) -> bool:
        names = {op.src for op in self.files}
        if self.installer:
            names.add(self.installer.src)
        return bool(names) and all((self.store / name).is_file() for name in names)

    def verify_cached(self) -> list[str]:
        """Return a list of integrity problems found in the local store."""
        problems = []
        for op in self.files:
            path = self.store / op.src
            if not path.is_file():
                problems.append(f"missing {op.src}")
            elif op.sha256 and fetch.sha256_file(path) != op.sha256:
                problems.append(f"sha256 mismatch {op.src}")
        if self.installer:
            path = self.store / self.installer.src
            if not path.is_file():
                problems.append(f"missing {self.installer.src}")
        return problems


@dataclass
class PatchSet:
    profile_id: str
    selected: list[Patch] = field(default_factory=list)
    missing: list[Patch] = field(default_factory=list)
    unknown: list[str] = field(default_factory=list)
    filtered: list[str] = field(default_factory=list)

    @property
    def ids(self) -> list[str]:
        return [patch.id for patch in self.selected]

    @property
    def required_ids(self) -> list[str]:
        return [patch.id for patch in self.selected if patch.boot_impact == "required"]


def _optional_hex(value) -> str:
    text = str(value or "").strip().lower()
    if text and len(text) != 64:
        raise PatchError(f"invalid sha256 in registry: {text}")
    return text


def _parse_file(entry: dict, patch_id: str) -> FileOp:
    for key in ("src", "dst"):
        if key not in entry:
            raise PatchError(f"patch {patch_id}: file entry needs '{key}'")
    return FileOp(
        src=str(entry["src"]),
        dst=str(entry["dst"]),
        mode=int(entry.get("mode", 0o644)),
        label=str(entry.get("label", "system_file")),
        owner=str(entry.get("owner", "0:0")),
        sha256=_optional_hex(entry.get("sha256")),
        replace=bool(entry.get("replace", False)),
        replaces_sha256=_optional_hex(entry.get("replaces_sha256")),
    )


def registry_meta() -> dict:
    if not REGISTRY.is_file():
        return {}
    with REGISTRY.open("rb") as handle:
        return tomllib.load(handle).get("meta") or {}


def repository() -> str:
    """``owner/name`` from CI or from the registry, used to expand gh: URLs."""
    return os.environ.get("GITHUB_REPOSITORY") or str(registry_meta().get("repository", ""))


def expand_source(url: str) -> str:
    """Expand ``gh:<tag>/<file>`` into a GitHub release download URL.

    Patch archives live as release assets, so adding a patch means uploading a
    ZIP and pointing the registry at it — no server, no bucket.
    """
    if not url.startswith("gh:"):
        return url
    repo = repository()
    if not repo:
        raise PatchError(
            "cannot expand a gh: archive URL without a repository; "
            "set [meta] repository = \"owner/name\" in patches/registry.toml "
            "or run inside GitHub Actions")
    rest = url[3:].lstrip("/")
    tag, _, name = rest.partition("/")
    if not name:
        name = f"{tag}.zip"
        tag = rest
    return f"https://github.com/{repo}/releases/download/{tag}/{name}"


def load_registry() -> dict[str, Patch]:
    if not REGISTRY.is_file():
        return {}
    with REGISTRY.open("rb") as handle:
        data = tomllib.load(handle)
    patches: dict[str, Patch] = {}
    for patch_id, raw in (data.get("patch") or {}).items():
        installer = None
        if isinstance(raw.get("installer"), dict):
            installer = InstallerOp(
                src=str(raw["installer"]["src"]),
                dest=str(raw["installer"]["dest"]),
            )
        patches[patch_id] = Patch(
            id=patch_id,
            title=str(raw.get("title", patch_id)),
            boot_impact=str(raw.get("boot_impact", "optional")),
            oem=tuple(str(item) for item in raw.get("oem", [])),
            devices=tuple(str(item) for item in raw.get("devices", [])),
            target=str(raw.get("target", "vendor")),
            files=tuple(_parse_file(entry, patch_id) for entry in raw.get("files", [])),
            installer=installer,
            props=tuple(
                PropOp(
                    key=str(entry["key"]),
                    value=str(entry["value"]),
                    partition=str(entry.get("partition", "vendor")),
                    replace=bool(entry.get("replace", True)),
                )
                for entry in raw.get("props", [])
            ),
            archive_url=str(raw.get("archive_url", "")),
            archive_sha256=_optional_hex(raw.get("archive_sha256")),
            archive_size=int(raw.get("archive_size", 0) or 0),
            notes=str(raw.get("notes", "")),
        )
    return patches


def select(profile) -> PatchSet:
    registry = load_registry()
    result = PatchSet(profile_id=profile.id)
    requested = list(profile.patches) + [p for p in profile.optional_patches if p not in profile.patches]
    for patch_id in requested:
        patch = registry.get(patch_id)
        if patch is None:
            result.unknown.append(patch_id)
            continue
        if not patch.applies(profile.oem, profile.device):
            result.filtered.append(patch_id)
            continue
        result.selected.append(patch)
    for patch in result.selected:
        if not patch.is_cached():
            result.missing.append(patch)
    return result


def _archive_member(archive: zipfile.ZipFile, name: str) -> str:
    candidates = [name, f"/{name}"]
    for candidate in candidates:
        if candidate in archive.namelist():
            return candidate
    for member in archive.namelist():
        if Path(member).name == Path(name).name and not member.endswith("/"):
            return member
    raise PatchError(f"{name} not found inside the patch archive")


def _obtain_archive(patch: Patch, *, allow_download: bool) -> Path:
    """Return a local patch archive, pulling it from the network or a share."""
    CACHE.mkdir(parents=True, exist_ok=True)
    archive = CACHE / f"{patch.id}.zip"

    def valid(path: Path) -> bool:
        if not path.is_file():
            return False
        if patch.archive_sha256 and digest(path) != patch.archive_sha256:
            log.warn(f"{path.name} does not match the pinned archive hash, discarding")
            path.unlink()
            return False
        return True

    if valid(archive):
        return archive

    # The repo is the primary source of truth: archives are committed so a build
    # never depends on a release asset that may have been deleted or re-uploaded.
    shared = ARCHIVES / f"{patch.id}.zip"
    if valid(shared):
        log.info(f"taking patch '{patch.id}' from the committed archive")
        shutil.copyfile(shared, archive)
        return archive

    if patch.archive_url:
        if not allow_download:
            raise PatchError(f"patch '{patch.id}' needs downloading but downloads are disabled")
        log.info(f"fetching patch '{patch.id}' from its archive")
        fetch.download(
            expand_source(patch.archive_url),
            archive,
            expected_size=patch.archive_size,
            expected_sha256=patch.archive_sha256,
        )
        return archive

    raise PatchError(
        f"patch '{patch.id}' is not usable and has no source:\n"
        f"  files missing: {', '.join(patch.verify_cached())}\n"
        f"  expected archive: {shared}\n"
        f"  or set archive_url + archive_sha256 in {REGISTRY}")


def _extract(patch: Patch, archive: Path) -> None:
    wanted = {op.src for op in patch.files}
    if patch.installer:
        wanted.add(patch.installer.src)
    with tempfile.TemporaryDirectory(prefix=f"patch-{patch.id}-") as tmp:
        tmpdir = Path(tmp)
        with zipfile.ZipFile(archive) as bundle:
            for name in sorted(wanted):
                member = _archive_member(bundle, name)
                target = tmpdir / Path(name).name
                with bundle.open(member) as source, target.open("wb") as output:
                    shutil.copyfileobj(source, output, 4 * 1024 * 1024)
        patch.store.mkdir(parents=True, exist_ok=True)
        for op in patch.files:
            shutil.copyfile(tmpdir / Path(op.src).name, patch.store / op.src)
        if patch.installer:
            shutil.copyfile(
                tmpdir / Path(patch.installer.src).name,
                patch.store / patch.installer.src,
            )


def ensure(patch: Patch, *, allow_download: bool = True) -> bool:
    """Materialise a patch in the local store. Returns True if it was fetched."""
    problems = patch.verify_cached()
    if not problems:
        return False
    if not allow_download:
        raise PatchError(f"patch '{patch.id}' needs to be fetched but downloads are disabled")

    archive = _obtain_archive(patch, allow_download=True)
    _extract(patch, archive)

    problems = patch.verify_cached()
    if problems:
        raise PatchError(f"patch '{patch.id}' failed verification: {', '.join(problems)}")
    log.ok(f"patch '{patch.id}' ready in {patch.store}")
    return True


def ensure_all(patch_set: PatchSet, *, allow_download: bool = True) -> None:
    for patch in patch_set.selected:
        ensure(patch, allow_download=allow_download)


def digest(path: Path) -> str:
    algorithm = hashlib.sha256()
    with path.open("rb") as handle:
        for block in iter(lambda: handle.read(4 * 1024 * 1024), b""):
            algorithm.update(block)
    return algorithm.hexdigest()


def pack(patch: Patch) -> tuple[Path, str]:
    """Bundle the local store into ``patches/archives/<id>.zip`` for hosting.

    Timestamps and attributes are fixed so packing the same store twice yields
    the same bytes (and therefore the same pinned hash).
    """
    problems = patch.verify_cached()
    if problems:
        raise PatchError(f"cannot pack '{patch.id}': {', '.join(problems)}")
    names = {op.src for op in patch.files}
    if patch.installer:
        names.add(patch.installer.src)
    ARCHIVES.mkdir(parents=True, exist_ok=True)
    archive = ARCHIVES / f"{patch.id}.zip"
    archive.unlink(missing_ok=True)
    with zipfile.ZipFile(archive, "w") as bundle:
        for name in sorted(names):
            info = zipfile.ZipInfo(Path(name).name, date_time=(2020, 1, 1, 0, 0, 0))
            info.compress_type = zipfile.ZIP_DEFLATED
            info.create_system = 3
            info.external_attr = 0o644 << 16
            with patch.store.joinpath(name).open("rb") as handle, \
                    bundle.open(info, "w") as dest:
                shutil.copyfileobj(handle, dest, 4 * 1024 * 1024)
    checksum = digest(archive)
    log.ok(f"packed {archive.name} ({archive.stat().st_size:,} bytes) sha256={checksum}")
    return archive, checksum
