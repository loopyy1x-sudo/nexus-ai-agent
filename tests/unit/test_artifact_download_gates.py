"""Authorization gate for artifact downloads: every refusal returns its typed status.

No FFmpeg is needed: the gate authorizes the bytes on disk against a sealed passport,
so each case builds the passport directly and changes one fact at a time.
"""

from __future__ import annotations

import hashlib
import os
from pathlib import Path

import pytest

from nexus_ai_agent.creative import artifact_download as ad
from nexus_ai_agent.creative import artifact_passport as ap

KEY = "g" * 48
REL = "projects/proj-g/renders/job-g/storyboard.mp4"
BYTES = b"\x00\x00\x00\x18ftypmp42" + b"\x00" * 64


def _workspace(tmp_path: Path, *, rel: str = REL, body: bytes = BYTES) -> Path:
    root = tmp_path / "ws"
    mp4 = root / rel
    mp4.parent.mkdir(parents=True, exist_ok=True)
    mp4.write_bytes(body)
    passport = ap.build_passport(
        job_id="job-g",
        project_id="proj-g",
        source_sha256="a" * 64,
        manifest_sha256="b" * 64,
        render_profile_hash="c" * 64,
        asset_merkle_root="d" * 64,
        total_asset_leaves=3,
        output_rel_path=rel,
        output_size_bytes=len(body),
        output_sha256=hashlib.sha256(body).hexdigest(),
        probed_duration_s=1.0,
        verifier_status="PASS",
        created_at_unix_s=1_700_000_000,
        signing_key=KEY,
    )
    ap.write_passport(mp4.parent / "storyboard.passport.json", passport)
    return root


def _refusal(root: Path, rel: str) -> ad.DownloadRefused:
    with pytest.raises(ad.DownloadRefused) as info:
        ad.authorize_artifact_download(root, rel, KEY)
    return info.value


def test_an_honest_artifact_is_authorized(tmp_path: Path) -> None:
    root = _workspace(tmp_path)
    auth = ad.authorize_artifact_download(root, REL, KEY)
    assert auth.size_bytes == len(BYTES)
    assert auth.sha256 == hashlib.sha256(BYTES).hexdigest()
    assert b"".join(ad.iter_authorized_chunks(auth.path)) == BYTES


def test_a_path_that_is_not_a_string_or_is_too_long_is_malformed(tmp_path: Path) -> None:
    root = _workspace(tmp_path)
    assert _refusal(root, None).status_code == 422  # type: ignore[arg-type]
    assert _refusal(root, "a/" * 200 + "x.mp4").status_code == 422


@pytest.mark.parametrize("rel", ["/etc/x.mp4", "projects\\x.mp4", "a\x00b.mp4", "notes.txt"])
def test_a_malformed_path_is_422(tmp_path: Path, rel: str) -> None:
    assert _refusal(_workspace(tmp_path), rel).status_code == 422


def test_traversal_is_403(tmp_path: Path) -> None:
    refusal = _refusal(_workspace(tmp_path), "projects/../../escape.mp4")
    assert (refusal.status_code, refusal.reason) == (403, "path_traversal")


def test_a_symlink_on_the_path_is_403(tmp_path: Path) -> None:
    root = _workspace(tmp_path)
    real = root / REL
    alias_dir = root / "projects" / "alias"
    os.symlink(real.parent, alias_dir)
    refusal = _refusal(root, "projects/alias/storyboard.mp4")
    assert refusal.status_code == 403


def test_a_symlinked_artifact_is_refused_even_when_the_path_is_clean(tmp_path: Path) -> None:
    root = _workspace(tmp_path)
    target = root / REL
    moved = target.with_name("real.mp4")
    target.rename(moved)
    os.symlink(moved, target)
    refusal = _refusal(root, REL)
    assert refusal.status_code == 403


def test_an_absent_artifact_is_404(tmp_path: Path) -> None:
    root = _workspace(tmp_path)
    (root / REL).unlink()
    refusal = _refusal(root, REL)
    assert (refusal.status_code, refusal.reason) == (404, "artifact_not_found")


def test_a_directory_at_the_artifact_path_is_404(tmp_path: Path) -> None:
    root = _workspace(tmp_path)
    (root / REL).unlink()
    (root / REL).mkdir()
    assert _refusal(root, REL).status_code == 404


def test_an_artifact_without_a_passport_is_409(tmp_path: Path) -> None:
    root = _workspace(tmp_path)
    (root / REL).parent.joinpath("storyboard.passport.json").unlink()
    refusal = _refusal(root, REL)
    assert (refusal.status_code, refusal.reason) == (409, "passport_missing")


def test_a_passport_that_fails_verification_is_409(tmp_path: Path) -> None:
    root = _workspace(tmp_path)
    passport = (root / REL).parent / "storyboard.passport.json"
    passport.write_text("{not json", encoding="utf-8")
    refusal = _refusal(root, REL)
    assert refusal.status_code == 409
    assert refusal.reason.startswith("passport_")


def test_a_sealed_passport_for_another_file_is_409(tmp_path: Path) -> None:
    root = _workspace(tmp_path)
    other_rel = "projects/proj-g/renders/job-g/other.mp4"
    (root / other_rel).write_bytes(BYTES)
    # The passport names REL, but it is re-sealed for a different location.
    passport_path = (root / REL).parent / "other.passport.json"
    passport = ap.build_passport(
        job_id="job-g",
        project_id="proj-g",
        source_sha256="a" * 64,
        manifest_sha256="b" * 64,
        render_profile_hash="c" * 64,
        asset_merkle_root="d" * 64,
        total_asset_leaves=3,
        output_rel_path=REL,
        output_size_bytes=len(BYTES),
        output_sha256=hashlib.sha256(BYTES).hexdigest(),
        probed_duration_s=1.0,
        verifier_status="PASS",
        created_at_unix_s=1_700_000_000,
        signing_key=KEY,
    )
    ap.write_passport(passport_path, passport)
    refusal = _refusal(root, other_rel)
    assert refusal.status_code == 409
    assert refusal.reason == "passport_for_other_artifact"


def test_artifact_rel_path_is_authorized_only_for_its_own_project() -> None:
    row = {"input_data": {"project_id": "proj-g"}, "result": {"output_rel_path": REL}}
    assert ad.artifact_rel_path_for_job(row, "proj-g") == REL
    with pytest.raises(ad.DownloadRefused) as info:
        ad.artifact_rel_path_for_job(row, "someone-else")
    assert info.value.status_code == 404
    with pytest.raises(ad.DownloadRefused) as info:
        ad.artifact_rel_path_for_job(
            {"input_data": {"project_id": "proj-g"}, "result": {}}, "proj-g"
        )
    assert info.value.status_code == 409
    with pytest.raises(ad.DownloadRefused) as info:
        ad.artifact_rel_path_for_job(None, "proj-g")
    assert info.value.status_code == 404


def test_a_fifo_at_the_artifact_path_is_404_not_read(tmp_path: Path) -> None:
    root = _workspace(tmp_path)
    (root / REL).unlink()
    os.mkfifo(root / REL)
    assert _refusal(root, REL).status_code == 404


def test_the_containment_check_stands_even_if_the_symlink_walk_is_bypassed(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    root = _workspace(tmp_path)
    outside = tmp_path / "outside"
    outside.mkdir()
    (outside / "x.mp4").write_bytes(BYTES)
    link_dir = root / "projects" / "escape"
    os.symlink(outside, link_dir)
    monkeypatch.setattr(ad, "refuse_symlink_chain", lambda _root, _candidate: None)
    refusal = _refusal(root, "projects/escape/x.mp4")
    assert (refusal.status_code, refusal.reason) == (403, "path_outside_workspace")


# --------------------------------------------------------------------------- #
# Typed artifact passports (version 3): audio, documents and canonical video
# --------------------------------------------------------------------------- #

FLAC_BYTES = b"fLaC\x00\x00\x00\x22" + b"\x11" * 128
BEATS_BYTES = b'{"schema_version": 1, "tempo_bpm": 120.0}\n'
AUDIO_REL = "jobs/job-a/attempts/1/normalized.flac"
DOC_REL = "jobs/job-a/attempts/1/beats.json"


def _typed_workspace(
    tmp_path: Path,
    *,
    rel: str,
    body: bytes,
    kind: str,
    operation: str,
    passport_rel: str | None = None,
    mutate: dict[str, object] | None = None,
    reseal: bool = False,
) -> Path:
    """One typed artifact plus its sealed passport (optionally mutated)."""
    root = tmp_path / "ws"
    artifact = root / rel
    artifact.parent.mkdir(parents=True, exist_ok=True)
    artifact.write_bytes(body)
    passport = ap.build_artifact_passport(
        job_id="job-a",
        project_id="proj-a",
        attempt_id="attempt_1",
        artifact_kind=kind,
        operation=operation,
        output_rel_path=rel,
        output_size_bytes=len(body),
        output_sha256=hashlib.sha256(body).hexdigest(),
        source_sha256="e" * 64,
        verifier_status="PASS",
        created_at_unix_s=1_700_000_000,
        signing_key=KEY,
    )
    if mutate:
        passport.update(mutate)
        if reseal:
            passport["hmac_sha256"] = ap._seal(passport, KEY.encode("utf-8"))
    target = root / (passport_rel or f"{rel[: -len(Path(rel).suffix)]}{ap.PASSPORT_SUFFIX}")
    ap.write_passport(target, passport)
    return root


def test_typed_audio_artifact_is_authorized_and_streams_the_hashed_bytes(tmp_path: Path) -> None:
    root = _typed_workspace(
        tmp_path, rel=AUDIO_REL, body=FLAC_BYTES, kind="audio", operation="audio.normalize_loudness"
    )
    auth = ad.authorize_artifact_download(root, AUDIO_REL, KEY)
    assert auth.size_bytes == len(FLAC_BYTES)
    assert auth.sha256 == hashlib.sha256(FLAC_BYTES).hexdigest()
    assert b"".join(ad.iter_authorized_chunks(auth)) == FLAC_BYTES


def test_typed_document_artifact_is_authorized(tmp_path: Path) -> None:
    root = _typed_workspace(
        tmp_path, rel=DOC_REL, body=BEATS_BYTES, kind="document", operation="audio.detect_beats"
    )
    auth = ad.authorize_artifact_download(root, DOC_REL, KEY)
    assert auth.sha256 == hashlib.sha256(BEATS_BYTES).hexdigest()
    assert b"".join(ad.iter_authorized_chunks(auth)) == BEATS_BYTES


def test_the_passport_is_derived_from_the_artifact_stem_not_a_hardcoded_mp4(
    tmp_path: Path,
) -> None:
    root = _typed_workspace(
        tmp_path, rel=AUDIO_REL, body=FLAC_BYTES, kind="audio", operation="audio.remove_noise"
    )
    assert (root / "jobs/job-a/attempts/1/normalized.passport.json").is_file()
    assert ad.passport_path_for(Path(AUDIO_REL)).name == "normalized.passport.json"
    assert ad.passport_path_for(Path("storyboard.mp4")).name == "storyboard.passport.json"


def test_a_legacy_passport_never_authorizes_a_non_mp4_artifact(tmp_path: Path) -> None:
    """A version 2 storyboard passport speaks for MP4 only, whatever the path says."""
    root = tmp_path / "ws"
    flac = root / AUDIO_REL
    flac.parent.mkdir(parents=True, exist_ok=True)
    flac.write_bytes(FLAC_BYTES)
    legacy = ap.build_passport(
        job_id="job-a",
        project_id="proj-a",
        source_sha256="a" * 64,
        manifest_sha256="b" * 64,
        render_profile_hash="c" * 64,
        asset_merkle_root="d" * 64,
        total_asset_leaves=0,
        output_rel_path=AUDIO_REL,
        output_size_bytes=len(FLAC_BYTES),
        output_sha256=hashlib.sha256(FLAC_BYTES).hexdigest(),
        probed_duration_s=1.0,
        verifier_status="PASS",
        created_at_unix_s=1_700_000_000,
        signing_key=KEY,
    )
    ap.write_passport(root / "jobs/job-a/attempts/1/normalized.passport.json", legacy)
    refusal = _refusal(root, AUDIO_REL)
    assert (refusal.status_code, refusal.reason) == (409, "passport_artifact_contract")


@pytest.mark.parametrize("suffix", [".txt", ".exe", ".srt", ".mov"])
def test_a_suffix_outside_the_closed_contract_is_malformed(tmp_path: Path, suffix: str) -> None:
    root = _typed_workspace(
        tmp_path, rel=AUDIO_REL, body=FLAC_BYTES, kind="audio", operation="audio.remove_noise"
    )
    assert _refusal(root, f"jobs/job-a/attempts/1/normalized{suffix}").status_code == 422


def test_a_passport_that_lies_about_its_content_type_is_refused(tmp_path: Path) -> None:
    root = _typed_workspace(
        tmp_path,
        rel=AUDIO_REL,
        body=FLAC_BYTES,
        kind="audio",
        operation="audio.remove_noise",
        mutate={"content_type": "video/mp4"},
        reseal=True,
    )
    refusal = _refusal(root, AUDIO_REL)
    assert (refusal.status_code, refusal.reason) == (409, "passport_artifact_contract")


def test_a_passport_that_lies_about_its_kind_is_refused(tmp_path: Path) -> None:
    root = _typed_workspace(
        tmp_path,
        rel=AUDIO_REL,
        body=FLAC_BYTES,
        kind="audio",
        operation="audio.remove_noise",
        mutate={"artifact_kind": "video"},
        reseal=True,
    )
    refusal = _refusal(root, AUDIO_REL)
    assert (refusal.status_code, refusal.reason) == (409, "passport_artifact_contract")


def test_a_passport_whose_suffix_disagrees_with_its_path_is_refused(tmp_path: Path) -> None:
    root = _typed_workspace(
        tmp_path,
        rel=AUDIO_REL,
        body=FLAC_BYTES,
        kind="audio",
        operation="audio.remove_noise",
        mutate={"output_suffix": ".wav"},
        reseal=True,
    )
    refusal = _refusal(root, AUDIO_REL)
    assert (refusal.status_code, refusal.reason) == (409, "passport_artifact_contract")


def test_a_typed_passport_for_another_artifact_is_refused(tmp_path: Path) -> None:
    root = _typed_workspace(
        tmp_path,
        rel=AUDIO_REL,
        body=FLAC_BYTES,
        kind="audio",
        operation="audio.remove_noise",
        mutate={"output_rel_path": "jobs/other/attempts/1/normalized.flac"},
        reseal=True,
    )
    refusal = _refusal(root, AUDIO_REL)
    assert (refusal.status_code, refusal.reason) == (409, "passport_for_other_artifact")


def test_typed_artifact_bytes_changed_after_sealing_are_refused(tmp_path: Path) -> None:
    root = _typed_workspace(
        tmp_path, rel=AUDIO_REL, body=FLAC_BYTES, kind="audio", operation="audio.remove_noise"
    )
    (root / AUDIO_REL).write_bytes(FLAC_BYTES + b"tampered")
    refusal = _refusal(root, AUDIO_REL)
    assert refusal.status_code == 409
    assert refusal.reason.startswith("passport_artifact_mismatch")


def test_typed_artifact_without_a_passport_is_refused(tmp_path: Path) -> None:
    root = _typed_workspace(
        tmp_path, rel=AUDIO_REL, body=FLAC_BYTES, kind="audio", operation="audio.remove_noise"
    )
    (root / "jobs/job-a/attempts/1/normalized.passport.json").unlink()
    refusal = _refusal(root, AUDIO_REL)
    assert (refusal.status_code, refusal.reason) == (409, "passport_missing")


def test_a_symlinked_typed_artifact_is_refused(tmp_path: Path) -> None:
    root = _typed_workspace(
        tmp_path, rel=AUDIO_REL, body=FLAC_BYTES, kind="audio", operation="audio.remove_noise"
    )
    target = root / AUDIO_REL
    outside = tmp_path / "outside.flac"
    outside.write_bytes(FLAC_BYTES)
    target.unlink()
    target.symlink_to(outside)
    refusal = _refusal(root, AUDIO_REL)
    assert refusal.status_code == 403


@pytest.mark.parametrize(
    ("result", "rel", "expected"),
    [
        (
            {"artifact_kind": "audio", "operation": "audio.normalize_loudness"},
            "jobs/j/attempts/1/normalized.flac",
            ("audio/flac", "normalized.flac"),
        ),
        (
            {"artifact_kind": "audio", "operation": "audio.remove_noise"},
            "jobs/j/attempts/1/denoised.wav",
            ("audio/wav", "denoised.wav"),
        ),
        (
            {"artifact_kind": "document", "operation": "audio.detect_beats"},
            "jobs/j/attempts/1/beats.json",
            ("application/json", "beats.json"),
        ),
        (
            {"artifact_kind": "video", "operation": "timeline.trim"},
            "jobs/j/attempts/1/storyboard.mp4",
            ("video/mp4", "storyboard.mp4"),
        ),
        (
            {
                "output_rel_path": "projects/p/renders/j/storyboard.mp4",
                "artifact_verification": {
                    "status": "verified",
                    "job_type": "storyboard_render",
                },
            },
            "projects/p/renders/j/storyboard.mp4",
            ("video/mp4", "storyboard.mp4"),
        ),
    ],
)
def test_the_download_media_is_derived_from_the_measured_result(
    result: dict[str, object], rel: str, expected: tuple[str, str]
) -> None:
    assert ad.artifact_media_for(result, rel) == expected


@pytest.mark.parametrize(
    ("result", "rel"),
    [
        # The worker never emits this pair.
        ({"artifact_kind": "audio", "operation": "timeline.trim"}, "x/normalized.flac"),
        # The operation is missing.
        ({"artifact_kind": "audio"}, "x/normalized.flac"),
        # The metadata says document but the authorized bytes are an MP4.
        ({"artifact_kind": "document", "operation": "audio.detect_beats"}, "x/storyboard.mp4"),
        # A legacy-shaped result whose queue verification did not pass.
        (
            {
                "output_rel_path": "x/storyboard.mp4",
                "artifact_verification": {"status": "failed", "job_type": "storyboard_render"},
            },
            "x/storyboard.mp4",
        ),
        # A legacy-shaped result with no verification block at all.
        ({"output_rel_path": "x/storyboard.mp4"}, "x/storyboard.mp4"),
        # A known document operation with an unknown suffix.
        ({"artifact_kind": "document", "operation": "audio.detect_beats"}, "x/beats.bin"),
    ],
)
def test_an_unrecognised_or_contradictory_media_contract_fails_closed(
    result: dict[str, object], rel: str
) -> None:
    assert ad.artifact_media_for(result, rel) == ("application/octet-stream", "artifact.bin")
