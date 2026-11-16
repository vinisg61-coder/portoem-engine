"""The build pipeline: GSI in, flashable port out.

Order matters and is deliberately boring:

1. verify inputs
2. extract the GSI payload and split ``product`` into its own partition
3. rebuild the donor's vendor/odm images
4. apply the profile's patches with per-file metadata verification
5. write the block-based OTA package
6. verify the package, compute the boot verdict, write the status sidecars
"""

from __future__ import annotations

import json
import os
import shutil
from pathlib import Path
from zipfile import ZipFile

from . import log, mount, patches as patchlib, probe, verdict as verdictlib
from .ota import UPDATER, PackagePlan, write_package
from .paths import OUT, build_work

DEFAULT_EXT4_FEATURES = "^orphan_file,^metadata_csum_seed,^has_journal"


class BuildError(RuntimeError):
    pass


# ---------------------------------------------------------------- input prep
def resolve_inputs(profile) -> tuple[Path, Path]:
    gsi = profile.gsi_archive
    donor = profile.donor_archive
    if not gsi.is_file():
        raise BuildError("GSI archive not found; run `port.py fetch %s` first" % profile.id)
    if not donor.is_file():
        raise BuildError(
            "donor ZIP not found; set [donor] url (or parts) in the profile, "
            "pass --donor-url, or publish it with `port.py upload --split`")
    return gsi, donor


def extract_gsi(profile, gsi_archive: Path) -> Path:
    work = build_work(profile.id)
    target = work / "system.img"
    if target.is_file():
        log.info(f"reusing extracted {target.name}")
        return target
    pristine = work / "gsi.img"
    if pristine.is_file():
        # The probe already unpacked the pristine image. Adopt it instead of
        # copying 6.5 GiB: the probe has finished, and a later standalone probe
        # simply re-extracts from the ZIP.
        log.step(f"adopting the pristine probe image as {target.name}")
        pristine.rename(target)
        return target
    log.step(f"extracting {profile.gsi.member} from {gsi_archive.name}")
    temp = target.with_suffix(".img.part")
    try:
        with ZipFile(gsi_archive) as archive, archive.open(profile.gsi.member) as payload, \
                temp.open("wb") as output:
            shutil.copyfileobj(payload, output, 8 * 1024 * 1024)
        mount.filesystem_size(temp)
        temp.rename(target)
    finally:
        temp.unlink(missing_ok=True)
    return target


def _copy_attrs(source: Path, target: Path) -> None:
    info = source.stat()
    os.chown(target, info.st_uid, info.st_gid)
    os.chmod(target, info.st_mode & 0o7777)
    for name in os.listxattr(target):
        if name not in os.listxattr(source):
            os.removexattr(target, name)
    for name in os.listxattr(source):
        os.setxattr(target, name, os.getxattr(source, name))
    os.utime(target, ns=(info.st_atime_ns, info.st_mtime_ns))


def split_product(profile, system_image: Path) -> Path | None:
    """Move an in-system product tree into its own ext4 partition."""
    product_image = build_work(profile.id) / "product.img"
    if product_image.is_file():
        log.info("reusing split product image")
        return product_image

    with mount.image_mount(system_image, rw=True) as root:
        found = None
        for candidate in profile.gsi.product_candidates:
            path = root / candidate
            if path.is_dir() and not path.is_symlink() and any(path.iterdir()):
                if any((path / name).is_file() for name in ("build.prop", "etc/build.prop")):
                    found = path
                    break
        if found is None:
            log.warn("no in-system product tree: nothing to split")
            return None

        relative = found.relative_to(root)
        log.step(f"splitting /{relative} into product.img")

        allocated = int(mount.run("du", "-sk", found, capture=True).stdout.split()[0])
        apparent = int(mount.run("du", "-skb", found, capture=True).stdout.split()[0])
        inodes = mount.run("find", found, "-print", capture=True).stdout.count("\n")
        with product_image.open("wb") as handle:
            handle.truncate((max(allocated, apparent) + 96 * 1024) * 1024)

        features = profile.extra.get("build", {}).get("ext4_features", DEFAULT_EXT4_FEATURES)
        mount.run("mke2fs", "-q", "-t", "ext4", "-b", "4096", "-m", "0",
                  "-N", str(inodes + 1024), "-O", features, "-L", "product", product_image)

        with mount.image_mount(product_image, rw=True) as target_root:
            flags = ("-aHAXS", "--numeric-ids")
            mount.run("rsync", *flags, f"{found}/", f"{target_root}/")
            _copy_attrs(found, target_root)
            diff = mount.run("rsync", *flags, "--dry-run", "--checksum", "--itemize-changes",
                             "--delete", "--exclude=/lost+found", f"{found}/", f"{target_root}/",
                             capture=True).stdout
            if diff.strip():
                raise BuildError(f"product copy is not faithful:\n{diff}")

        root_label = os.getxattr(found, "security.selinux")
        shutil.rmtree(found)
        # /product becomes the mount point; /system/product points at it.
        if not (root / relative).exists():
            (root / relative).symlink_to("/product")
            os.setxattr(root / relative, "security.selinux",
                        b"u:object_r:system_file:s0", follow_symlinks=False)
        outer = root / "product"
        if outer.is_symlink():
            outer.unlink()
        if not outer.exists():
            outer.mkdir(mode=0o755)
            os.setxattr(outer, "security.selinux", root_label)
        os.sync()

    log.info(f"system: {mount.shrink_min(system_image):,} bytes")
    log.info(f"product: {mount.shrink_min(product_image):,} bytes")
    return product_image


def build_vendor(profile, donor_zip: str) -> dict[str, Path]:
    """Reconstruct every donor partition the package has to ship.

    The op list removes all groups and re-adds only what we ship, so each
    dynamic partition must be present: silently omitting one would delete it,
    and copying the donor's triplet for an untouched one would ship its old
    layout anyway.
    """
    work = build_work(profile.id)
    images: dict[str, Path] = {}
    wanted = [name for name in profile.donor.dynamic
              if name not in ("system", "product")]
    for part in wanted:
        image = work / f"{part}.img"
        if image.is_file():
            images[part] = image
            continue
        pristine = work / f"probe-{part}.img"
        if pristine.is_file():
            log.info(f"adopting the pristine probe image as {image.name}")
            pristine.rename(image)
            images[part] = image
            continue
        log.step(f"reconstructing donor {part}")
        with ZipFile(donor_zip) as archive:
            mount.materialize(archive, part, image)
        images[part] = image
    return images


# ------------------------------------------------------------------- patches
def _set_attr(path: Path, op: patchlib.FileOp) -> None:
    os.chmod(path, op.mode)
    os.chown(path, op.uid, op.gid)
    os.setxattr(path, "security.selinux", op.selinux.encode())


def apply_partition_patches(profile, image: Path, part: str, selected: list[patchlib.Patch],
                            *, dry_run: bool = False) -> list[tuple[patchlib.FileOp, str]]:
    """Drop files into one partition. Returns (op, patch id) pairs applied."""
    work = [(patch, op) for patch in selected if patch.target == part for op in patch.files]
    props = [(patch, prop) for patch in selected
             for prop in patch.props if prop.partition == part]
    if not work and not props:
        return []

    for patch, op in work:
        source = patch.source(op.src)
        if not source.is_file():
            raise BuildError(f"patch {patch.id}: missing {source}")
        if op.sha256 and patchlib.digest(source) != op.sha256:
            raise BuildError(f"patch {patch.id}: {op.src} does not match its pinned SHA-256")

    if dry_run:
        for patch, op in work:
            log.info(f"would write /{op.dst} <- {patch.id}:{op.src}")
        return [(op, patch.id) for patch, op in work]

    size_before = mount.filesystem_size(image, allow_padding=(part in {"vendor", "odm"}))
    with mount.image_mount(image, rw=True, allow_padding=(part in {"vendor", "odm"})) as root:
        for patch, op in work:
            target = root / op.dst
            if target.exists() and not target.is_file():
                raise BuildError(f"{op.dst} exists and is not a regular file")
            if target.exists():
                if not op.replace:
                    raise BuildError(f"{op.dst} already exists (patch {patch.id})")
                if op.replaces_sha256 and patchlib.digest(target) != op.replaces_sha256:
                    raise BuildError(
                        f"{op.dst} does not match the expected base content (patch {patch.id})")
            if not target.parent.is_dir():
                raise BuildError(f"parent directory for {op.dst} does not exist")
            shutil.copyfile(patch.source(op.src), target)
            _set_attr(target, op)
            log.info(f"wrote /{op.dst} ({patch.id})")
        for patch, prop in props:
            _apply_prop(root, prop, patch.id)
        os.sync()

    mount.e2fsck(image)
    if mount.filesystem_size(image, allow_padding=(part in {"vendor", "odm"})) != size_before:
        raise BuildError(f"{part} partition size changed while patching")

    with mount.image_mount(image, allow_padding=(part in {"vendor", "odm"})) as root:
        for patch, op in work:
            target = root / op.dst
            info = target.stat()
            if patchlib.digest(target) != patchlib.digest(patch.source(op.src)):
                raise BuildError(f"{op.dst}: content mismatch after patching")
            if info.st_mode & 0o777 != op.mode or (info.st_uid, info.st_gid) != (op.uid, op.gid):
                raise BuildError(f"{op.dst}: mode/owner mismatch after patching")
            label = os.getxattr(target, "security.selinux").rstrip(b"\0").decode()
            if label != op.selinux:
                raise BuildError(f"{op.dst}: SELinux label is {label}, expected {op.selinux}")
    return [(op, patch.id) for patch, op in work]


def _apply_prop(root: Path, prop: patchlib.PropOp, patch_id: str) -> None:
    path = root / "build.prop"
    if not path.is_file():
        raise BuildError(f"no build.prop on the target of patch {patch_id}")
    lines = path.read_text(errors="replace").splitlines()
    replaced = False
    for index, line in enumerate(lines):
        if line.split("=", 1)[0].strip() == prop.key:
            if not prop.replace:
                return
            lines[index] = f"{prop.key}={prop.value}"
            replaced = True
    if not replaced:
        lines.append(f"{prop.key}={prop.value}")
    path.write_text("\n".join(lines) + "\n")
    log.info(f"prop {prop.key}={prop.value} ({patch_id})")


# ------------------------------------------------------------------- package
def donor_guards(donor_zip: Path) -> list[str]:
    with ZipFile(donor_zip) as archive:
        script = archive.read(f"{UPDATER}/updater-script").decode(errors="replace")
    guards = []
    for line in script.splitlines():
        stripped = line.strip()
        if not stripped.startswith("assert("):
            continue
        if "update_dynamic_partitions" in stripped or "block_image_update" in stripped:
            continue
        guards.append(stripped)
    return guards


def install_hooks(selected: list[patchlib.Patch]) -> tuple[list[str], list[tuple[str, Path]]]:
    hooks: list[str] = []
    entries: list[tuple[str, Path]] = []
    for patch in selected:
        if not patch.installer:
            continue
        source = patch.source(patch.installer.src)
        destination = patch.installer.dest
        temporary = "/tmp/" + Path(destination).name
        entries.append((destination, source))
        hooks += [
            f'assert(package_extract_file("{destination}", "{temporary}"));',
            f'assert(run_program("/sbin/sh", "{temporary}") == 0);',
        ]
        log.info(f"installer hook from {patch.id}: {destination}")
    return hooks, entries


def build(profile, *, dry_run: bool = False, scan_props: bool = False) -> Path:
    gsi_archive, donor_zip = resolve_inputs(profile)
    patch_set = patchlib.select(profile)
    if patch_set.unknown:
        raise BuildError("unknown patches in profile: " + ", ".join(patch_set.unknown))
    if patch_set.filtered:
        log.warn("patches skipped by oem/device filter: " + ", ".join(patch_set.filtered))

    log.step("resolving patches")
    patchlib.ensure_all(patch_set)

    log.step("compatibility pre-flight")
    findings = probe.deep(profile, scan_props=scan_props)[0]
    for finding in findings:
        if finding.severity != "info":
            log.warn(f"{finding.code}: {finding.title}")

    if dry_run:
        preview = verdictlib.compute(findings, applied=patch_set.ids,
                                     profile=profile, probed=True)
        log.step("dry run: plan resolved, nothing written")
        log.block(preview.render())
        log.info(f"next: sudo python3 port.py build {profile.id}")
        return Path()

    system_image = extract_gsi(profile, gsi_archive)
    product_image = split_product(profile, system_image)
    if product_image is None:
        raise BuildError(
            "this GSI keeps product inside system and has nothing to split; "
            "single-partition GSIs need a dedicated profile path (not implemented)")
    vendor_images = build_vendor(profile, donor_zip)

    log.step("applying patches")
    applied_ops: list[tuple[patchlib.FileOp, str]] = []
    applied_ops += apply_partition_patches(profile, product_image, "product",
                                           patch_set.selected, dry_run=dry_run)
    applied_ops += apply_partition_patches(profile, system_image, "system",
                                           patch_set.selected, dry_run=dry_run)
    for part, image in vendor_images.items():
        applied_ops += apply_partition_patches(profile, image, part,
                                               patch_set.selected, dry_run=dry_run)

    with ZipFile(donor_zip) as archive:
        limit, donor_sizes = mount.partition_sizes(archive)
        names = set(archive.namelist())
        op_lines = archive.read("dynamic_partitions_op_list").decode().splitlines()
        group = next((line.split()[1] for line in op_lines
                      if line.startswith("add_group ")), "samsung_dynamic_partitions")

    sizes = dict(donor_sizes)
    # Every partition whose image we build or patch is packaged from that image:
    # copying the donor's triplet instead would ship the unpatched vendor.
    partitions = [("system", system_image), ("product", product_image)]
    partitions += [(part, image) for part, image in vendor_images.items()]
    for name, image in partitions:
        sizes[name] = mount.filesystem_size(image, allow_padding=True)
    used = sum(sizes[name] for name, _ in partitions)
    if used > limit:
        raise BuildError(f"partitions need {used:,} bytes, super holds {limit:,}")

    hooks, hook_entries = install_hooks(patch_set.selected)
    plan = PackagePlan(
        partitions=partitions,
        device_images=[image for image in profile.donor.device_images if image in names],
        super_limit=limit,
        group=group,
        partition_sizes=sizes,
        banner=profile.display_banner,
        header_asserts=donor_guards(donor_zip),
        extra_entries=[("META-INF/com/android/metadata",
                        _write_metadata(profile))] + hook_entries,
        install_hooks=hooks,
    )

    # The donor's own triplets are dropped, not copied: these partitions are
    # regenerated from the images above (and the donor list may contain erase
    # ranges that no longer describe our layout).
    skip = {"dynamic_partitions_op_list", f"{UPDATER}/updater-script",
            "META-INF/com/android/metadata", "META-INF/com/android/metadata.pb"}
    skip |= {f"{part}.{suffix}" for part, _ in partitions
             for suffix in ("transfer.list", "new.dat.br", "patch.dat")}
    passthrough = {name for name in names if name not in skip}

    if dry_run:
        log.step("dry run: plan is valid, nothing written")
        log.info(f"partitions: {', '.join(name for name, _ in partitions)}")
        log.info(f"super: {used:,}/{limit:,} bytes")
        return Path()

    out_path = OUT / f"{profile.slug.upper()}.zip"
    out_path.unlink(missing_ok=True)
    log.step(f"writing {out_path.name}")
    digest = write_package(donor_zip, out_path, plan,
                           passthrough=passthrough, rewritten=set())

    final, final_digest = _finalise(profile, out_path, digest, patch_set, findings, applied_ops)
    return final


def _write_metadata(profile) -> Path:
    path = build_work(profile.id) / "metadata"
    path.write_text(f"ota-type=BLOCK\npre-device={profile.donor.device_assert}\n", encoding="ascii")
    return path


def _finalise(profile, out_path: Path, digest: str, patch_set, findings,
              applied_ops) -> tuple[Path, str]:
    log.step("verifying the package")
    _verify_structure(profile, out_path, patch_set)

    result = verdictlib.compute(
        findings,
        applied=patch_set.ids,
        profile=profile,
        built_sha256=digest,
        probed=True,
    )
    final = out_path.with_name(f"{profile.slug.upper()}-{result.status}.zip")
    if final != out_path:
        final.unlink(missing_ok=True)
        out_path.replace(final)

    (final.with_suffix(".zip.sha256")).write_text(f"{digest}  {final.name}\n", encoding="ascii")
    status_text = result.render()
    (final.with_suffix(".BOOT-STATUS.txt")).write_text(
        status_text
        + "\nArtifact: " + final.name
        + f"\nSHA-256: {digest}"
        + "\nProfile: " + profile.id
        + "\nPatches: " + (", ".join(patch_set.ids) or "none")
        + "\n", encoding="utf-8")
    (final.with_suffix(".BOOT-STATUS.json")).write_text(json.dumps({
        "profile": profile.id,
        "artifact": final.name,
        "sha256": digest,
        "status": result.status,
        "meaning": verdictlib.MEANING[result.status],
        "patches": patch_set.ids,
        "uncovered": result.uncovered,
        "findings": [{"code": f.code, "severity": f.severity, "title": f.title,
                      "detail": f.detail, "patches": list(f.patches)} for f in findings],
        "files": [{"dst": op.dst, "patch": pid} for op, pid in applied_ops],
    }, indent=2), encoding="utf-8")

    print(status_text)
    log.ok(f"{final.name} ({final.stat().st_size:,} bytes)")
    return final, digest


def _verify_structure(profile, package: Path, patch_set) -> None:
    with ZipFile(package) as archive:
        bad = archive.testzip()
        if bad:
            raise BuildError(f"ZIP CRC failure at {bad}")
        names = set(archive.namelist())
        for part in profile.donor.dynamic:
            for suffix in ("transfer.list", "new.dat.br", "patch.dat"):
                if f"{part}.{suffix}" not in names:
                    raise BuildError(f"package is missing {part}.{suffix}")
        for patch in patch_set.selected:
            if patch.installer and patch.installer.dest not in names:
                raise BuildError(f"installer script for {patch.id} is missing")
        for part in ("system", "product", "vendor", "odm"):
            if f"{part}.transfer.list" not in names:
                continue
            declared, covered = mount.transfer_blocks(archive, part)
            if declared != covered:
                raise BuildError(f"{part}: transfer list covers {covered:,} of {declared:,} blocks")
    log.ok("package structure is consistent")
