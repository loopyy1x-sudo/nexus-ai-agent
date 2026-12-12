#!/usr/bin/env python3
"""Mutation campaign for AUDIO-SURFACE-01 (audio ops on the creative surface).

Why this exists: a regression suite that stays GREEN after its invariant is
removed proves nothing.  Each probe below removes exactly ONE invariant — and
where an invariant is defended in more than one place it removes *all* the
defences, because a probe that only disables half a guard measures nothing.
The probe then runs the focused tests that are supposed to catch it and requires
a RED result.  The tree is restored byte-identically (verified by sha256) after
every probe.

Two entries in the mission's mutant list describe invariants that are *not*
implemented in this zone (attempt fencing and stale-takeover publication live in
``jobs/creative_render_publication.py`` / ``jobs/staging.py``).  They are
recorded as ``NOT_APPLICABLE`` with the reason and the tests that already own
them, and are reported separately — never counted as kills.

Usage:
    python scripts/creative_audio_surface_mutations.py            # run every probe
    python scripts/creative_audio_surface_mutations.py --list     # list probes
"""

from __future__ import annotations

import argparse
import ast
import hashlib
import os
import re
import shutil
import subprocess
import sys
from dataclasses import dataclass, field
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]

SURFACE = "src/nexus_ai_agent/bot/creative_surface.py"
WORKER = "src/nexus_ai_agent/creative/render_jobs.py"
HANDOFF = "src/nexus_ai_agent/nagar/creative/handoff.py"
GATE = "src/nexus_ai_agent/creative/artifact_download.py"
PASSPORT = "src/nexus_ai_agent/creative/artifact_passport.py"
API = "src/nexus_ai_agent/api/studio.py"

SURFACE_UNIT = "tests/unit/test_creative_audio_surface.py"
STUDIO_UNIT = "tests/unit/test_studio_audio_submission.py"
AUDIO_E2E = "tests/integration/test_creative_audio_render_e2e.py"
GATE_UNIT = "tests/unit/test_artifact_download_gates.py"
PASSPORT_UNIT = "tests/unit/test_artifact_verifier_passport.py"
DOWNLOAD_ROUTE = "tests/integration/test_studio_artifact_download.py"


@dataclass(frozen=True)
class Edit:
    """One textual replacement inside one file."""

    path: str
    old: str
    new: str


#: The gate's path pattern, in the two shapes M15 swaps between: the closed typed
#: suffix set, and the old MP4-only pattern.
_M15_OLD = (
    r'    r"^[A-Za-z0-9_][A-Za-z0-9_./-]{0,255}(?:" + "|".join('
    r'map(re.escape, ARTIFACT_SUFFIXES)) + r")$"'
)
_M15_NEW = r'    r"^[A-Za-z0-9_][A-Za-z0-9_./-]{0,255}\.mp4$"  # MUTANT: audio refused'


@dataclass(frozen=True)
class Probe:
    """One invariant, its mutation(s), and the test selection that must go RED."""

    name: str
    invariant: str
    edits: tuple[Edit, ...] = field(default=())
    tests: tuple[str, ...] = field(default=())
    not_applicable: str = ""


PROBES: tuple[Probe, ...] = (
    Probe(
        name="M1-drop-an-allowed-op",
        invariant="the surface must expose exactly the three engine-backed audio ops",
        edits=(
            Edit(
                SURFACE,
                "                AUDIO_DENOISE_SURFACE_OPERATION,\n            }\n        ),",
                "                # MUTANT: denoise dropped from the surface vocabulary\n"
                "            }\n        ),",
            ),
        ),
        tests=(SURFACE_UNIT,),
    ),
    Probe(
        name="M2-wrong-canonical-mapping",
        invariant="each surface op must map to its own canonical id",
        edits=(
            Edit(
                HANDOFF,
                "    AUDIO_BEATS_SURFACE_OPERATION: AUDIO_BEATS_OPERATION,",
                "    AUDIO_BEATS_SURFACE_OPERATION: AUDIO_NORMALIZE_OPERATION,  # MUTANT",
            ),
        ),
        tests=(STUDIO_UNIT, AUDIO_E2E),
    ),
    Probe(
        name="M3-skip-verify-staged-input",
        invariant="the staged bytes must be re-verified before any engine runs",
        edits=(
            Edit(
                WORKER,
                "        verify_staged_input(data, workspace)",
                "        pass  # MUTANT: fail-fast digest check removed",
            ),
            Edit(
                WORKER,
                "    if payload.input_sha256 is not None and source_sha != "
                'f"sha256:{payload.input_sha256}":',
                "    if False:  # MUTANT: branch-level digest check removed",
            ),
            Edit(
                WORKER,
                "    _verify_input_digest(destination, expected_sha256)",
                "    # MUTANT: the staged audio bytes are not re-verified",
            ),
            Edit(
                WORKER,
                "    _verify_input_digest(candidate, payload.input_sha256)",
                "    # MUTANT: the guarded input is not re-measured",
            ),
        ),
        tests=(AUDIO_E2E,),
    ),
    Probe(
        name="M4-skip-authorization-fence",
        invariant="schema-2 evidence without AUTHORIZED status must be refused",
        edits=(
            Edit(
                WORKER,
                '            if status != "AUTHORIZED":',
                "            if False:  # MUTANT: fail-closed authorization fence removed",
            ),
        ),
        tests=(AUDIO_E2E,),
    ),
    Probe(
        name="M5-widen-duration-cap",
        invariant="the Telegram duration cap is 30 s",
        edits=(
            Edit(
                SURFACE,
                "MAX_DURATION_US = 30_000_000",
                "MAX_DURATION_US = 300_000_000  # MUTANT: cap widened 10x",
            ),
        ),
        tests=(SURFACE_UNIT,),
    ),
    Probe(
        name="M6-widen-size-cap",
        invariant="the Telegram media cap is 50 MB",
        edits=(
            Edit(
                SURFACE,
                "MAX_MEDIA_BYTES = 50 * 1024 * 1024",
                "MAX_MEDIA_BYTES = 500 * 1024 * 1024  # MUTANT: cap widened 10x",
            ),
        ),
        tests=(SURFACE_UNIT,),
    ),
    Probe(
        name="M7-auto-confirm-normalize",
        invariant="normalize must never execute without the explicit confirm token",
        edits=(
            Edit(
                SURFACE,
                '            if not inputs.get("confirmed"):',
                "            if False:  # MUTANT: normalize auto-confirms",
            ),
        ),
        tests=(SURFACE_UNIT,),
    ),
    Probe(
        name="M8-fabricate-beats",
        invariant="beats.json must carry the measured tempo, never a constant",
        edits=(
            Edit(
                WORKER,
                '        "tempo_bpm": float(tempo_bpm),',
                '        "tempo_bpm": 96.0,  # MUTANT: fabricated constant',
            ),
        ),
        tests=(AUDIO_E2E,),
    ),
    Probe(
        name="M9-env-cwd-engine-roots",
        invariant="the engine roots must be job-scoped, never env/cwd-derived",
        edits=(
            Edit(
                WORKER,
                '        workspace_root=str(workspace / "audio_rt"),',
                '        workspace_root=str(Path.cwd() / ".nagar"),  # MUTANT: cwd-derived root',
            ),
        ),
        tests=(AUDIO_E2E,),
    ),
    Probe(
        name="M10-foreign-overwrite",
        invariant="an existing artifact must never be replaced",
        edits=(
            Edit(
                WORKER,
                "    if path.exists() or path.is_symlink():",
                "    if False:  # MUTANT: an existing artifact is replaced",
            ),
        ),
        tests=(AUDIO_E2E,),
    ),
    Probe(
        name="M11-hash-input-instead-of-output",
        invariant="the result digest must describe the published artifact",
        edits=(
            Edit(
                WORKER,
                '        "sha256": sha256_file(out_path),\n'
                '        "size_bytes": out_path.stat().st_size,\n'
                '        "duration_us": measured_duration_us,',
                '        "sha256": source_sha,  # MUTANT: input digest reported\n'
                '        "size_bytes": out_path.stat().st_size,\n'
                '        "duration_us": measured_duration_us,',
            ),
        ),
        tests=(AUDIO_E2E,),
    ),
    Probe(
        name="M12-media-kind-regression",
        invariant="audio dispatches must declare media_kind=audio",
        edits=(
            Edit(
                WORKER,
                '        media_kind="audio",\n    )',
                '        media_kind="video",  # MUTANT: media kind regressed\n    )',
            ),
            Edit(
                WORKER,
                'sha256=source_sha, media_kind="audio"',
                'sha256=source_sha, media_kind="video"  # MUTANT',
            ),
        ),
        tests=(AUDIO_E2E,),
    ),
    Probe(
        name="M13-drop-attempt-fencing",
        invariant="a stale attempt must not publish",
        not_applicable=(
            "NOT APPLICABLE IN THIS ZONE: the attempt fence and the attempt-scoped "
            "staging tree live in jobs/creative_render_publication.py and "
            "jobs/staging.py (outside creative-audio-surface). The audio branch only "
            "writes into the workspace it is handed and returns artifact_path/"
            "attempt-free evidence; it cannot publish. Owned by "
            "tests/integration/test_creative_render_publication*.py and the "
            "publication mutation campaign."
        ),
    ),
    Probe(
        name="M15-mp4-only-artifact-path",
        invariant="the download gate must accept exactly the closed typed suffix set",
        edits=(Edit(GATE, _M15_OLD, _M15_NEW),),
        tests=(GATE_UNIT, DOWNLOAD_ROUTE),
    ),
    Probe(
        name="M16-hardcoded-mp4-passport-name",
        invariant="the passport is derived from the artifact stem, never a hard-coded .mp4",
        edits=(
            Edit(
                GATE,
                "    suffix = artifact_path.suffix\n"
                "    stem = artifact_path.name[: -len(suffix)] if suffix else artifact_path.name",
                "    stem = artifact_path.name[: -len('.mp4')]  # MUTANT: hard-coded .mp4",
            ),
        ),
        tests=(GATE_UNIT, DOWNLOAD_ROUTE),
    ),
    Probe(
        name="M17-legacy-passport-accepts-any-suffix",
        invariant="a version 1/2 storyboard passport authorizes MP4 and nothing else",
        edits=(
            Edit(
                GATE,
                '        elif resolved.suffix != ".mp4":',
                "        elif False:  # MUTANT: a legacy passport speaks for any suffix",
            ),
        ),
        tests=(GATE_UNIT,),
    ),
    Probe(
        name="M18-shared-attempt-directory",
        invariant="the studio projection is attempt-scoped, never shared across attempts",
        edits=(
            Edit(
                WORKER,
                "    destination = _studio_projection_root("
                "root, job_component, component) / published.name",
                '    destination = root / "jobs" / job_component / published.name  # MUTANT',
            ),
        ),
        tests=(AUDIO_E2E,),
    ),
    Probe(
        name="M19-ignore-fence-before-projection",
        invariant="a lease that lapses before projection mints no download identity",
        edits=(
            Edit(
                WORKER,
                "    if callable(fence_check) and not fence_check():",
                "    if False:  # MUTANT: the post-publication fence is skipped",
            ),
        ),
        tests=(AUDIO_E2E,),
    ),
    Probe(
        name="M20-overwrite-foreign-bytes",
        invariant="a destination holding different bytes is refused, never overwritten",
        edits=(
            Edit(
                WORKER,
                "        if _bare_digest(sha256_file(destination)) != digest:\n"
                '            raise RuntimeError("publish: studio projection would '
                'overwrite foreign bytes")',
                "        if False:  # MUTANT: foreign bytes are overwritten\n"
                '            raise RuntimeError("publish: studio projection would '
                'overwrite foreign bytes")',
            ),
        ),
        tests=(AUDIO_E2E,),
    ),
    Probe(
        name="M21-passport-accepts-any-media-pair",
        invariant="the typed passport contract is closed: an unsupported pair is refused",
        edits=(
            Edit(
                PASSPORT,
                "    content_type = ARTIFACT_MEDIA_CONTRACT.get((artifact_kind, suffix))\n"
                "    if content_type is None:",
                "    content_type = ARTIFACT_MEDIA_CONTRACT.get(\n"
                '        (artifact_kind, suffix), "application/octet-stream"\n'
                "    )\n"
                "    if False:  # MUTANT: any pair is sealed",
            ),
        ),
        tests=(PASSPORT_UNIT, GATE_UNIT),
    ),
    Probe(
        name="M22-skip-content-type-check",
        invariant="a passport that lies about its content type is refused before any byte is read",
        edits=(
            Edit(
                PASSPORT,
                '        if declared != passport.get("content_type"):',
                "        if False:  # MUTANT: the sealed content type is not checked",
            ),
        ),
        tests=(PASSPORT_UNIT, GATE_UNIT),
    ),
    Probe(
        name="M23-media-derivation-ignores-kind",
        invariant="the download's media comes from the measured result, never a constant",
        edits=(
            Edit(
                GATE,
                '    kind = str(result.get("artifact_kind") or "")',
                '    return ("video/mp4", "storyboard.mp4")  # MUTANT: always video\n'
                '    kind = str(result.get("artifact_kind") or "")',
            ),
        ),
        tests=(GATE_UNIT,),
    ),
    Probe(
        name="M14-publish-after-stale-takeover",
        invariant="a worker superseded by a takeover must not publish",
        not_applicable=(
            "NOT APPLICABLE IN THIS ZONE: same layer as M13 — the publication "
            "callback compares the row's attempt with the job's current attempt "
            "before it moves bytes. Nothing in the audio branch participates in "
            "that decision; weakening it here would be a no-op mutant (a probe that "
            "cannot go RED is not evidence)."
        ),
    ),
)

#: pytest exits 4 on a *usage* error and 3 on an internal error; neither says
#: anything about a mutant, so both are hard failures of the campaign itself.
HARNESS_ERRORS = frozenset({3, 4})

INVALID_PROBE = "INVALID PROBE (mutant does not parse / collection error, not a kill)"

_TEST_TARGET = re.compile(r"^tests/[A-Za-z0-9_/]+(?:[A-Za-z0-9_]+)?\.py(?:::[A-Za-z0-9_\[\]]+)*$")


def _sha256(path: Path) -> str:
    return hashlib.sha256(path.read_bytes()).hexdigest()


def _parses(paths: tuple[Path, ...]) -> bool:
    for path in paths:
        try:
            ast.parse(path.read_text(encoding="utf-8"))
        except SyntaxError:
            return False
    return True


def _validate_test_selection(tests: tuple[str, ...]) -> None:
    problems: list[str] = []
    for target in tests:
        if not isinstance(target, str) or not target:
            problems.append(f"{target!r}: not a non-empty string")
        elif target != target.strip():
            problems.append(f"{target!r}: surrounding whitespace")
        elif os.path.isabs(target) or ".." in Path(target).parts:
            problems.append(f"{target!r}: absolute path or traversal")
        elif target.startswith("-"):
            problems.append(f"{target!r}: looks like a command-line option")
        elif any(ch in target for ch in ";|&$`><\n\r\x00"):
            problems.append(f"{target!r}: shell metacharacter")
        elif not _TEST_TARGET.match(target):
            problems.append(f"{target!r}: not a repository-relative test path")
    if problems:
        print("HARNESS ERROR: refusing an invalid test selection")
        for problem in problems:
            print(f"  {problem}")
        raise SystemExit(2)


def _run(tests: tuple[str, ...]) -> tuple[int, str, str]:
    _validate_test_selection(tests)
    environment = dict(os.environ)
    source = str(ROOT / "src")
    existing = environment.get("PYTHONPATH", "")
    environment["PYTHONPATH"] = source + (os.pathsep + existing if existing else "")
    completed = subprocess.run(
        [sys.executable, "-m", "pytest", "-q", "--tb=no", "-p", "no:cacheprovider", *tests],
        cwd=ROOT,
        env=environment,
        capture_output=True,
        text=True,
        shell=False,  # explicit: argv list, never a shell string
    )
    output = (completed.stdout or "") + (completed.stderr or "")
    lines = output.strip().splitlines()
    return completed.returncode, lines[-1] if lines else "(no output)", output


def _preflight(tests: tuple[str, ...]) -> None:
    code, summary, output = _run(tests)
    if code != 0:
        print(
            "PREFLIGHT FAILED: the unmutated tree is not green for this selection, "
            f"so any mutant verdict would be meaningless.\n  exit={code} {summary}"
        )
        # The captured output is the only place the failing ids and their reasons
        # appear (``--tb=no`` keeps the run cheap), so print its tail.
        for line in output.strip().splitlines()[-40:]:
            print(f"  | {line}")
        raise SystemExit(2)


def main() -> int:
    parser = argparse.ArgumentParser(description="AUDIO-SURFACE-01 mutation campaign")
    parser.add_argument("--list", action="store_true", help="list probes and exit")
    parser.add_argument("--only", default="", help="run only probes whose name starts with this")
    args = parser.parse_args()

    if args.list:
        for probe in PROBES:
            print(f"{probe.name}: {probe.invariant}")
        return 0

    valid = tuple(probe for probe in PROBES if not probe.not_applicable)
    if args.only:
        valid = tuple(probe for probe in valid if probe.name.startswith(args.only))
    _preflight(tuple(dict.fromkeys(t for probe in valid for t in probe.tests)))

    failures: list[str] = []
    killed = 0
    print("== not applicable in this zone ==")
    for probe in PROBES:
        if probe.not_applicable:
            print(f"{probe.name}: {probe.not_applicable}")
    print()
    print("== executable probes ==")
    for probe in valid:
        touched: dict[Path, bytes] = {}
        digests: dict[Path, str] = {}
        applied = True
        for edit in probe.edits:
            target = ROOT / edit.path
            if target not in touched:
                touched[target] = target.read_bytes()
                digests[target] = _sha256(target)
            text = target.read_text(encoding="utf-8")
            if edit.old not in text:
                print(f"SKIP {probe.name}: anchor not found in {edit.path}")
                applied = False
                break
            target.write_text(text.replace(edit.old, edit.new, 1), encoding="utf-8")

        stray_root = ROOT / ".nagar"
        stray_preexisting = stray_root.exists()
        try:
            if not applied:
                failures.append(f"{probe.name} (anchor missing)")
                continue
            parses_clean = _parses(tuple(touched))
            if not parses_clean:
                code, summary = -1, "mutant does not parse"
            else:
                code, summary, _output = _run(probe.tests)
        finally:
            for target, original in touched.items():
                target.write_bytes(original)
            if not stray_preexisting and stray_root.exists():
                shutil.rmtree(stray_root, ignore_errors=True)

        restored = all(_sha256(target) == digest for target, digest in digests.items())
        collection_error = code == 2 and " error" in summary
        invalid = (not parses_clean) or code in HARNESS_ERRORS or collection_error
        if invalid:
            verdict = INVALID_PROBE
        elif code == 0:
            verdict = "GREEN (SURVIVED — vacuous test)"
        elif "failed" in summary:
            verdict = "RED (killed by assertion)"
            killed += 1
        else:
            verdict = INVALID_PROBE
        print(f"{probe.name:40s} exit={code:<3d} {verdict:34s} {summary}")
        print(f"{'':40s} tree restored byte-identical: {restored}")
        if invalid or code == 0 or not restored:
            failures.append(probe.name)

    print()
    if failures:
        print(
            f"MUTATION CAMPAIGN FAILED: {len(failures)}/{len(valid)} executable probes "
            f"did not kill: {failures}"
        )
        return 1
    print(
        f"MUTATION CAMPAIGN PASSED: {killed}/{len(valid)} executable mutants killed, "
        f"{len(PROBES) - len(valid)} not applicable (documented), tree restored"
    )
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
