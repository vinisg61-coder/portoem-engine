"""Declarative build profiles.

A profile is the whole build as data: where the GSI comes from, which donor
ROM supplies the device side, which patches are applied, and what evidence
exists that the result boots. Adding a new OEM/device means adding a TOML
file, not editing engine code.
"""

from __future__ import annotations

import re
import tomllib
from dataclasses import dataclass, field
from pathlib import Path

from .paths import PROFILES

HEX64 = re.compile(r"^[0-9a-f]{64}$")


class ProfileError(ValueError):
    pass


@dataclass(frozen=True)
class Gsi:
    """The OEM userspace that gets ported."""

    name: str
    url: str
    sha256: str
    size: int = 0
    mirrors: tuple[str, ...] = ()
    member: str = "system.img"
    kind: str = "ext4"
    product_candidates: tuple[str, ...] = ("system/product", "product")
    local: str = ""
    parts: tuple[str, ...] = ()


@dataclass(frozen=True)
class Donor:
    """The device ROM that supplies vendor/odm/boot and the installer."""

    name: str
    device_assert: str
    url: str = ""
    sha256: str = ""
    size: int = 0
    dynamic: tuple[str, ...] = ("system", "product", "vendor", "odm")
    device_images: tuple[str, ...] = ("boot.img", "dtbo.img", "vendor_boot.img")
    local: str = ""
    parts: tuple[str, ...] = ()


@dataclass(frozen=True)
class BootRecord:
    """Hardware evidence. Only a matching build SHA counts as verified."""

    known_good_sha256: tuple[str, ...] = ()
    verified_on: str = ""
    notes: str = ""

    def matches(self, digest: str) -> bool:
        return bool(digest) and digest in self.known_good_sha256


@dataclass(frozen=True)
class Profile:
    id: str
    oem: str
    device: str
    path: Path
    gsi: Gsi
    donor: Donor
    patches: tuple[str, ...] = ()
    optional_patches: tuple[str, ...] = ()
    banner: str = ""
    boot: BootRecord = field(default_factory=BootRecord)
    oem_version: str = ""
    device_name: str = ""
    extra: dict = field(default_factory=dict)

    # ---------------------------------------------------------------- helpers
    @property
    def slug(self) -> str:
        version = f"{self.oem_version}" if self.oem_version else ""
        return "-".join(part for part in (self.oem, version, self.device) if part)

    @property
    def display_banner(self) -> str:
        return self.banner or f"{self.oem} {self.oem_version} port - {self.device}"

    def artifact_name(self, verdict: str) -> str:
        return f"{self.slug.upper()}-{verdict}.zip"

    # ------------------------------------------------------------ input paths
    def _input(self, explicit: str, url: str, fallback: str) -> Path:
        if explicit:
            return Path(explicit)
        from .paths import INPUTS

        folder = INPUTS / self.id
        if not url:
            # Nothing to derive a name from: never guess, or a donor would adopt
            # the GSI archive sitting next to it.
            return folder / fallback
        name = Path(url.split("?")[0]).name or fallback
        candidate = folder / name
        if not candidate.is_file() and folder.is_dir():
            # Adopt a single dropped-in archive instead of demanding the exact name.
            zips = sorted(item for item in folder.iterdir()
                          if item.is_file() and item.suffix.lower() == ".zip")
            if len(zips) == 1:
                return zips[0]
        return candidate

    @property
    def gsi_archive(self) -> Path:
        return self._input(self.gsi.local, self.gsi.url, f"{self.id}-gsi.zip")

    @property
    def donor_archive(self) -> Path:
        return self._input(self.donor.local, self.donor.url, f"{self.id}-donor.zip")


def _require(table: dict, key: str, where: str):
    if key not in table:
        raise ProfileError(f"{where}: missing required key '{key}'")
    return table[key]


def _hex(value: str, where: str) -> str:
    value = (value or "").strip().lower()
    if not value:
        return ""
    if not HEX64.match(value):
        raise ProfileError(f"{where}: sha256 must be 64 hex characters")
    return value


def load(path: str | Path) -> Profile:
    path = Path(path)
    if not path.is_file():
        candidate = PROFILES / (path.name if path.suffix else f"{path.name}.toml")
        if candidate.is_file():
            path = candidate
        else:
            raise ProfileError(f"profile not found: {path}")
    with path.open("rb") as handle:
        data = tomllib.load(handle)

    oem = str(_require(data, "oem", path.name))
    device = str(_require(data, "device", path.name))

    gsi_raw = data.get("gsi") or {}
    gsi = Gsi(
        name=str(gsi_raw.get("name", f"{oem} GSI")),
        url=str(gsi_raw.get("url", "")),
        sha256=_hex(str(gsi_raw.get("sha256", "")), f"{path.name} [gsi]"),
        size=int(gsi_raw.get("size", 0) or 0),
        mirrors=tuple(str(item) for item in gsi_raw.get("mirrors", [])),
        member=str(gsi_raw.get("member", "system.img")),
        kind=str(gsi_raw.get("kind", "ext4")),
        product_candidates=tuple(
            str(item) for item in gsi_raw.get("product_candidates", ("system/product", "product"))
        ),
        local=str(gsi_raw.get("local", "")),
        parts=tuple(str(item) for item in gsi_raw.get("parts", [])),
    )
    if not gsi.url and not gsi.sha256:
        raise ProfileError(f"{path.name}: gsi needs either a url or a sha256")

    donor_raw = data.get("donor") or {}
    donor = Donor(
        name=str(donor_raw.get("name", f"{device} donor")),
        device_assert=str(_require(donor_raw, "device_assert", f"{path.name} [donor]")),
        url=str(donor_raw.get("url", "")),
        sha256=_hex(str(donor_raw.get("sha256", "")), f"{path.name} [donor]"),
        size=int(donor_raw.get("size", 0) or 0),
        dynamic=tuple(str(item) for item in donor_raw.get("dynamic", ("system", "product", "vendor", "odm"))),
        device_images=tuple(
            str(item) for item in donor_raw.get("device_images", ("boot.img", "dtbo.img", "vendor_boot.img"))
        ),
        local=str(donor_raw.get("local", "")),
        parts=tuple(str(item) for item in donor_raw.get("parts", [])),
    )

    boot_raw = data.get("boot") or {}
    shas = boot_raw.get("known_good_sha256", [])
    if isinstance(shas, str):
        shas = [shas]
    boot = BootRecord(
        known_good_sha256=tuple(_hex(str(item), f"{path.name} [boot]") for item in shas if str(item).strip()),
        verified_on=str(boot_raw.get("verified_on", "")),
        notes=str(boot_raw.get("notes", "")),
    )

    return Profile(
        id=str(data.get("id") or path.stem),
        oem=oem,
        oem_version=str(data.get("oem_version", "")),
        device=device,
        device_name=str(data.get("device_name", "")),
        path=path.resolve(),
        gsi=gsi,
        donor=donor,
        patches=tuple(str(item) for item in data.get("patches", [])),
        optional_patches=tuple(str(item) for item in data.get("optional_patches", [])),
        banner=str(data.get("banner", "")),
        boot=boot,
        extra={key: value for key, value in data.items()
               if key not in {"id", "oem", "oem_version", "device", "device_name",
                              "gsi", "donor", "patches", "optional_patches", "banner", "boot"}},
    )


def all_profiles() -> list[Profile]:
    profiles = []
    for path in sorted(PROFILES.glob("*.toml")):
        try:
            profiles.append(load(path))
        except ProfileError:
            continue
    return profiles
