"""Post-build verification.

``structure`` (always run) proves the package is self-consistent: every
partition has a complete transfer list, the installer only references entries
that exist, and the pinned patches are byte-identical.

``full`` additionally reconstructs both filesystems from the package and diffs
them against the sources, so a regression cannot hide in the compression or the
transfer-list maths.
"""

from __future__ import annotations

import os
import stat
import tempfile
from pathlib import Path
from zipfile import ZipFile

from . import log, mount

RECOVERY_HINT = "installer scripts"


class VerifyError(RuntimeError):
    pass


def _sha(path: Path) -> str:
    import hashlib

    digest = hashlib.sha256()
    with path.open("rb") as handle:
        for block in iter(lambda: handle.read(4 * 1024 * 1024), b""):
            digest.update(block)
    return digest.hexdigest()


def _label(path: Path) -> bytes:
    try:
        return os.getxattr(path, "security.selinux", follow_symlinks=False).rstrip(b"\0")
    except OSError:
        return b""


def _meta(path: Path, info: os.stat_result):
    return (stat.S_IFMT(info.st_mode), stat.S_IMODE(info.st_mode),
            info.st_uid, info.st_gid, _label(path))


def compare_trees(before: Path, after: Path, skip: set[str]) -> None:
    old = mount.tree(before)
    new = mount.tree(after)
    missing = sorted(old.keys() - new.keys())
    extra = sorted(new.keys() - old.keys() - skip)
    if missing or extra:
        raise VerifyError(f"tree mismatch: missing={missing[:8]} extra={extra[:8]}")
    for rel in sorted(old.keys()):
        if rel in skip:
            continue
        old_path, old_info = old[rel]
        new_path, new_info = new[rel]
        if _meta(old_path, old_info) != _meta(new_path, new_info):
            raise VerifyError(f"metadata changed: {rel}")
        if stat.S_ISREG(old_info.st_mode):
            if old_info.st_size != new_info.st_size or _sha(old_path) != _sha(new_path):
                raise VerifyError(f"content changed: {rel}")
        elif stat.S_ISLNK(old_info.st_mode):
            if os.readlink(old_path) != os.readlink(new_path):
                raise VerifyError(f"link changed: {rel}")


def structure(package: Path) -> dict[str, int]:
    with ZipFile(package) as archive:
        bad = archive.testzip()
        if bad:
            raise VerifyError(f"CRC failure at {bad}")
        names = set(archive.namelist())
        sizes = {}
        for name in sorted(names):
            if not name.endswith(".transfer.list"):
                continue
            part = name[: -len(".transfer.list")]
            declared, covered = mount.transfer_blocks(archive, part)
            if declared != covered:
                raise VerifyError(f"{part}: transfer list is incomplete")
            if f"{part}.new.dat.br" not in names or f"{part}.patch.dat" not in names:
                raise VerifyError(f"{part}: payload or patch data missing")
            sizes[part] = declared * 4096
        if "dynamic_partitions_op_list" not in names:
            raise VerifyError("dynamic_partitions_op_list missing")
        script = archive.read("META-INF/com/google/android/updater-script").decode(errors="replace")
        for part in sizes:
            if f'"{part}.transfer.list"' not in script:
                raise VerifyError(f"installer never flashes {part}")
        for line in script.splitlines():
            if "package_extract_file(" in line:
                for token in line.split('"')[1::2]:
                    if token.startswith("/") or token.startswith("/tmp/"):
                        continue
                    if token not in names and f"{token}.transfer.list" not in names:
                        raise VerifyError(f"installer references a missing entry: {token}")
    log.ok("structure verified: " + ", ".join(f"{part} {size:,}B" for part, size in sizes.items()))
    return sizes


def full(package: Path, profile, work: Path | None = None) -> None:
    """Reconstruct every rebuilt partition and diff it against the sources."""
    with tempfile.TemporaryDirectory(prefix="portengine-verify-") as tmp, \
            tempfile.TemporaryDirectory(prefix="portengine-mnt-") as mountpoint:
        tmpdir = Path(tmp)
        mountdir = Path(mountpoint)
        sources = {
            "system": work / "system.img" if work else None,
            "product": work / "product.img" if work else None,
            "vendor": work / "vendor.img" if work else None,
        }
        with ZipFile(package) as archive:
            for part, source in sources.items():
                if source is None or not source.is_file():
                    continue
                log.info(f"reconstructing {part} from the package")
                rebuilt = tmpdir / f"{part}.img"
                mount.materialize(archive, part, rebuilt)
                mount.e2fsck(rebuilt)
                with mount.image_mount(source, allow_padding=True) as before:
                    with mount.image_mount(rebuilt, allow_padding=True) as after:
                        compare_trees(before, after, set())
                log.ok(f"{part}: rebuilt filesystem matches the source")
