#!/usr/bin/env python3
"""portengine - turn an OEM GSI into a device port, with an honest boot verdict.

Designed to run inside GitHub Actions (see .github/workflows/build.yml), where a
runner provides Linux, root and loop devices. It also runs on any Linux host:

    sudo python3 port.py doctor
    python3 port.py new --gsi-url "<direct link>" --donor-url "<direct link>"
    python3 port.py fetch  coloros17-a52sxq
    sudo python3 port.py probe coloros17-a52sxq --props
    sudo python3 port.py build coloros17-a52sxq
"""

from __future__ import annotations

import argparse
import json
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))

from engine import build as buildlib
from engine import doctor, fetch, log, patches as patchlib, probe, profile as profilelib
from engine import gh as ghlib
from engine import lint as lintlib
from engine import publish as publishlib
from engine import scaffold, verify as verifylib, verdict as verdictlib
from engine.paths import INPUTS, OUT, build_work, ensure_dirs


def _profile(identifier: str):
    return profilelib.load(identifier)


def _report(findings, *, applied=(), profile=None, digest="", probed=True) -> verdictlib.Verdict:
    result = verdictlib.compute(findings, applied=list(applied), profile=profile,
                                built_sha256=digest, probed=probed)
    log.block(result.render())
    return result


# ------------------------------------------------------------------- commands
def cmd_doctor(args) -> int:
    return 0 if doctor.check(bootstrap=args.bootstrap) else 1


def cmd_new(args) -> int:
    path = scaffold.create(
        gsi_url=args.gsi_url,
        device=args.device,
        donor_zip=args.donor_zip,
        donor_url=args.donor_url,
        donor_sha256=args.donor_sha256,
        oem=args.oem,
        version=args.version,
        gsi_sha256=args.gsi_sha256,
        gsi_size=args.gsi_size,
        patches=tuple(args.patch),
        profile_id=args.id,
        force=args.force,
    )
    log.ok(f"profile written: {path}")
    log.info(f"next: python3 port.py fetch {path.stem}")
    return 0


def cmd_lint(args) -> int:
    return 0 if lintlib.check(full=args.full) else 1


def cmd_profiles(args) -> int:
    for item in profilelib.all_profiles():
        status = "verified" if item.boot.known_good_sha256 else "unproven"
        log.info(f"{item.id:<28} {item.slug:<28} {status:<10} {len(item.patches)} patch(es)")
    return 0


def cmd_fetch(args) -> int:
    profile = _profile(args.profile)
    url = args.gsi_url or profile.gsi.url
    sha256 = args.gsi_sha256 or profile.gsi.sha256
    if not (url or profile.gsi.parts or args.from_path):
        log.fail("the profile has no GSI URL or volumes; pass --gsi-url")
        return 2
    if args.device and args.device != profile.device:
        log.warn(f"profile targets {profile.device}, --device says {args.device}")

    # Fail before downloading several gigabytes: a donor is mandatory and CI has
    # no local files unless the profile points at a URL or at release volumes.
    donor_known = bool(profile.donor.parts or args.donor_url
                       or profile.donor.url or profile.donor_archive.is_file())
    if not donor_known:
        log.fail("no donor ROM available to the build\n"
                 "  set [donor] url (or parts) in the profile, or pass --donor-url\n"
                 "  to publish a local ROM once, run the split-input workflow")
        return 2

    target = profile.gsi_archive
    if args.from_path:
        log.step(f"adopting an existing GSI: {args.from_path}")
        fetch.copy_local(Path(args.from_path), target, expected_sha256=sha256)
        if not sha256:
            log.warn("no pinned SHA-256: pin one with --gsi-sha256 for reproducible builds")
    elif profile.gsi.parts:
        log.step(f"GSI -> {target} ({len(profile.gsi.parts)} volumes)")
        fetch.download_parts(
            tuple(patchlib.expand_source(url) for url in profile.gsi.parts),
            target,
            expected_size=profile.gsi.size,
            expected_sha256=sha256,
        )
    else:
        log.step(f"GSI -> {target}")
        fetch.download(
            url,
            target,
            expected_size=profile.gsi.size,
            expected_sha256=sha256,
            mirrors=profile.gsi.mirrors,
        )

    donor = profile.donor_archive
    donor_url = args.donor_url or profile.donor.url
    donor_sha256 = args.donor_sha256 or profile.donor.sha256
    if profile.donor.parts:
        log.step(f"donor -> {donor} ({len(profile.donor.parts)} volumes)")
        fetch.download_parts(
            tuple(patchlib.expand_source(item) for item in profile.donor.parts),
            donor,
            expected_size=profile.donor.size,
            expected_sha256=profile.donor.sha256,
        )
    elif donor_url:
        log.step(f"donor -> {donor}")
        fetch.download(donor_url, donor,
                       expected_size=profile.donor.size,
                       expected_sha256=donor_sha256)
    elif donor.is_file():
        log.ok(f"donor already on disk: {donor}")
    else:
        log.warn("no donor URL, no parts and no local donor ZIP: the build will fail")

    patch_set = patchlib.select(profile)
    if patch_set.missing:
        log.step(f"fetching {len(patch_set.missing)} patch archive(s)")
        patchlib.ensure_all(patch_set)
    log.ok("inputs ready")
    return 0


def cmd_probe(args) -> int:
    profile = _profile(args.profile)
    findings = probe.quick(profile)
    if not args.quick:
        deep, _gsi, _donor = probe.deep(profile, scan_props=args.props)
        findings = deep
    patch_set = patchlib.select(profile)

    log.rule()
    result = _report(findings, applied=patch_set.ids, profile=profile, probed=True)
    (build_work(profile.id) / "probe-result.json").write_text(json.dumps({
        "status": result.status,
        "patches": patch_set.ids,
        "uncovered": result.uncovered,
        "findings": [{"code": f.code, "severity": f.severity, "title": f.title,
                      "detail": f.detail, "patches": list(f.patches)} for f in findings],
    }, indent=2), encoding="utf-8")
    return 0 if result.status in (verdictlib.BOOT_VERIFIED, verdictlib.LIKELY_BOOTS) else 2


def cmd_patches(args) -> int:
    profile = _profile(args.profile)
    patch_set = patchlib.select(profile)
    if patch_set.unknown:
        log.fail("unknown patches: " + ", ".join(patch_set.unknown))
        return 2
    if patch_set.filtered:
        log.warn("filtered out for this oem/device: " + ", ".join(patch_set.filtered))

    registry = patchlib.load_registry()
    if args.list:
        for patch in registry.values():
            marker = "selected" if patch.id in patch_set.ids else "        "
            cache = "cached" if patch.is_cached() else "remote" if patch.archive_url else "absent"
            log.info(f"{marker} {patch.id:<20} {patch.boot_impact:<12} {cache:<7} {patch.title}")
            if getattr(args, "urls", False):
                source = (patchlib.expand_source(patch.archive_url)
                          if patch.archive_url else "(committed archive only)")
                log.info(f"{'':<34}{source}")
        return 0

    if args.pack:
        tag = args.tag or "patches-v1"
        for patch in patch_set.selected:
            archive, checksum = patchlib.pack(patch)
            log.info(f'  archive_url = "gh:{tag}/{archive.name}"')
            log.info(f'  archive_sha256 = "{checksum}"')
            log.info(f"  archive_size = {archive.stat().st_size}")
        log.ok(f"commit patches/archives and upload the ZIPs to a release tagged '{tag}'")
        return 0

    for patch in patch_set.selected:
        problems = patch.verify_cached()
        log.info(f"{patch.id:<20} {patch.boot_impact:<12} "
                 f"{'ok' if not problems else ', '.join(problems)}")
    if args.fetch and patch_set.missing:
        patchlib.ensure_all(patch_set)
    log.ok(f"{len(patch_set.selected)} patch(es) selected for {profile.id}")
    return 0


def cmd_mark_verified(args) -> int:
    profile = _profile(args.profile)
    if args.sha256:
        digest = args.sha256.strip().lower()
        if len(digest) != 64:
            log.fail("--sha256 must be 64 hex characters")
            return 2
        source = f"release artifact {digest[:12]}..."
    else:
        package = Path(args.package or "")
        if not package.is_file():
            log.fail(f"no such package: {package} (or pass --sha256)")
            return 2
        digest = patchlib.digest(package)
        source = package.name
    notes = args.notes or f"booted on hardware, recorded from {source}"
    try:
        scaffold.mark_verified(profile.path, digest, notes=notes, date=args.date)
    except ValueError as error:
        log.warn(str(error))
        return 0
    log.ok(f"{profile.id} now treats {digest[:16]}... as boot-verified")
    log.info("future builds with this exact hash report BOOT-VERIFIED")
    return 0


def cmd_upload(args) -> int:
    artifact = Path(args.artifact)
    if not artifact.is_file():
        log.fail(f"no such file: {artifact}")
        return 2
    if args.split or artifact.stat().st_size > publishlib.ASSET_LIMIT:
        log.step(f"splitting {artifact.name} ({artifact.stat().st_size:,} bytes)")
        result = publishlib.publish_parts(
            artifact, tag=args.tag, repo=args.repo, toml_key="parts")
        log.block(f"Paste this inside [{args.key}] in the profile:\n\n```toml\n"
                  + result["toml"] + "\n```")
        return 0
    try:
        uploaded = ghlib.publish_assets(
            [artifact], tag=args.tag,
            repo=args.repo or patchlib.repository(), notes=args.notes)
    except ghlib.GitHubError as error:
        log.fail(str(error))
        return 1
    log.ok("uploaded: " + ", ".join(uploaded))
    return 0


def cmd_publish(args) -> int:
    package = Path(args.package)
    if not package.is_file():
        log.fail(f"no such package: {package}")
        return 2
    result = publishlib.publish(
        package,
        tag=args.tag,
        split_large=args.split,
        repo=args.repo,
        notes_file=Path(args.notes_file) if args.notes_file else None,
    )
    log.block(json.dumps(result, indent=2))
    return 0


def cmd_parts(args) -> int:
    artifact = Path(args.artifact)
    if not artifact.is_file():
        log.fail(f"no such file: {artifact}")
        return 2
    result = publishlib.publish_parts(
        artifact,
        tag=args.tag,
        repo=args.repo,
        toml_key="parts",
    )
    log.block(json.dumps({k: v for k, v in result.items() if k != "toml"}, indent=2))
    log.block(f"\nPaste this inside [{args.key}] in the profile:\n\n```toml\n"
              + result["toml"] + "\n```")
    if args.emit:
        target = Path(args.emit)
        target.parent.mkdir(parents=True, exist_ok=True)
        target.write_text(result["toml"], encoding="utf-8")
    return 0


def cmd_download(args) -> int:
    """Download one archive and print the final path as the last stdout line."""
    name = args.name or Path(args.url.split("?")[0].rsplit("/", 1)[-1]).name
    if not name:
        log.fail("cannot infer a file name from the URL; pass --name")
        return 2
    dest = Path(args.dir) / name
    try:
        path = fetch.download(args.url, dest, expected_sha256=args.sha256,
                              mirrors=tuple(args.mirror))
    except fetch.DownloadError as error:
        log.fail(str(error))
        return 1
    log.ok(f"{path} ({path.stat().st_size:,} bytes)")
    log.block(str(path))
    return 0


def cmd_build(args) -> int:
    profile = _profile(args.profile)
    buildlib.build(profile, dry_run=args.dry_run, scan_props=args.props)
    return 0


def cmd_verify(args) -> int:
    package = Path(args.package)
    if not package.is_file():
        log.fail(f"no such package: {package}")
        return 2
    verifylib.structure(package)
    if args.full:
        profile = _profile(args.profile) if args.profile else None
        if profile is None:
            log.fail("--full needs --profile to know the sources")
            return 2
        verifylib.full(package, profile, build_work(profile.id))
    log.ok("verification passed")
    return 0


def cmd_status(args) -> int:
    profile = _profile(args.profile)
    work = build_work(profile.id)
    candidates = sorted(OUT.glob(f"{profile.slug.upper()}-*.zip"))
    print()
    log.step(f"profile {profile.id} ({profile.slug})")
    log.info(f"GSI      {profile.gsi.name}")
    log.info(f"         {profile.gsi_archive} "
             f"{'[present]' if profile.gsi_archive.is_file() else '[missing]'}")
    log.info(f"donor    {profile.donor.name}")
    log.info(f"         {profile.donor_archive} "
             f"{'[present]' if profile.donor_archive.is_file() else '[missing]'}")

    patch_set = patchlib.select(profile)
    log.info(f"patches  {', '.join(patch_set.ids) or 'none'}"
             + (f" (missing: {', '.join(p.id for p in patch_set.missing)})"
                if patch_set.missing else ""))

    result_file = work / "probe-result.json"
    if result_file.is_file():
        data = json.loads(result_file.read_text(encoding="utf-8"))
        log.info(f"probe    {data['status']}")
    else:
        log.info("probe    never run")

    if candidates:
        latest = max(candidates, key=lambda item: item.stat().st_mtime)
        sidecar = latest.with_suffix(".BOOT-STATUS.json")
        if sidecar.is_file():
            data = json.loads(sidecar.read_text(encoding="utf-8"))
            log.info(f"artifact {latest.name}")
            log.info(f"status   {data['status']} ({data['meaning']})")
            log.info(f"sha256   {data['sha256']}")
        else:
            log.info(f"artifact {latest.name} (no status sidecar)")
    else:
        log.info("artifact none built yet")
    print()
    return 0


# ----------------------------------------------------------------------- CLI
def main(argv: list[str] | None = None) -> int:
    try:
        sys.stdout.reconfigure(errors="replace")
    except AttributeError:
        pass

    parser = argparse.ArgumentParser(
        prog="port.py",
        description="OEM GSI -> device port, with a documented boot verdict")
    parser.add_argument("--log", default="", help="log file name tag")
    sub = parser.add_subparsers(dest="command", required=True)

    doctor_cmd = sub.add_parser("doctor", help="check the Linux build environment")
    doctor_cmd.add_argument("--bootstrap", action="store_true",
                            help="install missing tools with the host package manager")
    doctor_cmd.set_defaults(func=cmd_doctor)

    new_cmd = sub.add_parser("new", help="create a profile from a direct GSI link")
    new_cmd.add_argument("--gsi-url", required=True, help="direct download link for the GSI")
    new_cmd.add_argument("--device", default="", help="target device codename")
    new_cmd.add_argument("--donor-zip", default="", help="donor ROM already on disk")
    new_cmd.add_argument("--donor-url", default="", help="direct download link for the donor")
    new_cmd.add_argument("--donor-sha256", default="")
    new_cmd.add_argument("--gsi-sha256", default="", help="pin the GSI hash (recommended)")
    new_cmd.add_argument("--gsi-size", type=int, default=0)
    new_cmd.add_argument("--oem", default="", help="coloros, hyperos, originos, oneui...")
    new_cmd.add_argument("--version", default="")
    new_cmd.add_argument("--id", default="", help="profile id (default: oem+version-device)")
    new_cmd.add_argument("--patch", action="append", default=[], help="patch id to enable")
    new_cmd.add_argument("--force", action="store_true")
    new_cmd.set_defaults(func=cmd_new)

    sub.add_parser("profiles", help="list known profiles").set_defaults(func=cmd_profiles)

    lint_cmd = sub.add_parser("lint", help="check profiles, catalog and archives for consistency")
    lint_cmd.add_argument("--full", action="store_true",
                          help="also verify every unpacked patch store")
    lint_cmd.set_defaults(func=cmd_lint)

    fetch_cmd = sub.add_parser("fetch", help="download GSI, donor and missing patches")
    fetch_cmd.add_argument("profile")
    fetch_cmd.add_argument("--gsi-url", default="", help="override the profile URL")
    fetch_cmd.add_argument("--gsi-sha256", default="", help="override the pinned hash")
    fetch_cmd.add_argument("--device", default="", help="override the device codename")
    fetch_cmd.add_argument("--donor-url", default="", help="override the donor URL")
    fetch_cmd.add_argument("--donor-sha256", default="", help="pin the donor hash")
    fetch_cmd.add_argument("--from", dest="from_path", default="",
                           help="adopt an already-downloaded GSI instead of fetching it")
    fetch_cmd.set_defaults(func=cmd_fetch)

    probe_cmd = sub.add_parser("probe", help="compatibility pre-flight and boot verdict")
    probe_cmd.add_argument("profile")
    probe_cmd.add_argument("--quick", action="store_true", help="ZIP metadata only, no root")
    probe_cmd.add_argument("--props", action="store_true", help="scan the OEM property contract")
    probe_cmd.set_defaults(func=cmd_probe)

    patches_cmd = sub.add_parser("patches", help="list, inspect, pack and download patches")
    patches_cmd.add_argument("profile")
    patches_cmd.add_argument("--list", action="store_true", help="show the whole registry")
    patches_cmd.add_argument("--urls", action="store_true",
                             help="with --list, print the resolved download URL per patch")
    patches_cmd.add_argument("--fetch", action="store_true", help="download what is missing")
    patches_cmd.add_argument("--pack", action="store_true",
                             help="bundle each selected store into patches/archives")
    patches_cmd.add_argument("--tag", default="patches-v1",
                             help="release tag suggested in the printed snippet")
    patches_cmd.set_defaults(func=cmd_patches)

    mark_cmd = sub.add_parser("mark-verified",
                              help="record that a built artifact booted on hardware")
    mark_cmd.add_argument("profile")
    mark_cmd.add_argument("package", nargs="?", default="")
    mark_cmd.add_argument("--sha256", default="", help="record a hash without the file")
    mark_cmd.add_argument("--notes", default="")
    mark_cmd.add_argument("--date", default="")
    mark_cmd.set_defaults(func=cmd_mark_verified)

    publish_cmd = sub.add_parser("publish", help="upload a package as a GitHub release")
    publish_cmd.add_argument("package")
    publish_cmd.add_argument("--tag", required=True)
    publish_cmd.add_argument("--repo", default="", help="owner/name (default: the checkout)")
    publish_cmd.add_argument("--split", action="store_true",
                             help="split past 1.9 GiB into release-sized volumes")
    publish_cmd.add_argument("--notes-file", default="")
    publish_cmd.set_defaults(func=cmd_publish)

    parts_cmd = sub.add_parser("parts",
                               help="split an oversized input into release volumes")
    parts_cmd.add_argument("artifact")
    parts_cmd.add_argument("--tag", required=True)
    parts_cmd.add_argument("--repo", default="")
    parts_cmd.add_argument("--key", default="parts", help="profile key to emit (parts/gsi/donor)")
    parts_cmd.add_argument("--emit", default="",
                           help="write the TOML snippet to this file (for CI summaries)")
    parts_cmd.set_defaults(func=cmd_parts)

    download_cmd = sub.add_parser(
        "download", help="download a GSI/donor archive; the path is the last line")
    download_cmd.add_argument("url")
    download_cmd.add_argument("--dir", default=str(INPUTS), help="destination directory")
    download_cmd.add_argument("--name", default="", help="file name (default: from the URL)")
    download_cmd.add_argument("--sha256", default="", help="expected SHA-256 of the archive")
    download_cmd.add_argument("--mirror", action="append", default=[],
                              help="fallback URL, can be repeated")
    download_cmd.set_defaults(func=cmd_download)

    upload_cmd = sub.add_parser(
        "upload", help="upload a file to a release without the gh CLI")
    upload_cmd.add_argument("artifact")
    upload_cmd.add_argument("--tag", required=True)
    upload_cmd.add_argument("--repo", default="", help="owner/name (default: registry)")
    upload_cmd.add_argument("--split", action="store_true",
                            help="split past 1.9 GiB into volumes plus a manifest")
    upload_cmd.add_argument("--key", default="parts", help="profile key in the emitted snippet")
    upload_cmd.add_argument("--notes", default="")
    upload_cmd.set_defaults(func=cmd_upload)

    build_cmd = sub.add_parser("build", help="build the flashable port")
    build_cmd.add_argument("profile")
    build_cmd.add_argument("--dry-run", action="store_true")
    build_cmd.add_argument("--props", action="store_true", help="include the property contract scan")
    build_cmd.set_defaults(func=cmd_build)

    verify_cmd = sub.add_parser("verify", help="verify a built package")
    verify_cmd.add_argument("package")
    verify_cmd.add_argument("--profile", default="")
    verify_cmd.add_argument("--full", action="store_true",
                            help="reconstruct the filesystems and diff them")
    verify_cmd.set_defaults(func=cmd_verify)

    status_cmd = sub.add_parser("status", help="what is present, built and verified")
    status_cmd.add_argument("profile")
    status_cmd.set_defaults(func=cmd_status)

    args = parser.parse_args(argv)
    ensure_dirs()
    log.open_log(args.log or args.command)
    try:
        return args.func(args)
    except (buildlib.BuildError, patchlib.PatchError, profilelib.ProfileError,
            verifylib.VerifyError, FileNotFoundError, RuntimeError) as error:
        log.fail(str(error))
        return 1
    finally:
        log.close_log()


if __name__ == "__main__":
    raise SystemExit(main())
