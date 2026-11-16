"""Compatibility pre-flight.

Two levels:

``quick``  reads only ZIP metadata (no root, seconds) and checks that the donor
           targets this device, that every dynamic partition exists, and that the
           GSI payload is the expected member.

``deep``   mounts the real filesystems and compares what the OEM framework
           *requires* against what the donor vendor actually *provides*: VNDK
           level, VINTF HAL matrix, SELinux policy mappings, APEX payload, the
           OEM property contract and the eBPF/netd surface.

Findings feed the boot verdict. A finding that blocks boot but carries a patch
id turns the verdict into NEEDS-PATCHES instead of NO-KNOWN-FIX.
"""

from __future__ import annotations

import json
import os
import re
import shutil
import xml.etree.ElementTree as ET
from dataclasses import asdict, dataclass, field
from pathlib import Path
from zipfile import ZipFile

from . import log, mount
from .paths import build_work
from .verdict import Finding

DONOR_METADATA = "META-INF/com/android/metadata"
OP_LIST = "dynamic_partitions_op_list"

PROP_FILES = (
    "system/build.prop",
    "system/system_ext/etc/build.prop",
    "system/product/build.prop",
    "system/product/etc/build.prop",
    "product/build.prop",
    "product/etc/build.prop",
)
VENDOR_PROP_FILES = ("build.prop", "etc/build.prop")
FRAMEWORK_MATRIX = "system/etc/vintf/compatibility_matrix.xml"
FRAMEWORK_MANIFEST = "system/etc/vintf/manifest.xml"
VENDOR_MANIFESTS = ("etc/vintf/manifest.xml",)
SELINUX_MAPPING = "system/etc/selinux/mapping"

PROP_CONTRACT = re.compile(
    rb"\b(?:ro|persist)\.(?:oplus|oneplus|miui|coloros|realme|vivo|originos)\.[a-z0-9_.]{2,64}"
)
PROP_SCAN_SUFFIXES = (".jar", ".apk")
PROP_SCAN_LIMIT = 900 * 1024 * 1024


# ------------------------------------------------------------------- reading
def parse_props(path: Path) -> dict[str, str]:
    props: dict[str, str] = {}
    if not path.is_file():
        return props
    for line in path.read_text(errors="replace").splitlines():
        line = line.strip()
        if not line or line.startswith("#") or "=" not in line:
            continue
        key, _, value = line.partition("=")
        props[key.strip()] = value.strip()
    return props


def _merge_props(root: Path, names: tuple[str, ...]) -> dict[str, str]:
    merged: dict[str, str] = {}
    for name in names:
        merged.update(parse_props(root / name))
    return merged


def _strip_namespaces(tree: ET.ElementTree) -> None:
    for element in tree.iter():
        if isinstance(element.tag, str) and "}" in element.tag:
            element.tag = element.tag.split("}", 1)[1]


@dataclass
class HalRequirement:
    key: str
    kind: str
    optional: bool = False


@dataclass
class HalInventory:
    required: list[HalRequirement] = field(default_factory=list)
    provided: set[str] = field(default_factory=set)

    def missing(self) -> tuple[list[HalRequirement], list[HalRequirement]]:
        hard, soft = [], []
        for item in self.required:
            if item.key in self.provided:
                continue
            (soft if item.optional else hard).append(item)
        return hard, soft


def _hal_keys(xml_path: Path) -> list[HalRequirement]:
    if not xml_path.is_file():
        return []
    try:
        tree = ET.parse(xml_path)
    except ET.ParseError as error:
        log.warn(f"could not parse {xml_path.name}: {error}")
        return []
    _strip_namespaces(tree)
    root = tree.getroot()
    items: list[HalRequirement] = []
    for hal in root.iter("hal"):
        optional = (hal.get("optional") or "").lower() == "true"
        fqname = (hal.findtext("fqname") or "").strip()
        if fqname:
            # AIDL entries carry interface@version::IFoo/instance; the version
            # is negotiated at runtime, so compare on the stable part only.
            items.append(HalRequirement(f"aidl:{fqname.split('@')[0]}", "aidl", optional))
            continue
        name = (hal.findtext("name") or "").strip()
        if not name:
            continue
        versions = [(node.text or "").strip() for node in hal.findall("version")]
        if not versions:
            items.append(HalRequirement(f"hidl:{name}", "hidl", optional))
        for version in versions:
            major = version.split(".")[0]
            items.append(HalRequirement(f"hidl:{name}@{major}", "hidl", optional))
    return items


def _hal_inventory(matrix: list[Path], manifests: list[Path]) -> HalInventory:
    inventory = HalInventory()
    for path in matrix:
        inventory.required.extend(_hal_keys(path))
    for path in manifests:
        for item in _hal_keys(path):
            inventory.provided.add(item.key)
    return inventory


# -------------------------------------------------------------------- facts
@dataclass
class GsiFacts:
    sdk: str = ""
    release: str = ""
    vndk: str = ""
    fingerprint: str = ""
    build_date: str = ""
    security_patch: str = ""
    product_path: str = ""
    product_is_symlink: bool = False
    apexes: list[str] = field(default_factory=list)
    mappings: list[str] = field(default_factory=list)
    required_hals: list[dict] = field(default_factory=list)
    props: dict[str, str] = field(default_factory=dict)
    prop_contract_missing: int = 0
    prop_contract_samples: list[str] = field(default_factory=list)


@dataclass
class DonorFacts:
    sdk: str = ""
    vndk: str = ""
    board_api: str = ""
    build_date: str = ""
    security_patch: str = ""
    fingerprint: str = ""
    provided_hals: list[str] = field(default_factory=list)
    props: dict[str, str] = field(default_factory=dict)
    super_limit: int = 0
    partitions: list[str] = field(default_factory=list)


def _facts_path(profile_id: str, kind: str) -> Path:
    return build_work(profile_id) / f"{kind}-facts.json"


def save_facts(profile_id: str, kind: str, facts) -> Path:
    path = _facts_path(profile_id, kind)
    path.write_text(json.dumps(asdict(facts), indent=2), encoding="utf-8")
    return path


def load_facts(profile_id: str, kind: str):
    path = _facts_path(profile_id, kind)
    if not path.is_file():
        return None
    data = json.loads(path.read_text(encoding="utf-8"))
    return (GsiFacts if kind == "gsi" else DonorFacts)(**data)


# -------------------------------------------------------------------- quick
def quick(profile) -> list[Finding]:
    findings: list[Finding] = []
    gsi_path = profile.gsi_archive

    if gsi_path.is_file():
        with ZipFile(gsi_path) as archive:
            names = archive.namelist()
            if profile.gsi.member in names:
                size = archive.getinfo(profile.gsi.member).file_size
                findings.append(Finding(
                    "GSI_PAYLOAD", "info", "GSI payload present",
                    f"{profile.gsi.member}: {size:,} bytes inside {len(names)} entry ZIP"))
            elif any(name.endswith(".img") for name in names):
                findings.append(Finding(
                    "GSI_PAYLOAD", "warn", "GSI payload name differs",
                    f"expected {profile.gsi.member}, found {', '.join(names[:6])}"))
            else:
                findings.append(Finding(
                    "GSI_PAYLOAD", "blocker", "no partition image inside the GSI ZIP",
                    f"entries: {', '.join(names[:8])}"))
    else:
        findings.append(Finding("GSI_MISSING", "blocker", "GSI archive not downloaded",
                                str(gsi_path)))

    donor = profile.donor_archive
    if not donor.is_file():
        findings.append(Finding(
            "DONOR_MISSING", "blocker", "donor ROM not found",
            "set [donor] url (or parts) in the profile, or pass --donor-url; "
            "the split-input workflow publishes a local ROM as release volumes"))
        return findings

    with ZipFile(donor) as archive:
        names = set(archive.namelist())
        try:
            metadata = archive.read(DONOR_METADATA).decode(errors="replace")
        except KeyError:
            metadata = ""
        pre_device = ""
        for line in metadata.splitlines():
            if line.startswith("pre-device="):
                pre_device = line.split("=", 1)[1].strip()
        if pre_device and pre_device != profile.donor.device_assert:
            findings.append(Finding(
                "DONOR_DEVICE", "blocker", "donor targets a different device",
                f"package says {pre_device}, profile expects {profile.donor.device_assert}"))
        else:
            findings.append(Finding("DONOR_DEVICE", "info", "donor device assert matches",
                                    pre_device or "no pre-device in metadata"))

        absent = [part for part in profile.donor.dynamic
                  if f"{part}.transfer.list" not in names or f"{part}.new.dat.br" not in names]
        if absent:
            findings.append(Finding(
                "DONOR_PARTITIONS", "blocker", "donor lacks dynamic partitions",
                ", ".join(absent)))
        else:
            findings.append(Finding(
                "DONOR_PARTITIONS", "info", "donor has every needed partition",
                ", ".join(profile.donor.dynamic)))

        for image in profile.donor.device_images:
            if image not in names:
                findings.append(Finding("DONOR_IMAGE", "warn", f"{image} not in donor package",
                                        "the installer cannot write it"))
    return findings


# --------------------------------------------------------------------- deep
def _ensure_gsi_image(profile) -> Path:
    """Extract the inner ext4 image once and keep it in the work directory.

    The probe keeps its own pristine copy (``gsi.img``) so a later build can
    reuse it without unzipping the 6.5 GiB payload again, and so probing after a
    build still reads the untouched GSI.
    """
    work = build_work(profile.id)
    target = work / "gsi.img"
    if target.is_file():
        log.info(f"reusing {target.name}")
        return target
    source = profile.gsi_archive
    if not source.is_file():
        raise RuntimeError(f"GSI archive missing: {source}")
    log.info(f"extracting {profile.gsi.member} from {source.name} (this takes a while)")
    temp = target.with_suffix(".img.part")
    try:
        with ZipFile(source) as archive, archive.open(profile.gsi.member) as payload, \
                temp.open("wb") as output:
            shutil.copyfileobj(payload, output, 8 * 1024 * 1024)
        mount.filesystem_size(temp)
        temp.rename(target)
    finally:
        temp.unlink(missing_ok=True)
    return target


def _ensure_vendor_image(profile) -> Path:
    work = build_work(profile.id)
    target = work / "probe-vendor.img"
    if target.is_file():
        log.info(f"reusing {target.name}")
        return target
    log.info("reconstructing the donor vendor partition")
    with ZipFile(profile.donor_archive) as archive:
        mount.materialize(archive, "vendor", target)
    return target


def read_gsi_facts(system_image: Path, *, scan_props: bool = False) -> GsiFacts:
    facts = GsiFacts()
    with mount.image_mount(system_image) as root:
        facts.props = _merge_props(root, PROP_FILES)
        props = facts.props
        facts.sdk = props.get("ro.build.version.sdk", "")
        facts.release = props.get("ro.build.version.release", "")
        facts.vndk = props.get("ro.vndk.version", "")
        facts.fingerprint = (props.get("ro.system.build.fingerprint")
                             or props.get("ro.build.fingerprint", ""))
        facts.build_date = props.get("ro.build.date.utc", "")
        facts.security_patch = props.get("ro.build.version.security_patch", "")

        for candidate in ("system/product", "product"):
            path = root / candidate
            if path.exists():
                facts.product_path = candidate
                facts.product_is_symlink = path.is_symlink()
                break

        apex_dir = root / "system/apex"
        if apex_dir.is_dir():
            facts.apexes = sorted(p.name for p in apex_dir.iterdir()
                                  if p.suffix in {".apex", ".capex"})
        mapping_dir = root / SELINUX_MAPPING
        if mapping_dir.is_dir():
            facts.mappings = sorted(p.stem for p in mapping_dir.glob("*.cil")
                                    if p.stem.isdigit())
        facts.required_hals = [
            {"key": item.key, "kind": item.kind, "optional": item.optional}
            for item in _hal_keys(root / FRAMEWORK_MATRIX)
        ]
        if scan_props:
            missing, samples = _prop_contract(root, props)
            facts.prop_contract_missing = missing
            facts.prop_contract_samples = samples
    return facts


def _prop_contract(root: Path, known: dict[str, str]) -> tuple[int, list[str]]:
    """OEM properties the framework reads that nothing in the build defines."""
    found: set[bytes] = set()
    scanned = 0
    candidates: list[Path] = []
    for pattern in ("system/framework/*.jar", "system_ext/priv-app/**/*.apk",
                    "system/priv-app/**/*.apk"):
        candidates.extend(root.glob(pattern))
    for path in sorted(candidates, key=lambda item: item.stat().st_size):
        size = path.stat().st_size
        if scanned > PROP_SCAN_LIMIT:
            break
        if size > 120 * 1024 * 1024:
            continue
        try:
            data = path.read_bytes()
        except OSError:
            continue
        scanned += size
        found.update(PROP_CONTRACT.findall(data))
    defined = set(known)
    missing = sorted(name.decode() for name in found if name.decode() not in defined)
    return len(missing), missing[:12]


def read_donor_facts(vendor_image: Path) -> DonorFacts:
    facts = DonorFacts()
    with mount.image_mount(vendor_image, allow_padding=True) as root:
        facts.props = _merge_props(root, VENDOR_PROP_FILES)
        props = facts.props
        facts.sdk = props.get("ro.vndk.version", "") or props.get("ro.build.version.sdk", "")
        facts.vndk = props.get("ro.vndk.version", "")
        facts.board_api = props.get("ro.board.api_level", "")
        facts.build_date = props.get("ro.build.date.utc", "")
        facts.security_patch = props.get("ro.build.version.security_patch", "")
        facts.fingerprint = props.get("ro.vendor.build.fingerprint", "")
        inventory = _hal_inventory([], [root / name for name in VENDOR_MANIFESTS])
        facts.provided_hals = sorted(inventory.provided)
    return facts


def compare(gsi: GsiFacts, donor: DonorFacts, profile) -> list[Finding]:
    findings: list[Finding] = []

    findings.append(Finding(
        "GSI_IDENTITY", "info",
        f"{profile.gsi.name}",
        f"Android {gsi.release} (sdk {gsi.sdk}), vndk {gsi.vndk or 'n/a'}, "
        f"patch {gsi.security_patch or 'n/a'}"))
    findings.append(Finding(
        "DONOR_IDENTITY", "info", f"{profile.donor.name}",
        f"vendor api {donor.board_api or 'n/a'}, vndk {donor.vndk or 'n/a'}, "
        f"patch {donor.security_patch or 'n/a'}"))

    if gsi.product_path:
        state = "symlink" if gsi.product_is_symlink else "real directory"
        findings.append(Finding(
            "PRODUCT_LAYOUT", "info", f"product lives at /{gsi.product_path} ({state})",
            "the builder extracts it into its own partition and relinks /system/product"))
    else:
        findings.append(Finding(
            "PRODUCT_LAYOUT", "warn", "no product directory found in the GSI",
            "single-partition GSI: the builder will skip the product split"))

    gsi_vndk = _version_tuple(gsi.vndk)
    vendor_vndk = _version_tuple(donor.vndk or donor.board_api)
    if gsi_vndk and vendor_vndk and gsi_vndk > vendor_vndk:
        findings.append(Finding(
            "VNDK_TOO_OLD", "blocker",
            f"GSI needs VNDK {gsi.vndk}, donor vendor is {donor.vndk or donor.board_api}",
            "a vendor image one Treble level behind cannot satisfy the framework"))

    if gsi.mappings:
        findings.append(Finding(
            "SELINUX_POLICY", "info", "policy mappings " + ", ".join(gsi.mappings[-4:])))
    else:
        findings.append(Finding(
            "SELINUX_POLICY", "warn", "no versioned SELinux mappings in the GSI",
            "old vendor policy may fail to label OEM files"))

    required_hals = [HalRequirement(item["key"], item["kind"], item["optional"])
                     for item in gsi.required_hals]
    inventory = HalInventory(required=required_hals, provided=set(donor.provided_hals))
    hard, soft = inventory.missing()
    for item in hard[:12]:
        if item.kind == "hidl":
            findings.append(Finding(
                "HAL_MISSING", "blocker", f"vendor does not provide {item.key}",
                "the framework compatibility matrix requires it"))
        else:
            findings.append(Finding(
                "HAL_MISSING_AIDL", "warn", f"no proof the vendor serves {item.key}",
                "AIDL HALs are discovered at runtime, verify by booting"))
    if soft:
        findings.append(Finding(
            "HAL_OPTIONAL", "info", f"{len(soft)} optional HAL(s) absent",
            ", ".join(item.key for item in soft[:6])))

    if "com.android.tethering.apex" in gsi.apexes:
        findings.append(Finding(
            "BPF_NETD_RISK", "warn",
            "GSI ships a modern tethering APEX; netd/netbpfload may exceed the vendor kernel",
            "this is the single most common boot loop in OEM-on-AOSP ports",
            patches=("boot-bpf",)))

    if gsi.prop_contract_missing:
        findings.append(Finding(
            "PROP_CONTRACT", "warn",
            f"{gsi.prop_contract_missing} OEM propert(ies) read but never defined",
            "samples: " + ", ".join(gsi.prop_contract_samples[:6]),
            patches=()))

    total = sum(1 for finding in findings if finding.severity == "blocker")
    findings.append(Finding(
        "PROBE_SUMMARY", "info",
        f"{total} blocker(s), "
        f"{sum(1 for f in findings if f.severity == 'warn')} warning(s)"))
    return findings


def _version_tuple(value: str) -> tuple[int, ...]:
    parts = []
    for chunk in re.split(r"[._]", value or ""):
        if chunk.isdigit():
            parts.append(int(chunk))
    return tuple(parts)


def deep(profile, *, scan_props: bool = False) -> tuple[list[Finding], GsiFacts, DonorFacts]:
    log.step("probing the GSI")
    gsi_image = _ensure_gsi_image(profile)
    gsi = read_gsi_facts(gsi_image, scan_props=scan_props)
    save_facts(profile.id, "gsi", gsi)

    log.step("probing the donor vendor")
    vendor_image = _ensure_vendor_image(profile)
    donor = read_donor_facts(vendor_image)
    save_facts(profile.id, "donor", donor)

    findings = quick(profile) + compare(gsi, donor, profile)
    return findings, gsi, donor
