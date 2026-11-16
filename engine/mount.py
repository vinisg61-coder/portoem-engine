"""Linux primitives: loop mounts, ext4 geometry, transfer lists, brotli.

This module assumes a real Linux environment with root (or CAP_SYS_ADMIN).
Everything here is thin and explicit on purpose: a port build must fail loudly
when the filesystem, the tool or the permissions are not what we expect.
"""

from __future__ import annotations

import os
import shutil
import struct
import subprocess
import tempfile
import threading
from contextlib import contextmanager
from pathlib import Path
from zipfile import ZipFile

BLOCK = 4096


class LinuxError(RuntimeError):
    pass


# --------------------------------------------------------------------- shell
def run(*command, check: bool = True, capture: bool = False) -> subprocess.CompletedProcess:
    result = subprocess.run(
        [str(item) for item in command],
        check=False,
        capture_output=capture,
        text=True,
    )
    if check and result.returncode != 0:
        detail = (result.stderr or result.stdout or "").strip()
        raise LinuxError(f"command failed ({result.returncode}): {' '.join(map(str, command))}"
                         + (f"\n{detail}" if detail else ""))
    return result


def have(tool: str) -> bool:
    return shutil.which(tool) is not None


def require_root() -> None:
    if os.geteuid() != 0:
        raise LinuxError("this operation needs root (mount/loop devices); "
                         "run the engine with sudo or inside the WSL build distro")


def require_tools(*tools: str) -> None:
    missing = [tool for tool in tools if not have(tool)]
    if missing:
        raise LinuxError("missing tools: " + ", ".join(missing)
                         + "\n  run `port.py doctor --bootstrap` for the install command")


# ---------------------------------------------------------------------- ext4
def filesystem_size(image: Path, allow_padding: bool = False) -> int:
    """Size of the ext4 payload, ignoring trailing partition padding."""
    with image.open("rb") as data:
        data.seek(1024)
        header = data.read(1024)
    if header[56:58] != b"\x53\xef":
        raise LinuxError(f"{image.name} is not an ext4 image")
    blocks = struct.unpack_from("<I", header, 4)[0]
    if struct.unpack_from("<I", header, 96)[0] & 0x80:
        blocks |= struct.unpack_from("<I", header, 336)[0] << 32
    block_size = 1024 << struct.unpack_from("<I", header, 24)[0]
    size = blocks * block_size
    file_size = image.stat().st_size
    if (size <= 0 or size % BLOCK or file_size < size
            or (file_size != size and not (allow_padding and file_size > size))):
        raise LinuxError(f"unexpected ext4 size in {image.name}: {size:,} (file {file_size:,})")
    return size


def e2fsck(image: Path, *, repair: bool = False) -> None:
    flags = ["-f", "-p"] if repair else ["-f", "-n"]
    result = run("e2fsck", *flags, image, check=False, capture=True)
    expected = (0, 1) if repair else (0,)
    if result.returncode not in expected:
        raise LinuxError(f"e2fsck rejected {image.name} ({result.returncode})\n{result.stdout}")


def shrink_min(image: Path) -> int:
    e2fsck(image, repair=True)
    run("resize2fs", "-M", image)
    e2fsck(image)
    return filesystem_size(image)


# --------------------------------------------------------------------- mount
@contextmanager
def image_mount(image: Path, *, rw: bool = False, allow_padding: bool = False):
    """Mount an ext4 image read-only or read-write, and always unmount.

    ``allow_padding`` is accepted for symmetry with ``filesystem_size``: a
    physically larger partition with a smaller ext4 payload mounts fine, so the
    flag has no effect on the mount options.
    """
    del allow_padding
    require_root()
    options = "loop,nosuid,nodev,noexec" + ("" if rw else ",ro,noload")
    base = tempfile.gettempdir()
    os.makedirs(base, exist_ok=True)
    target = Path(tempfile.mkdtemp(prefix="portengine-mnt-", dir=base))
    try:
        run("mount", "-t", "ext4", "-o", options, image, target)
        try:
            yield target
        finally:
            run("umount", target)
    finally:
        try:
            target.rmdir()
        except OSError:
            pass


def tree(root: Path, prefix: str = "") -> dict[str, tuple[Path, os.stat_result]]:
    """Recursive listing with lstat metadata, skipping lost+found."""
    result: dict[str, tuple[Path, os.stat_result]] = {}
    for entry in os.scandir(root):
        if entry.name == "lost+found":
            continue
        rel = f"{prefix}{entry.name}"
        info = entry.stat(follow_symlinks=False)
        result[rel] = (Path(entry.path), info)
        if entry.is_dir(follow_symlinks=False):
            result.update(tree(Path(entry.path), f"{rel}/"))
    return result


# ----------------------------------------------------------------- transfer
def partition_sizes(base_zip: ZipFile) -> tuple[int, dict[str, int]]:
    lines = base_zip.read("dynamic_partitions_op_list").decode().splitlines()
    limit = next(int(line.split()[2]) for line in lines if line.startswith("add_group "))
    sizes = {
        line.split()[1]: int(line.split()[2])
        for line in lines
        if line.startswith("resize ")
    }
    return limit, sizes


def materialize(base_zip: ZipFile, part: str, target: Path) -> Path:
    """Rebuild a raw partition image from ``<part>.new.dat.br``."""
    require_tools("brotli")
    transfer = base_zip.read(f"{part}.transfer.list").decode().splitlines()
    _, sizes = partition_sizes(base_zip)
    if part not in sizes:
        raise LinuxError(f"partition {part} is not declared in dynamic_partitions_op_list")

    compressed = target.with_suffix(".br")
    with base_zip.open(f"{part}.new.dat.br") as source, compressed.open("wb") as out:
        shutil.copyfileobj(source, out, 4 * 1024 * 1024)
    try:
        with compressed.open("rb") as stdin, target.open("wb") as image:
            decoder = subprocess.Popen(["brotli", "-d", "-c"], stdin=stdin,
                                       stdout=subprocess.PIPE)
            assert decoder.stdout is not None
            image.truncate(sizes[part])
            for line in transfer[4:]:
                action, ranges = line.split()
                if action not in {"new", "zero", "erase"}:
                    raise LinuxError(f"unexpected operation in {part}: {line}")
                count, *bounds = map(int, ranges.split(","))
                if count != len(bounds) or count % 2:
                    raise LinuxError(f"invalid range list in {part}: {line}")
                for start, end in zip(bounds[::2], bounds[1::2]):
                    if not 0 <= start < end <= sizes[part] // BLOCK:
                        raise LinuxError(f"range outside {part}: {line}")
                    if action != "new":
                        continue
                    image.seek(start * BLOCK)
                    remaining = (end - start) * BLOCK
                    while remaining:
                        data = decoder.stdout.read(min(remaining, 4 * 1024 * 1024))
                        if not data:
                            raise LinuxError(f"truncated data for {part}")
                        image.write(data)
                        remaining -= len(data)
            if decoder.stdout.read(1) or decoder.wait():
                raise LinuxError(f"invalid brotli stream for {part}")
    finally:
        compressed.unlink(missing_ok=True)
    return target


def write_partition(zip_out: ZipFile, part: str, image: Path, *,
                    allow_padding: bool = False) -> int:
    """Write a full-image transfer list plus its brotli payload into the ZIP.

    ``allow_padding`` lets the ext4 filesystem be smaller than the image file
    (donor partitions are written at their declared size and usually carry
    trailing padding). Only the filesystem itself is packaged, because the
    transfer list declares exactly those blocks.
    """
    require_tools("brotli")
    blocks = filesystem_size(image, allow_padding=allow_padding) // BLOCK
    payload = blocks * BLOCK
    ranges = [f"new 2,{start},{min(start + 1024, blocks)}"
              for start in range(0, blocks, 1024)]
    zip_out.writestr(f"{part}.transfer.list",
                     "\n".join(["4", str(blocks), "0", "0", *ranges, ""]))
    zip_out.writestr(f"{part}.patch.dat", b"")
    if image.stat().st_size < payload:
        raise LinuxError(f"{part}: image is shorter than its declared blocks")
    info = zip_out.open(f"{part}.new.dat.br", "w", force_zip64=payload >= 2 ** 31)
    with info as dest, image.open("rb") as data:
        encoder = subprocess.Popen(["brotli", "-q", "3", "-c"],
                                   stdin=subprocess.PIPE, stdout=subprocess.PIPE)
        assert encoder.stdin is not None and encoder.stdout is not None

        def feed() -> None:
            remaining = payload
            try:
                while remaining > 0:
                    block = data.read(min(4 * 1024 * 1024, remaining))
                    if not block:
                        break
                    encoder.stdin.write(block)
                    remaining -= len(block)
            finally:
                encoder.stdin.close()

        supplier = threading.Thread(target=feed, daemon=True)
        supplier.start()
        shutil.copyfileobj(encoder.stdout, dest, 4 * 1024 * 1024)
        supplier.join()
        if encoder.wait():
            raise LinuxError(f"brotli failed for {part}")
    return blocks


def transfer_blocks(base_zip: ZipFile, part: str) -> tuple[int, int]:
    """Return (declared blocks, blocks filled by the payload) for a transfer list.

    Only ``new`` and ``zero`` operations carry data; ``erase`` marks ranges the
    installer may clear and legitimately starts anywhere (donor packages use it
    to punch holes), so it is validated but not counted.
    """
    lines = base_zip.read(f"{part}.transfer.list").decode().splitlines()
    if not lines or lines[0] != "4":
        raise LinuxError(f"unexpected transfer-list version for {part}: {lines[:1]}")
    declared = int(lines[1])
    covered = 0
    for line in lines[4:]:
        if not line.strip():
            continue
        fields = line.split()
        if len(fields) != 2:
            raise LinuxError(f"invalid operation for {part}: {line}")
        operation, extent = fields
        if operation not in ("new", "zero", "erase"):
            raise LinuxError(f"unknown operation '{operation}' for {part}: {line}")
        values = [int(piece) for piece in extent.split(",")]
        count, bounds = values[0], values[1:]
        if count != len(bounds) or count % 2:
            raise LinuxError(f"invalid extent list for {part}: {line}")
        for start, end in zip(bounds[::2], bounds[1::2]):
            if start < 0 or end <= start or end > declared:
                raise LinuxError(
                    f"{part}: extent {start}-{end} falls outside {declared:,} blocks")
            if operation != "erase":
                covered += end - start
    return declared, covered
