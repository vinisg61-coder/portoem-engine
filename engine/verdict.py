"""Boot verdicts.

The rule is deliberately strict: a build is only called bootable when there is
hardware evidence for *that exact artifact hash*. Everything else is theory and
gets labelled as such.
"""

from __future__ import annotations

from dataclasses import dataclass, field

BOOT_VERIFIED = "BOOT-VERIFIED"
LIKELY_BOOTS = "LIKELY-BOOTS"
NEEDS_PATCHES = "NEEDS-PATCHES"
NO_KNOWN_FIX = "NO-KNOWN-FIX"
UNPROBED = "UNPROBED"

MEANING = {
    BOOT_VERIFIED: "this exact ZIP booted on hardware; hash is on record",
    LIKELY_BOOTS: "no blocking incompatibility found, but nobody booted this build yet",
    NEEDS_PATCHES: "blocking issues found, every one of them has a patch in the registry",
    NO_KNOWN_FIX: "blocking issues found and at least one has no known patch",
    UNPROBED: "the build was not probed, boot state is unknown",
}

ORDER = [BOOT_VERIFIED, LIKELY_BOOTS, NEEDS_PATCHES, NO_KNOWN_FIX, UNPROBED]


@dataclass(frozen=True)
class Finding:
    code: str
    severity: str  # blocker | warn | info
    title: str
    detail: str = ""
    patches: tuple[str, ...] = ()

    @property
    def blocking(self) -> bool:
        return self.severity == "blocker"

    def line(self) -> str:
        tag = {"blocker": "BLOCK", "warn": "WARN ", "info": "INFO "}[self.severity]
        suffix = f"  -> patch: {', '.join(self.patches)}" if self.patches else ""
        text = f"{tag} {self.code:<22} {self.title}{suffix}"
        if self.detail:
            text += f"\n            {self.detail}"
        return text


@dataclass
class Verdict:
    status: str
    reasons: list[str] = field(default_factory=list)
    findings: list[Finding] = field(default_factory=list)
    applied: list[str] = field(default_factory=list)
    uncovered: list[str] = field(default_factory=list)

    @property
    def bootable_claim(self) -> bool:
        return self.status == BOOT_VERIFIED

    @property
    def headline(self) -> str:
        return f"{self.status}: {MEANING[self.status]}"

    def render(self, width: int = 74) -> str:
        lines = ["", "=" * width, f" BOOT STATUS: {self.status}", f" {MEANING[self.status]}",
                 "=" * width]
        if self.findings:
            lines.append("")
            lines.append(" Findings")
            for finding in self.findings:
                lines.append("  " + finding.line())
        if self.applied:
            lines.append("")
            lines.append(" Patches: " + ", ".join(self.applied))
        if self.uncovered:
            lines.append("")
            lines.append(" Uncovered blockers: " + ", ".join(self.uncovered))
        if self.reasons:
            lines.append("")
            for reason in self.reasons:
                lines.append(" " + reason)
        lines.append("")
        return "\n".join(lines)


def compute(
    findings: list[Finding],
    *,
    applied: list[str] = (),
    profile=None,
    built_sha256: str = "",
    probed: bool = True,
) -> Verdict:
    applied = list(applied)
    blockers = [finding for finding in findings if finding.blocking]

    uncovered: list[Finding] = []
    for finding in blockers:
        if not finding.patches:
            uncovered.append(finding)
        elif not set(finding.patches) & set(applied):
            uncovered.append(finding)

    verdict = Verdict(
        status=UNPROBED,
        findings=findings,
        applied=applied,
        uncovered=[f"{f.code} ({f.title})" for f in uncovered],
    )

    if built_sha256 and profile is not None and profile.boot.matches(built_sha256):
        verdict.status = BOOT_VERIFIED
        verdict.reasons.append(
            f"hardware evidence on record from {profile.boot.verified_on or 'a previous run'}")
        if profile.boot.notes:
            verdict.reasons.append(f"notes: {profile.boot.notes}")
        return verdict

    if not probed:
        verdict.reasons.append("run `probe` (or `build`) to get a verdict")
        return verdict

    if not uncovered:
        verdict.status = LIKELY_BOOTS
        verdict.reasons.append("no blocking finding survived the compatibility probe")
        if blockers:
            verdict.reasons.append(
                f"{len(blockers)} blocker(s) were neutralised by applied patches")
        verdict.reasons.append("build this profile and flash it to promote the verdict to "
                               f"{BOOT_VERIFIED}")
        return verdict

    no_patch = [finding for finding in uncovered if not finding.patches]
    if no_patch:
        verdict.status = NO_KNOWN_FIX
        verdict.reasons.append(
            f"{len(no_patch)} blocker(s) have no patch in the registry")
    else:
        verdict.status = NEEDS_PATCHES
        suggestions = sorted({patch for finding in uncovered for patch in finding.patches})
        verdict.reasons.append("add these patches to the profile: " + ", ".join(suggestions))
    return verdict
