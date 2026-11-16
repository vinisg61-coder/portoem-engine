"""Unit tests that need no root, no loop device and no large files.

Run with:

    python3 -m unittest discover -s tests -v

These cover the parts a build would otherwise only exercise after a 3 GB
download: profile parsing, the verdict rules, the patch catalog and the release
splitting logic.
"""

from __future__ import annotations

import hashlib
import io
import json
import os
import sys
import tempfile
import unittest
import zipfile
from dataclasses import replace
from pathlib import Path
from types import SimpleNamespace

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))

from engine import patches as patchlib  # noqa: E402
from engine import build as buildlib
from engine import fetch as fetchlib  # noqa: E402
from engine import mount as mountlib
from engine import profile as profilelib  # noqa: E402
from engine import publish as publishlib  # noqa: E402
from engine import verdict as verdictlib  # noqa: E402
from engine.verdict import Finding  # noqa: E402

PROFILE = "coloros17-a52sxq"


def _boot(hashes=(), notes="", verified_on=""):
    return SimpleNamespace(
        known_good_sha256=list(hashes),
        notes=notes,
        verified_on=verified_on,
        matches=lambda digest: digest in hashes,
    )


class ProfileTests(unittest.TestCase):
    def setUp(self):
        self.profile = profilelib.load(PROFILE)

    def test_reference_profile_parses(self):
        self.assertEqual(self.profile.id, PROFILE)
        self.assertEqual(self.profile.slug, "coloros-17-a52sxq")
        self.assertEqual(self.profile.device, "a52sxq")
        self.assertEqual(self.profile.gsi.member, "system.img")

    def test_every_selected_patch_exists(self):
        registry = patchlib.load_registry()
        missing = [item for item in self.profile.patches if item not in registry]
        self.assertEqual(missing, [])

    def test_donor_without_url_does_not_adopt_the_gsi(self):
        """Regression: the donor silently pointed at the GSI archive."""
        donorless = replace(self.profile,
                            donor=replace(self.profile.donor, url="", local="", parts=()))
        self.assertNotEqual(donorless.donor_archive, donorless.gsi_archive)
        self.assertTrue(donorless.donor_archive.name.endswith("-donor.zip"))

    def test_parts_survive_a_reload(self):
        self.assertEqual(self.profile.gsi.parts, ())
        self.assertEqual(len(self.profile.donor.parts), 2)
        self.assertTrue(all(item.startswith("gh:") for item in self.profile.donor.parts))


class VerdictTests(unittest.TestCase):
    def test_clean_probe_is_only_likely(self):
        result = verdictlib.compute([], probed=True)
        self.assertEqual(result.status, verdictlib.LIKELY_BOOTS)
        self.assertFalse(result.bootable_claim)

    def test_unprobed(self):
        result = verdictlib.compute([], probed=False)
        self.assertEqual(result.status, verdictlib.UNPROBED)

    def test_blocker_with_patch_is_needs_patches(self):
        finding = Finding("HAL_MISSING", "blocker", "missing HAL", patches=("some-patch",))
        result = verdictlib.compute([finding], applied=[], probed=True)
        self.assertEqual(result.status, verdictlib.NEEDS_PATCHES)
        self.assertEqual(result.uncovered, ["HAL_MISSING (missing HAL)"])

    def test_blocker_neutralised_by_an_applied_patch(self):
        finding = Finding("HAL_MISSING", "blocker", "missing HAL", patches=("p",))
        result = verdictlib.compute([finding], applied=["p"], probed=True)
        self.assertEqual(result.status, verdictlib.LIKELY_BOOTS)

    def test_blocker_without_patch_is_no_known_fix(self):
        finding = Finding("UNKNOWN", "blocker", "no idea")
        result = verdictlib.compute([finding], probed=True)
        self.assertEqual(result.status, verdictlib.NO_KNOWN_FIX)

    def test_matching_hash_is_boot_verified(self):
        digest = "a" * 64
        profile = SimpleNamespace(boot=_boot([digest], notes="booted", verified_on="2026-11-16"))
        result = verdictlib.compute([], profile=profile, built_sha256=digest, probed=True)
        self.assertEqual(result.status, verdictlib.BOOT_VERIFIED)
        self.assertTrue(result.bootable_claim)

    def test_different_hash_is_not_boot_verified(self):
        profile = SimpleNamespace(boot=_boot(["b" * 64]))
        result = verdictlib.compute([], profile=profile, built_sha256="c" * 64, probed=True)
        self.assertNotEqual(result.status, verdictlib.BOOT_VERIFIED)


class CatalogTests(unittest.TestCase):
    def test_registry_has_the_reference_patches(self):
        registry = patchlib.load_registry()
        for patch_id in ("boot-bpf", "first-boot", "recovery-marker", "refresh-rate"):
            self.assertIn(patch_id, registry)

    def test_committed_archives_match_their_pins(self):
        registry = patchlib.load_registry()
        for patch in registry.values():
            archive = patchlib.ARCHIVES / f"{patch.id}.zip"
            if not archive.is_file():
                continue
            self.assertEqual(patchlib.digest(archive), patch.archive_sha256, patch.id)
            self.assertEqual(archive.stat().st_size, patch.archive_size, patch.id)

    def test_gh_url_expansion(self):
        old = os.environ.get("GITHUB_REPOSITORY")
        os.environ["GITHUB_REPOSITORY"] = "someone/repo"
        try:
            expanded = patchlib.expand_source("gh:patches-v1/boot-bpf.zip")
        finally:
            if old is None:
                os.environ.pop("GITHUB_REPOSITORY", None)
            else:
                os.environ["GITHUB_REPOSITORY"] = old
        self.assertEqual(
            expanded,
            "https://github.com/someone/repo/releases/download/patches-v1/boot-bpf.zip")

    def test_plain_urls_are_untouched(self):
        url = "https://example.invalid/a.zip"
        self.assertEqual(patchlib.expand_source(url), url)

    def test_patch_filters(self):
        registry = patchlib.load_registry()
        boot_bpf = registry["boot-bpf"]
        self.assertTrue(boot_bpf.applies("coloros", "a52sxq"))
        self.assertFalse(boot_bpf.applies("hyperos", "a52sxq"))
        self.assertFalse(boot_bpf.applies("coloros", "other"))


class SplitTests(unittest.TestCase):
    def test_split_and_manifest_round_trip(self):
        old_limit = publishlib.ASSET_LIMIT
        publishlib.ASSET_LIMIT = 1000
        try:
            with tempfile.TemporaryDirectory() as tmp:
                package = Path(tmp) / "artifact.zip"
                payload = bytes(range(256)) * 10  # 2560 bytes -> 3 volumes
                package.write_bytes(payload)
                digest = hashlib.sha256(payload).hexdigest()

                parts = publishlib.split(package)
                self.assertEqual(len(parts), 3)
                self.assertEqual(b"".join(part.read_bytes() for part in parts), payload)

                manifest = publishlib._write_manifest(package, parts, digest)
                data = json.loads(manifest.read_text(encoding="utf-8"))
                self.assertEqual(data["sha256"], digest)
                self.assertEqual(data["size"], len(payload))
                self.assertEqual(len(data["parts"]), 3)
                self.assertTrue(data["reassemble"].startswith("cat "))
                for part in parts:
                    self.assertEqual(
                        hashlib.sha256(part.read_bytes()).hexdigest(),
                        next(item["sha256"] for item in data["parts"]
                             if item["name"] == part.name))
        finally:
            publishlib.ASSET_LIMIT = old_limit


class BuildSelectionTests(unittest.TestCase):
    """Selecting work for a partition must not touch the image or the disk."""

    def test_props_are_selected_for_their_own_partition(self):
        """Regression: an ``if`` before the ``for`` that binds the variable."""
        prop_patch = patchlib.Patch(
            id="props", title="sets a vendor prop", target="vendor",
            props=(patchlib.PropOp(key="persist.demo", value="1", partition="vendor"),
                   patchlib.PropOp(key="ro.demo", value="1", partition="system")))
        vendor = buildlib.apply_partition_patches(
            None, Path("unused.img"), "vendor", [prop_patch], dry_run=True)
        self.assertEqual(vendor, [])
        system = buildlib.apply_partition_patches(
            None, Path("unused.img"), "system", [prop_patch], dry_run=True)
        self.assertEqual(system, [])

    def test_a_patch_with_nothing_for_this_partition_is_skipped(self):
        plain = patchlib.Patch(id="plain", title="no work", target="system")
        self.assertEqual(
            buildlib.apply_partition_patches(
                None, Path("unused.img"), "vendor", [plain], dry_run=True), [])


class TransferListTests(unittest.TestCase):
    """Transfer-list validation, including the shapes real donor ROMs use."""

    def _zip(self, listing: str):
        handle = io.BytesIO()
        with zipfile.ZipFile(handle, "w") as archive:
            archive.writestr("vendor.transfer.list", listing)
        handle.seek(0)
        return zipfile.ZipFile(handle)

    def test_a_full_new_image_covers_every_block(self):
        listing = "4\n2048\n0\n0\nnew 2,0,1024\nnew 2,1024,2048\n"
        declared, covered = mountlib.transfer_blocks(self._zip(listing), "vendor")
        self.assertEqual((declared, covered), (2048, 2048))

    def test_donor_lists_with_erase_and_zero_are_accepted(self):
        """Regression: a donor list starting with `erase 4,174190,...`."""
        listing = ("4\n180000\n0\n0\n"
                   "erase 4,174190,176000,177000,178000\n"
                   "new 2,0,140000\n"
                   "zero 2,140000,180000\n")
        declared, covered = mountlib.transfer_blocks(self._zip(listing), "vendor")
        self.assertEqual((declared, covered), (180000, 180000))

    def test_a_short_list_is_reported(self):
        listing = "4\n2048\n0\n0\nnew 2,0,1024\n"
        declared, covered = mountlib.transfer_blocks(self._zip(listing), "vendor")
        self.assertEqual(declared, 2048)
        self.assertNotEqual(declared, covered)

    def test_an_extent_past_the_end_is_rejected(self):
        listing = "4\n1024\n0\n0\nnew 2,0,4096\n"
        with self.assertRaises(mountlib.LinuxError):
            mountlib.transfer_blocks(self._zip(listing), "vendor")


class DownloadTests(unittest.TestCase):
    """The download path used by ``split-input`` and by a plain build."""

    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.root = Path(self.tmp.name)
        self.source = self.root / "payload.zip"
        self.payload = bytes(range(256)) * 40
        self.source.write_bytes(self.payload)
        self.url = self.source.as_uri()
        self.digest = hashlib.sha256(self.payload).hexdigest()
        self.retries = fetchlib.RETRIES
        fetchlib.RETRIES = 1  # no backoff sleeps in the failure case

    def tearDown(self):
        fetchlib.RETRIES = self.retries
        self.tmp.cleanup()

    def test_copies_and_verifies(self):
        dest = self.root / "out" / "payload.zip"
        path = fetchlib.download(self.url, dest, expected_sha256=self.digest)
        self.assertEqual(path.read_bytes(), self.payload)
        self.assertFalse(dest.with_name(dest.name + ".part").exists())

    def test_a_complete_existing_file_is_reused(self):
        dest = self.root / "out" / "payload.zip"
        dest.parent.mkdir()
        dest.write_bytes(self.payload)
        path = fetchlib.download(self.url, dest, expected_sha256=self.digest)
        self.assertEqual(path.read_bytes(), self.payload)

    def test_a_bad_hash_is_rejected(self):
        dest = self.root / "out" / "payload.zip"
        with self.assertRaises(fetchlib.DownloadError):
            fetchlib.download(self.url, dest, expected_sha256="0" * 64)
        # The unverified payload must never be left behind under its real name.
        self.assertFalse(dest.exists())


if __name__ == "__main__":
    unittest.main()
