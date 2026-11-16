# portengine

Turn an OEM GSI (ColorOS, HyperOS, OriginOS, One UI…) into a flashable port for
one specific device — **entirely on GitHub Actions**, with an explicit boot
verdict and a downloadable patch catalog for when the GSI does not boot as-is.

This is the `cos17` workspace turned into an engine: what was code for one phone
became data plus a pipeline.

```
GSI direct link ──┐
donor ROM ────────┴─> probe ─> build ─> ZIP + BOOT-STATUS ─> release
                                    └─> patch catalog (applied on the way)
```

Everything that needs root, loop devices and tens of gigabytes happens on a
GitHub runner. Your machine is only used to edit a profile and push.

---

## Contents

- [Quick start](#quick-start)
- [Boot verdicts](#boot-verdicts)
- [Workflows](#workflows)
- [The release and artifact model](#the-release-and-artifact-model)
- [Flashing](#flashing)
- [The patch system](#the-patch-system)
- [Profiles](#profiles)
- [Compatibility probe](#compatibility-probe)
- [Build pipeline](#build-pipeline)
- [CLI reference](#cli-reference)
- [Repository layout](#repository-layout)
- [Limits and honest non-goals](#limits-and-honest-non-goals)
- [Troubleshooting](#troubleshooting)

---

## Quick start

1. **Fork or create** a repository from this one, named `portoem-engine`.
   This one lives at `vinisg61-coder/portoem-engine`; `patches/registry.toml`
   already points at it.
2. If you rename or fork it, edit `patches/registry.toml` →
   `[meta] repository = "you/portoem-engine"`.
   This only lets `gh:` URLs expand outside Actions; inside Actions
   `GITHUB_REPOSITORY` is used automatically.
3. Open **Actions → build → Run workflow** and fill in:

   | Input | What it means |
   |---|---|
   | `profile` | which TOML in `profiles/` to build |
   | `mode` | `probe` (diagnose only) or `build` (produce the package) |
   | `gsi_url` | override the GSI direct link for a one-off run |
   | `gsi_sha256` | pin the exact GSI, strongly recommended |
   | `donor_url` / `donor_sha256` | same, for the device ROM |
   | `publish` | upload the result as a GitHub release |
   | `release_tag` | defaults to `<profile>-<run number>` |

4. Read the **run summary**. It contains the verdict, the blocking findings and
   the SHA-256 of the artifact.
5. Download the artifact (or the release), flash it, and if it boots, record it
   with the **mark-verified** workflow. See [Boot verdicts](#boot-verdicts).

Nothing is downloaded, unpacked or flashed on your machine.

### Adding a new device or OEM

```toml
# profiles/<oem><version>-<device>.toml
id = "hyperos2-<device>"
oem = "hyperos"
oem_version = "2"
device = "<codename>"
patches = []

[gsi]
name = "HyperOS 2 <build>"
url = "https://direct/link/to/GSI.zip"
size = 0
sha256 = ""            # pin after the first probe run
member = "system.img"
kind = "ext4"

[donor]
name = "device ROM"
device_assert = "<codename>"
url = "https://direct/link/to/ROM.zip"
sha256 = ""

[boot]
known_good_sha256 = []
```

Commit it, then run **build** with `mode = probe`. The probe writes the
compatibility findings to the run summary and to the `reports-*` artifact, which
tells you which patches the port needs before you spend hours on a build.

---

## Boot verdicts

The ZIP name carries the state, and every build also writes
`*.BOOT-STATUS.txt` and `*.BOOT-STATUS.json` next to it.

| Status | Meaning |
|---|---|
| `BOOT-VERIFIED` | **this exact SHA-256** reached userspace on physical hardware |
| `LIKELY-BOOTS` | nothing blocking in the pre-flight, but nobody booted this build |
| `NEEDS-PATCHES` | blocking findings exist and the catalog has fixes → it lists the patch ids |
| `NO-KNOWN-FIX` | a blocking finding has no patch in the catalog |
| `UNPROBED` | the build was not probed |

The rule is strict on purpose. **Only `BOOT-VERIFIED` claims a boot.** Everything
else is labelled theory, because a clean pre-flight is not evidence.

### Closing the loop

`mark-verified` writes the artifact hash into the profile:

```toml
[boot]
known_good_sha256 = ["9f2c…"]
verified_on = "2026-11-16"
notes = "booted to the lock screen in 42 s on SM-A528B"
```

From then on, any build that reproduces those exact bytes is reported as
`BOOT-VERIFIED`, and any different build keeps its own honest verdict. Because
the archive is deterministic (fixed timestamps and attributes), a rebuild from
the same inputs lands on the same hash.

Record evidence through **Actions → mark-verified**, giving either the `sha256`
directly or a `release_tag`; the workflow reads the hash from the release
manifest, commits the profile, and the next CI run picks it up.

---

## Workflows

| Workflow | Trigger | What it does |
|---|---|---|
| `ci.yml` | push, PR | compiles, runs the unit tests, lints profiles and catalog, round-trips the patch archives, validates workflow YAML |
| `build.yml` | manual | fetch → probe → build → verify → (optionally) publish a release |
| `patches.yml` | manual, `patches-*` tags | repacks and publishes the patch catalog as release assets |
| `split-input.yml` | manual | splits an oversized GSI/donor into release volumes and prints the profile snippet |
| `mark-verified.yml` | manual | records a hardware boot hash into the profile and commits it |

`ci.yml` deliberately runs no root work and downloads nothing large, so it stays
fast and free.

---

## The release and artifact model

GitHub caps a release asset at **2 GiB**, and everything here is bigger:

| Artifact | Typical size |
|---|---|
| GSI archive | 3.0–3.5 GB |
| donor ROM | 2.0–2.5 GB |
| port ZIP | 2.5–3.5 GiB |
| GSI `system.img` (unpacked) | 6–8 GB |

So large files are **split into numbered volumes** plus a manifest:

```
COLOROS-17-A52SXQ-LIKELY-BOOTS.zip.part001
COLOROS-17-A52SXQ-LIKELY-BOOTS.zip.part002
COLOROS-17-A52SXQ-LIKELY-BOOTS.manifest.json
COLOROS-17-A52SXQ-LIKELY-BOOTS.BOOT-STATUS.txt
COLOROS-17-A52SXQ-LIKELY-BOOTS.BOOT-STATUS.json
```

The manifest holds the SHA-256 of the whole file and of every volume, plus the
`cat` command that reassembles them. `build.yml` uses `--split` when publishing,
and `fetch` reassembles and verifies `parts = [...]` before building, so a broken
upload is detected at download time rather than after flashing.

**End users** should follow the manifest and verify the hash of the reassembled
ZIP. **CI** only needs the profile to point at the volumes.

**Private repositories** keep working: release assets then require a token, so
`build.yml` exports `GH_TOKEN: ${{ github.token }}` for `fetch`. The engine
resolves the asset through the API (the plain download URL answers 404 for a
private asset) and drops the token as soon as GitHub redirects to storage.

### Getting a local-only ROM into CI

Both inputs — the GSI **and** the donor ROM — go through the same route. A
GSI usually has a public direct link, but downloading it on every run ties the
build to that host (SourceForge throttles, mirrors expire); publishing it once
makes builds depend only on GitHub.

Two supported routes:

1. **You have a URL** (vendor mirror, SourceForge, your own host): run
   **split-input** with that URL, a tag such as `gsi-coloros17` or
   `donor-a52sxq`, and `key` = the profile table. It downloads the archive on a
   runner, splits it, publishes the volumes and prints the `parts = [...]`
   block to paste into `[gsi]` or `[donor]`:

   ```sh
   gh workflow run split-input.yml \
     -f url=https://…/ColorOS-17-….zip \
     -f tag=gsi-coloros17 -f key=gsi \
     -f sha256=2842e697…ef64
   ```

   Or from the Actions tab: **split-input** -> **Run workflow**. The printed block
   goes into the profile verbatim; nothing else changes.
2. **The ROM is only local**: publish it once from any machine with a token —
   this uploads only, it does not build:

   ```sh
   GH_TOKEN=<token> python3 port.py upload /path/to/ROM.zip \
       --tag donor-a52sxq --split --repo you/portoem-engine
   ```

   It splits the archive into ≤1.9 GiB volumes, writes the manifest and prints
   the same `parts = [...]` block. No `gh` CLI and no Linux tools are needed;
   splitting is plain file I/O. After that the build runs entirely on GitHub.

`port.py download <url> --dir inputs/<tag>` is the piece `split-input` uses: it
resumes, falls back to mirrors, verifies the SHA-256 and prints the path as the
last line, so a shell can chain it.

`fetch` fails immediately when neither a donor URL nor donor volumes exist, so a
missing donor costs seconds instead of a 3.3 GB GSI download. The reference
profile pins the published donor volumes, so a plain dispatch of `build.yml`
works with no extra inputs.

### Flashing

The package is a **block-based OTA**, not a fastboot bundle: it contains
`<part>.new.dat.br` + `<part>.transfer.list` per dynamic partition, the device
images, and an `updater-script` that calls `update_dynamic_partitions` and
`block_image_update`. Flash it from a recovery that supports dynamic partitions
(TWRP, LineageOS recovery, or the vendor recovery of the donor device):

```sh
# 1. copy the ZIP to the phone, then in recovery: Apply update → From storage
#    or over USB:
adb sideload PORT-<profile>-<status>.zip
```

Notes that save a confusing hour:

* **The device images are for the donor device.** A port replaces `system`,
  `product`, `vendor` and `odm`; `boot`, `dtbo` and `vendor_boot` come from the
  donor ROM and only match that device. This is why `device_assert` in the
  profile must equal the phone you flash.
* **Verify before flashing.** Compare the ZIP against the published
  `.sha256`, and read the `.BOOT-STATUS.txt` sidecar: only `BOOT-VERIFIED`
  claims a hash booted on hardware.
* **`LIKELY-BOOTS` is an experiment, not a promise.** Keep a full backup of the
  current super/vendor partitions so you can roll back with fastboot.
* After the first boot, `first-boot` and `recovery-marker` only matter if you
  flashed a build that needed them — re-flashing the same ZIP is safe.

### Disk space

`ubuntu-latest` (Ubuntu 26.04 today) leaves ~47 GB free on `/` once the
preinstalled SDKs are deleted, and the build workspace lives in the checkout
(`work/`, `out/`, `inputs/`, `logs/`). No scratch volume is mounted: `/mnt` on
these runners is the same filesystem as `/`, so moving there saves nothing.

The directories honour environment overrides if you ever do need to relocate
them on a self-hosted runner:

```
PORTENGINE_WORK     scratch images
PORTENGINE_OUT      finished packages
PORTENGINE_INPUTS   downloaded GSI / donor
PORTENGINE_CACHE    downloaded patch archives
PORTENGINE_LOGS     logs
```

Recent `sudo` builds ignore `-E`, so workflows pass the variables a privileged
step actually needs with `sudo env VAR=value python3 port.py …`. Logging and
directory creation degrade to console/`best-effort` instead of failing when a
directory is owned by another user.

---

## The patch system

A patch is **data, not code**: exact files plus where they go, their mode, owner,
SELinux label, and the expected hash of the file being replaced — so it refuses
to apply to an unexpected base build.

```toml
[patch.refresh-rate]
title = "Expose the 120 Hz selector"
boot_impact = "optional"
oem = ["coloros"]
devices = ["a52sxq"]
target = "system"
archive_url = "gh:patches-v1/refresh-rate.zip"
archive_sha256 = "3ec131fc…"
archive_size = 390
files = [
    { src = "features-enabled.xml", dst = "system_ext/etc/permissions/com.oplus.features_config.xml",
      mode = 0o644, label = "system_file",
      sha256 = "e5664c9c…", replace = true, replaces_sha256 = "8c839a73…" },
]
```

### Resolution order

1. `patches/store/<id>/` — already unpacked and verified;
2. `patches/archives/<id>.zip` — **committed to this repository**;
3. `archive_url` — release asset, verified against `archive_sha256`.

The committed archive always wins over the network, so a build never depends on a
release asset that might have been deleted or re-uploaded.

### `boot_impact`

| Value | Meaning |
|---|---|
| `required` | the port does not boot without it |
| `recommended` | known breakage if missing |
| `optional` | cosmetic or feature level |

`oem` / `devices` filter a patch to the profiles it belongs to; an empty list
means "any". A Samsung-specific patch can therefore coexist with a Xiaomi
profile in one registry.

### Authoring a patch

```bash
# 1. put the files in patches/store/<id>/
port.py patches <profile> --pack     # deterministic ZIP + the exact TOML to paste
# 2. commit patches/archives/<id>.zip and the registry entry
```

Packing fixes timestamps and attributes, so the same store always produces the
same bytes and the same pinned hash. `ci.yml` re-packs the committed archives and
fails if they drift.

---

## Profiles

One TOML per `(OEM, device)` in `profiles/`. Everything device-specific lives
here; the engine has no hardcoded device knowledge.

```toml
id = "coloros17-a52sxq"
oem = "coloros"
oem_version = "17"
device = "a52sxq"
device_name = "Galaxy A52s 5G"
banner = "ColorOS 17 port - Galaxy A52s 5G"
patches = ["recovery-marker", "refresh-rate", "boot-bpf", "first-boot"]

[gsi]
name = "ColorOS 17 PLK110 (AxisGSI)"
url = "https://downloads.sourceforge.net/…/ColorOS-17-…-AxisGSI.zip"
mirrors = ["https://netix.dl.sourceforge.net/…/ColorOS-17-…-AxisGSI.zip"]
size = 3369547979
sha256 = "2842e697…ef64"
member = "system.img"
kind = "ext4"
product_candidates = ["system/product", "product"]

[donor]
name = "PixelOS 17 a52sxq"
device_assert = "a52sxq"
# set exactly one of these:
url = ""                 # direct link to the ROM
# parts = [              # …or volumes published by split-input / upload --split
#     "gh:donor-a52sxq/PixelOS…zip.part001",
#     "gh:donor-a52sxq/PixelOS…zip.part002",
# ]
dynamic = ["system", "product", "vendor", "odm"]
device_images = ["boot.img", "dtbo.img", "vendor_boot.img"]

[build]
ext4_features = "^orphan_file,^metadata_csum_seed,^has_journal"

[boot]
known_good_sha256 = []
verified_on = ""
notes = ""
```

| Key | Purpose |
|---|---|
| `patches` | patch ids applied in order |
| `gsi.url` / `gsi.parts` | direct link or release volumes |
| `gsi.sha256` / `gsi.size` | pin; a mismatch aborts before any unpacking |
| `gsi.member` | file inside the GSI ZIP (usually `system.img`) |
| `donor.device_assert` | the codename the donor ROM asserts on install |
| `donor.device_images` | images taken from the donor as-is (boot, dtbo, vendor_boot) |
| `build.ext4_features` | feature string applied when resizing/rebuilding ext4 |
| `boot.known_good_sha256` | hardware evidence; written by `mark-verified` |

`parts = [...]` on either table makes `fetch` download, concatenate and verify the
volumes instead of a single file.

---

## Compatibility probe

Two depths, both read-only.

**Quick** (`--quick`, no root): GSI payload, donor `pre-device`, dynamic
partitions, presence of boot images.

**Deep** (root, loop mounts):

| Check | Source |
|---|---|
| VNDK / vendor API level | `ro.vndk.version`, `ro.board.api_level` from GSI vs vendor |
| Required-but-missing HALs | GSI `compatibility_matrix.xml` vs vendor `manifest.xml` |
| SELinux compatibility | `system/etc/selinux/mapping/*.cil` |
| APEX surface | `system/apex/*` (flags the modern netd/BPF hazard) |
| OEM property contract | `ro.oplus.*`, `ro.miui.*`, … references in jars/APKs (`--props`) |
| product layout | real `/system/product` directory vs symlink |

Findings are classified `blocking` / `warning` / `info`. The verdict is computed
from them: blocking findings map to patches, or to `NO-KNOWN-FIX` when no patch
exists. The engine never invents a fix.

---

## Build pipeline

| Step | What happens |
|---|---|
| `extract` | pull the ext4 image out of the GSI ZIP |
| `split_product` | move `/system/product` to its own `product.img`, preserving uid/gid/mode/xattr/SELinux, and relink `/system/product → /product` |
| `build_vendor` | rebuild `vendor` / `odm` from the donor's transfer lists |
| `apply_patches` | mount rw, write files with exact metadata, run `e2fsck`, then **re-read and verify** content, mode, owner and label |
| `write_package` | recompute `super`, emit transfer lists, write the block-based OTA ZIP |
| `verify` | CRC, transfer-list coverage, partition integrity, optional full tree diff |
| `verdict` | SHA-256, compare with hardware evidence, write sidecars |

Every patch is verified after it is written. A patch that silently failed to apply
fails the build instead of producing a package that looks fine.

---

## CLI reference

The CLI exists for authors and for the workflows; the intended path is the
Actions UI. It requires Linux with root for anything that mounts an image.

```bash
port.py doctor      [--bootstrap]        # check/adjust the build environment
port.py new         --gsi-url … [--device …] [--donor-url …] [--patch id …]
port.py profiles                        # list profiles
port.py status      <profile>            # inputs, patches, last verdict
port.py lint        [--full]             # repo self-check (runs in CI)
port.py fetch       <profile> [--gsi-url …] [--donor-url …] [--from path]
port.py probe       <profile> [--quick] [--props]
port.py download    <url> [--dir DIR] [--sha256 …] [--mirror …]  # prints the path
port.py patches     <profile> [--list [--urls]] [--fetch] [--pack --tag patches-v1]
port.py build       <profile> [--props]
port.py verify      <pkg.zip> --profile <profile> [--full]
port.py publish     <pkg.zip> --tag <tag> [--split] [--repo owner/name]
port.py parts       <archive> --tag <tag> [--key donor|gsi] [--repo owner/name]
port.py upload      <file> --tag <tag> [--split] [--repo owner/name]
port.py mark-verified <profile> [pkg] [--sha256 …] [--notes …] [--date …]
```

`publish`, `parts` and `upload` use the `gh` CLI when it is installed and fall
back to the REST API otherwise, so a token in `GH_TOKEN` is enough. That is how a
local-only ROM gets published as release volumes without a build machine.

Exit codes: `0` success, `1` environment/tooling problem, `2` invalid input or a
blocking finding.

---

## Repository layout

```
port.py                    CLI entry point
run.sh                     tiny wrapper for a container/host
engine/
  paths.py                 workspace layout, honours PORTENGINE_* overrides
  profile.py               TOML profiles, input paths, parts support
  fetch.py                 resumable downloads, mirrors, SHA-256, volume assembly
  probe.py                 compatibility pre-flight
  verdict.py               boot status computation and rendering
  patches.py               registry, store/archive/release resolution, packing
  build.py                 the pipeline
  mount.py                 loop mounts, ext4 geometry, transfer lists, brotli
  ota.py                   block-based OTA writer
  verify.py                structural and full tree-diff verification
  doctor.py                environment check and bootstrap
  scaffold.py              profile generation, evidence recording
  publish.py               release publishing, splitting, manifests
  lint.py                  repository self-check
profiles/                  one TOML per (OEM, device)
patches/registry.toml      the patch catalog
patches/archives/          committed patch ZIPs (source of truth for CI)
patches/store/             unpacked working copies (gitignored)
tests/                     root-free unit tests (run by ci.yml)
.github/workflows/         ci, build, patches, split-input, mark-verified
```

---

## Limits and honest non-goals

- **The engine does not repair a GSI.** If the OEM framework cannot boot on the
  target, the probe diagnoses it and the catalog applies what exists. It does not
  invent a patch.
- **No kernel/eBPF automation.** The A52s `boot-bpf` patch is specific to a 5.4
  kernel with a modern tethering APEX; another device needs a different one.
- **Private-HAL features fall back.** Camera, display and charging features that
  depend on an OEM HAL degrade to a fallback; the engine does not fabricate HALs.
- **Widevine L1 / Play Integrity are lost by construction.**
- **Redistributing OEM `system` images violates copyright.** This is a personal
  and educational tool. Do not publish the ZIPs.

---

## Troubleshooting

| Symptom | Cause and fix |
|---|---|
| `doctor` fails on `brotli`/`resize2fs` | the runner image changed; the build workflow installs them, run `port.py doctor --bootstrap` |
| `fetch` fails with a size mismatch | the host served an HTML error page or an old file; re-run, or pin `sha256` |
| `gh:` URLs fail outside Actions | set `[meta] repository = "owner/name"` |
| `verify` reports transfer-list gaps | a patch wrote a file outside the mounted image; check the patch `dst` |
| Patch hash mismatch | the base build differs from the pinned `replaces_sha256`; this is intentional — a different base needs a different patch |
| Release upload is rejected for size | use `--split`; the cap is 2 GiB per asset |
| Artifact hash changes between runs | an input is not pinned; pin `gsi.sha256` and `donor.sha256` |
