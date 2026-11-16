"""Writing the flashable block-based OTA package."""

from __future__ import annotations

import hashlib
import shutil
from copy import copy
from dataclasses import dataclass, field
from pathlib import Path
from zipfile import ZIP_STORED, ZipFile

from . import log
from .mount import write_partition

UPDATER = "META-INF/com/google/android"


@dataclass
class PackagePlan:
    """Everything the installer needs, independent of where it came from."""

    partitions: list[tuple[str, Path]] = field(default_factory=list)
    device_images: list[str] = field(default_factory=list)
    super_limit: int = 0
    group: str = "samsung_dynamic_partitions"
    partition_sizes: dict[str, int] = field(default_factory=dict)
    banner: str = ""
    header_asserts: list[str] = field(default_factory=list)
    extra_entries: list[tuple[str, Path]] = field(default_factory=list)
    install_hooks: list[str] = field(default_factory=list)

    def ops_list(self) -> str:
        ops = ["remove_all_groups", f"add_group {self.group} {self.super_limit}"]
        ops += [f"add {name} {self.group}" for name, _ in self.partitions]
        ops += [f"resize {name} {self.partition_sizes[name]}" for name, _ in self.partitions]
        return "\n".join(ops) + "\n"

    def script(self) -> str:
        lines = list(self.header_asserts)
        lines += [
            f'ui_print("{self.banner}");',
            'assert(update_dynamic_partitions(package_extract_file("dynamic_partitions_op_list"), '
            'package_extract_file("unsparse_super_empty.img")));',
        ]
        for name, _ in self.partitions:
            lines += [
                f'ui_print("Installing {name}");',
                f'assert(block_image_update(map_partition("{name}"), '
                f'package_extract_file("{name}.transfer.list"), "{name}.new.dat.br", '
                f'"{name}.patch.dat"));',
            ]
        for image, device in zip(self.device_images, self.device_paths()):
            lines.append(f'assert(package_extract_file("{image}", "{device}"));')
        lines += self.install_hooks
        lines.append("set_progress(1.0);")
        return "\n".join(lines) + "\n"

    def device_paths(self) -> list[str]:
        known = {
            "boot.img": "/dev/block/bootdevice/by-name/boot",
            "dtbo.img": "/dev/block/by-name/dtbo",
            "vendor_boot.img": "/dev/block/by-name/vendor_boot",
            "recovery.img": "/dev/block/bootdevice/by-name/recovery",
        }
        return [known.get(name, f"/dev/block/by-name/{Path(name).stem}") for name in self.device_images]


def copy_entry(base: ZipFile, result: ZipFile, name: str) -> None:
    old = base.getinfo(name)
    with base.open(old) as source, result.open(
        copy(old), "w", force_zip64=old.file_size >= 2 ** 31
    ) as dest:
        shutil.copyfileobj(source, dest, 4 * 1024 * 1024)


def write_package(
    base_path: Path,
    out_path: Path,
    plan: PackagePlan,
    *,
    passthrough: set[str],
    rewritten: set[str],
) -> str:
    """Build the OTA ZIP. Returns the SHA-256 of the finished package."""
    temporary = out_path.with_suffix(".zip.part")
    temporary.unlink(missing_ok=True)
    out_path.parent.mkdir(parents=True, exist_ok=True)
    updater = f"{UPDATER}/updater-script"
    try:
        with ZipFile(base_path) as base, ZipFile(temporary, "x", compression=ZIP_STORED) as result:
            result.writestr(updater, plan.script())
            result.writestr("dynamic_partitions_op_list", plan.ops_list())
            for name, source in plan.extra_entries:
                result.write(source, name)
            for name in sorted(passthrough):
                copy_entry(base, result, name)
            for name, image in plan.partitions:
                log.info(f"packaging {name} ({plan.partition_sizes[name]:,} bytes)")
                write_partition(result, name, image, allow_padding=True)
            for name in sorted(rewritten):
                copy_entry(base, result, name)
        with ZipFile(temporary) as check:
            bad = check.testzip()
            if bad:
                raise RuntimeError(f"ZIP CRC failure at {bad}")
        digest = hashlib.sha256()
        with temporary.open("rb") as handle:
            for block in iter(lambda: handle.read(8 * 1024 * 1024), b""):
                digest.update(block)
        temporary.replace(out_path)
        return digest.hexdigest()
    finally:
        temporary.unlink(missing_ok=True)
