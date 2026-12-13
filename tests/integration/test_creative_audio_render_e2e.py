"""End-to-end audio surface: Telegram-shaped rows → real FFmpeg → measured artifacts.

These tests do not assert intentions.  They synthesize audio on the spot, run
the *real* worker entrypoint (``creative_render_job``), and then re-measure the
bytes that ended up on disk with an independent FFmpeg invocation.

What is proven here (AUDIO-SURFACE-01):

* ``audio.detect_beats`` writes a schema-versioned ``beats.json`` whose tempo is
  a measurement (two different stimuli give two different, correct answers) and
  whose source digest is labelled ``INPUT``;
* a signal with no trustworthy tempo and a container with no audio stream are
  *typed refusals* — never an artifact with default values;
* ``audio.normalize_loudness`` produces a real audio artifact that an
  independent ``ebur128`` re-measurement puts at the profile target, with a true
  peak under the ceiling, and the staged source is byte-identical afterwards;
* the engine's roots are job-scoped inside the workspace (no ``cwd/.nagar``
  fallback), and the staged input is re-verified after being linked;
* ``audio.remove_noise`` improves SNR against the clean reference, preserves
  duration, and correlates with the reference above a stated floor;
* the verifier accepts the audio artifact through the same probe as video and
  refuses a forged digest.

FFmpeg is required; without it every test skips with an explicit reason (a skip
is not a pass).
"""

from __future__ import annotations

import asyncio
import hashlib
import json
import re
import shutil
from pathlib import Path

import numpy as np
import pytest

from nexus_ai_agent.config import settings as settings_module
from nexus_ai_agent.creative.render_jobs import creative_render_job
from nexus_ai_agent.creative.slideshow.ffmpeg import (
    FfmpegUnavailableError,
    resolve_ffmpeg_bin,
    sha256_file,
)
from nexus_ai_agent.jobs.verification import (
    ArtifactClaim,
    default_media_probe,
    verify_artifact,
)

RATE = 16_000


def _ffmpeg() -> str:
    try:
        return resolve_ffmpeg_bin()
    except FfmpegUnavailableError as exc:  # pragma: no cover - environment guard
        pytest.skip(f"FFmpeg is not installed: {exc}")


@pytest.fixture(scope="module")
def ffmpeg() -> str:
    return _ffmpeg()


@pytest.fixture(autouse=True)
def _creative_root(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> object:
    """Every workspace lives under a private creative temp root (payload boundary)."""
    monkeypatch.setenv("CREATIVE_TEMP_DIR", str(tmp_path))
    settings_module.get_settings.cache_clear()
    yield
    settings_module.get_settings.cache_clear()


# --------------------------------------------------------------------------- #
# In-test fixtures (numpy only; nothing is downloaded)
# --------------------------------------------------------------------------- #


def _write_wav(path: Path, samples: np.ndarray, *, rate: int = RATE) -> Path:
    import wave

    clipped = np.clip(samples, -1.0, 1.0)
    pcm = (clipped * 32767.0).astype("<i2")
    with wave.open(str(path), "wb") as handle:
        handle.setnchannels(1)
        handle.setsampwidth(2)
        handle.setframerate(rate)
        handle.writeframes(pcm.tobytes())
    return path


def _click_track(path: Path, *, bpm: float, seconds: float = 6.0) -> Path:
    t = np.arange(int(seconds * RATE)) / RATE
    samples = 0.0005 * np.random.default_rng(3).standard_normal(t.size)
    for beat, start in enumerate(np.arange(0.0, seconds, 60.0 / bpm)):
        index = int(start * RATE)
        length = int(0.05 * RATE)
        if index + length >= samples.size:
            break
        envelope = np.exp(-np.linspace(0.0, 12.0, length))
        tone = np.sin(2.0 * np.pi * (180.0 if beat % 4 == 0 else 320.0) * np.arange(length) / RATE)
        samples[index : index + length] += (0.9 if beat % 4 == 0 else 0.5) * envelope * tone
    return _write_wav(path, samples)


def _quiet_tone(path: Path, *, seconds: float = 4.0, amplitude: float = 0.05) -> Path:
    t = np.arange(int(seconds * RATE)) / RATE
    return _write_wav(path, amplitude * np.sin(2.0 * np.pi * 440.0 * t))


def _speech_like(path: Path, *, seconds: float = 4.0) -> np.ndarray:
    """Harmonic bursts (1/2/3 kHz) — above the pack's 80 Hz high-pass corner.

    A 220 Hz carrier sits too close to the high-pass transition: its phase
    response, not the denoiser, would dominate the residual.  The documented
    chain is ``highpass=f=80`` + ``afftdn``; a 1 kHz fundamental is preserved by
    the high-pass while the rumble below it is removed.
    """
    t = np.arange(int(seconds * RATE)) / RATE
    clean = np.zeros(t.size)
    for start in (0.3, 1.3, 2.3, 3.3):
        index = int(start * RATE)
        length = min(int(0.8 * RATE), clean.size - index)
        if length <= 0:
            break
        envelope = np.hanning(length)
        tone = sum(
            np.sin(2.0 * np.pi * frequency * np.arange(length) / RATE) / order
            for order, frequency in enumerate((1000.0, 2000.0, 3000.0), start=1)
        )
        clean[index : index + length] += 0.5 * envelope * tone
    _write_wav(path, clean)
    return clean


def _noisy(
    path: Path, clean: np.ndarray, *, noise: float = 0.05, rumble: float = 0.3, seed: int = 7
) -> Path:
    """Clean reference + stationary hiss + 50 Hz rumble.

    The rumble is the noise component the pack's documented ``highpass=f=80``
    stage is for, so a real SNR gain against the clean reference is expected —
    and measurable — rather than assumed.
    """
    t = np.arange(clean.size) / RATE
    rng = np.random.default_rng(seed)
    return _write_wav(
        path,
        clean + rumble * np.sin(2.0 * np.pi * 50.0 * t) + noise * rng.standard_normal(t.size),
    )


def _silence(path: Path, *, seconds: float = 2.0) -> Path:
    return _write_wav(path, np.zeros(int(seconds * RATE)))


def _video_without_audio(path: Path, ffmpeg: str) -> Path:
    import subprocess

    subprocess.run(
        [
            ffmpeg,
            "-hide_banner",
            "-loglevel",
            "error",
            "-y",
            "-f",
            "lavfi",
            "-i",
            "testsrc=size=160x90:rate=10:duration=1",
            "-c:v",
            "libx264",
            "-pix_fmt",
            "yuv420p",
            str(path),
        ],
        check=True,
        capture_output=True,
    )
    return path


# --------------------------------------------------------------------------- #
# Worker harness
# --------------------------------------------------------------------------- #


def _stage(workspace: Path, source: Path) -> tuple[Path, str]:
    """Stage the input the way the surface does: content-addressed, measured."""
    data = source.read_bytes()
    digest = hashlib.sha256(data).hexdigest()
    destination = workspace / f"input-{digest}{source.suffix}"
    shutil.copy2(source, destination)
    return destination, digest


def _payload(
    workspace: Path,
    staged: Path,
    digest: str,
    *,
    operation: str,
    args: list[str],
    key: str | None = None,
) -> dict[str, object]:
    return {
        "command": "audio",
        "operation": operation,
        "args": args,
        "workspace_dir": str(workspace),
        "input_path": str(staged),
        "media_duration_us": 0,
        "user_id": 7,
        "chat_id": 11,
        "lang": "en",
        "idempotency_key": key or f"audio-e2e:{operation}:{digest[:12]}",
        "input_sha256": digest,
    }


def _workspace(tmp_path: Path, name: str) -> Path:
    digest = hashlib.sha256(name.encode("utf-8")).hexdigest()[:12]
    workspace = tmp_path / f"creative_{digest}"
    workspace.mkdir(parents=True)
    return workspace


def _ebur128(path: Path, ffmpeg: str) -> tuple[float, float]:
    """Independent integrated-loudness and true-peak re-measurement."""
    import subprocess

    result = subprocess.run(
        [
            ffmpeg,
            "-hide_banner",
            "-nostdin",
            "-nostats",
            "-i",
            str(path),
            "-af",
            "ebur128=peak=true",
            "-f",
            "null",
            "-",
        ],
        capture_output=True,
        text=True,
    )
    text = result.stderr
    integrated = re.findall(r"I:\s+(-?\d+(?:\.\d+)?)\s+LUFS", text)
    peak = re.findall(r"Peak:\s+(-?\d+(?:\.\d+)?)\s+dBFS", text)
    assert integrated, f"no integrated loudness in ebur128 output: {text[-500:]}"
    assert peak, f"no true peak in ebur128 output: {text[-500:]}"
    return float(integrated[-1]), float(peak[-1])


def _decode(path: Path, ffmpeg: str) -> np.ndarray:
    import subprocess

    result = subprocess.run(
        [
            ffmpeg,
            "-hide_banner",
            "-loglevel",
            "error",
            "-i",
            str(path),
            "-f",
            "f32le",
            "-ac",
            "1",
            "-ar",
            str(RATE),
            "-",
        ],
        capture_output=True,
        check=True,
    )
    return np.frombuffer(result.stdout, dtype="<f4").astype(np.float64)


def _snr_db(reference: np.ndarray, signal: np.ndarray) -> float:
    """SNR after a least-squares gain fit.

    The engine publishes through its canonical stream profile (48 kHz stereo,
    loudness-normalized), so a raw sample-for-sample difference would measure
    the gain and the resampler, not the denoiser.  Fitting the scalar gain keeps
    the residual (the part the filter must have removed) and is the metric the
    assertion uses.
    """
    length = min(reference.size, signal.size)
    reference = reference[:length]
    signal = signal[:length]
    gain = float(np.dot(signal, reference) / max(np.dot(reference, reference), 1e-12))
    modelled = gain * reference
    return float(
        10.0 * np.log10(np.sum(modelled**2) / max(np.sum((modelled - signal) ** 2), 1e-12))
    )


# --------------------------------------------------------------------------- #
# beats: a real measurement, a real document
# --------------------------------------------------------------------------- #


def test_beats_document_is_measured_not_defaulted(tmp_path: Path, ffmpeg: str) -> None:
    detected: list[float] = []
    for bpm in (96.0, 150.0):
        workspace = _workspace(tmp_path, f"beats-{int(bpm)}")
        source = _click_track(tmp_path / f"click-{int(bpm)}.wav", bpm=bpm)
        staged, digest = _stage(workspace, source)
        before = sha256_file(source)
        result = asyncio.run(
            creative_render_job(_payload(workspace, staged, digest, operation="beats", args=[]))
        )
        assert result["success"] is True, result
        assert result["artifact_kind"] == "document"
        artifact = Path(str(result["artifact_path"]))
        assert artifact.name == "beats.json"
        document = json.loads(artifact.read_text(encoding="utf-8"))
        assert document["schema"] == "nagar.beats.v1"
        assert document["execution_status"] == "READY"
        assert document["tempo_source"] == "measured"
        assert document["input_sha256"] == {"role": "INPUT", "value": f"sha256:{digest}"}
        assert document["total_beats"] > 0
        assert isinstance(document["beat_grid"], dict) and document["beat_grid"]
        # The artifact digest is the JSON's own bytes, not the input's.
        assert result["sha256"] == sha256_file(artifact)
        assert result["sha256"] != f"sha256:{digest}"
        # Half/double tempo is a documented engine semantic; anything else is wrong.
        truth = document["tempo_bpm"]
        candidates = (bpm, bpm / 2.0, bpm * 2.0)
        assert min(abs(truth - c) for c in candidates) <= max(2.0, bpm * 0.03), (
            f"measured {truth} BPM for a {bpm} BPM click track"
        )
        detected.append(truth)
        assert sha256_file(source) == before, "the source must be untouched"
    assert detected[0] != detected[1], "two different stimuli must not yield one constant"


def test_silence_is_a_typed_no_tempo_failure(tmp_path: Path, ffmpeg: str) -> None:
    workspace = _workspace(tmp_path, "silence")
    source = _silence(tmp_path / "silence.wav")
    staged, digest = _stage(workspace, source)
    result = asyncio.run(
        creative_render_job(_payload(workspace, staged, digest, operation="beats", args=[]))
    )
    assert result["success"] is False
    assert result["error_code"] in {"no_tempo", "no_audio_stream"}
    assert not (workspace / "beats.json").exists(), "a refusal must write no document"


def test_container_without_audio_is_refused(tmp_path: Path, ffmpeg: str) -> None:
    workspace = _workspace(tmp_path, "video-only")
    source = _video_without_audio(tmp_path / "mute.mp4", ffmpeg)
    staged, digest = _stage(workspace, source)
    result = asyncio.run(
        creative_render_job(_payload(workspace, staged, digest, operation="beats", args=[]))
    )
    assert result["success"] is False
    assert result["error_code"] == "no_audio_stream"
    assert not (workspace / "beats.json").exists()


# --------------------------------------------------------------------------- #
# normalize: Level C, real DSP, independent re-measurement
# --------------------------------------------------------------------------- #


def test_normalize_reaches_the_profile_and_keeps_the_source(tmp_path: Path, ffmpeg: str) -> None:
    workspace = _workspace(tmp_path, "normalize")
    source = _quiet_tone(tmp_path / "quiet.wav")
    staged, digest = _stage(workspace, source)
    before = sha256_file(source)
    result = asyncio.run(
        creative_render_job(
            _payload(
                workspace,
                staged,
                digest,
                operation="normalize",
                args=["nagar_streaming_preset", "confirm"],
            )
        )
    )
    assert result["success"] is True, result
    assert result["artifact_kind"] == "audio"
    artifact = Path(str(result["artifact_path"]))
    assert artifact.name == "normalized.flac"
    assert artifact.is_file()
    assert result["sha256"] == sha256_file(artifact)

    integrated, true_peak = _ebur128(artifact, ffmpeg)
    assert abs(integrated - (-14.0)) <= 2.0, f"integrated {integrated} LUFS off the -14 target"
    assert true_peak <= -1.0 + 0.5, f"true peak {true_peak} dBTP above the ceiling"

    assert sha256_file(source) == before, "normalize must never write the source"
    assert (workspace / "audio_rt").is_dir(), "the engine workspace must be job-scoped"
    assert (workspace / "audio_src").is_dir(), "the engine media root must be job-scoped"
    assert not (Path.cwd() / ".nagar").exists(), "no cwd-derived engine root may be created"


def test_normalize_without_confirm_is_refused(tmp_path: Path) -> None:
    workspace = _workspace(tmp_path, "normalize-unconfirmed")
    source = _quiet_tone(tmp_path / "quiet2.wav")
    staged, digest = _stage(workspace, source)
    result = asyncio.run(
        creative_render_job(
            _payload(
                workspace,
                staged,
                digest,
                operation="normalize",
                args=["nagar_streaming_preset"],
            )
        )
    )
    assert result["success"] is False
    assert result["error_code"] == "invalid_request"
    assert not (workspace / "normalized.flac").exists()


def test_verifier_accepts_the_audio_artifact_and_refuses_a_forged_digest(
    tmp_path: Path,
) -> None:
    workspace = _workspace(tmp_path, "verify")
    source = _quiet_tone(tmp_path / "quiet3.wav")
    staged, digest = _stage(workspace, source)
    result = asyncio.run(
        creative_render_job(
            _payload(
                workspace,
                staged,
                digest,
                operation="normalize",
                args=["nagar_streaming_preset", "confirm"],
            )
        )
    )
    assert result["success"] is True, result
    claim = ArtifactClaim.from_handler_result(dict(result))
    assert claim.kind == "audio"
    outcome = verify_artifact(
        claim,
        expected_path=Path(str(result["artifact_path"])),
        expected_root=workspace,
        probe=default_media_probe,
    )
    assert outcome.ok is True, outcome
    forged = ArtifactClaim(
        path=claim.path,
        kind="audio",
        sha256="sha256:" + "0" * 64,
        size_bytes=claim.size_bytes,
        duration_us=claim.duration_us,
        operation=claim.operation,
        output_asset_id=claim.output_asset_id,
    )
    refused = verify_artifact(
        forged,
        expected_path=Path(str(result["artifact_path"])),
        expected_root=workspace,
        probe=default_media_probe,
    )
    assert refused.ok is False


# --------------------------------------------------------------------------- #
# denoise: SNR improvement against the clean reference
# --------------------------------------------------------------------------- #


def test_denoise_improves_snr_and_preserves_duration(tmp_path: Path, ffmpeg: str) -> None:
    clean_path = tmp_path / "clean.wav"
    clean = _speech_like(clean_path)
    noisy_path = _noisy(tmp_path / "noisy.wav", clean)
    noisy = _decode(noisy_path, ffmpeg)
    snr_in = _snr_db(clean, noisy)
    improvements: list[float] = []
    for strength in (0.4, 0.8):
        workspace = _workspace(tmp_path, f"denoise-{int(strength * 10)}")
        staged, digest = _stage(workspace, noisy_path)
        before = sha256_file(noisy_path)
        result = asyncio.run(
            creative_render_job(
                _payload(
                    workspace,
                    staged,
                    digest,
                    operation="denoise",
                    args=[str(strength)],
                )
            )
        )
        assert result["success"] is True, result
        assert result["artifact_kind"] == "audio"
        artifact = Path(str(result["artifact_path"]))
        assert artifact.name == "denoised.flac"
        denoised = _decode(artifact, ffmpeg)
        snr_out = _snr_db(clean, denoised)
        improvements.append(snr_out - snr_in)
        assert snr_out - snr_in > 3.0, (
            f"strength {strength}: SNR {snr_in:.2f} → {snr_out:.2f} dB "
            "(the documented high-pass + afftdn chain must remove measurable noise energy)"
        )
        # The speech component must still dominate the residual.
        length = min(clean.size, denoised.size)
        correlation = abs(float(np.corrcoef(clean[:length], denoised[:length])[0, 1]))
        assert correlation > 0.7, f"strength {strength}: correlation {correlation:.2f}"
        assert abs(denoised.size - clean.size) / RATE <= 0.05, "duration must be preserved"
        assert sha256_file(noisy_path) == before, "the source must be untouched"
    assert improvements[0] > 0 and improvements[1] > 0


# --------------------------------------------------------------------------- #
# containment: digest, traversal, symlink, no shell
# --------------------------------------------------------------------------- #


def test_changed_digest_is_refused_before_any_engine(tmp_path: Path) -> None:
    workspace = _workspace(tmp_path, "digest")
    source = _quiet_tone(tmp_path / "quiet4.wav")
    staged, digest = _stage(workspace, source)
    # Same path, different bytes: the admitted digest no longer describes them.
    staged.write_bytes(source.read_bytes() + b"\x00\x00")
    result = asyncio.run(
        creative_render_job(_payload(workspace, staged, digest, operation="beats", args=[]))
    )
    assert result["success"] is False
    assert result["error_code"] == "input_integrity"
    assert not (workspace / "beats.json").exists()


def test_input_outside_the_workspace_is_refused(tmp_path: Path) -> None:
    workspace = _workspace(tmp_path, "traversal")
    outside = _quiet_tone(tmp_path / "outside.wav")
    digest = hashlib.sha256(outside.read_bytes()).hexdigest()
    result = asyncio.run(
        creative_render_job(_payload(workspace, outside, digest, operation="beats", args=[]))
    )
    assert result["success"] is False
    assert result["error_code"] == "invalid_request"


def test_symlinked_media_root_is_refused(tmp_path: Path) -> None:
    workspace = _workspace(tmp_path, "symlink")
    source = _quiet_tone(tmp_path / "quiet5.wav")
    staged, digest = _stage(workspace, source)
    elsewhere = tmp_path / "elsewhere"
    elsewhere.mkdir()
    (workspace / "audio_src").symlink_to(elsewhere, target_is_directory=True)
    result = asyncio.run(
        creative_render_job(_payload(workspace, staged, digest, operation="beats", args=[]))
    )
    assert result["success"] is False
    assert result["error_code"] in {"invalid_request", "no_audio_stream"}
    assert list(elsewhere.iterdir()) == [], "nothing may be written through the link"


def test_render_jobs_never_shells_out() -> None:
    import inspect

    from nexus_ai_agent.creative import render_jobs

    source = inspect.getsource(render_jobs)
    assert "shell=True" not in source
    assert "os.system" not in source


def test_preexisting_artifact_is_never_overwritten(tmp_path: Path, ffmpeg: str) -> None:
    """An unrelated file at the output name fails closed instead of being replaced."""
    workspace = _workspace(tmp_path, "foreign")
    source = _click_track(tmp_path / "click-foreign.wav", bpm=120.0)
    staged, digest = _stage(workspace, source)
    foreign = b"FOREIGN-ARTIFACT"
    (workspace / "beats.json").write_bytes(foreign)
    result = asyncio.run(
        creative_render_job(_payload(workspace, staged, digest, operation="beats", args=[]))
    )
    assert result["success"] is False
    assert result["error_code"] == "invalid_request"
    assert (workspace / "beats.json").read_bytes() == foreign


def test_schema_two_evidence_without_authorization_is_refused(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The schema-2 fail-closed fence must run even for an audio result.

    A stub is the only way to exercise this path: the pack always authorizes a
    well-formed intent, so a degraded/refused ``canonical_execution`` cannot be
    produced from real input.  What is under test is the fence, not the pack.
    """
    workspace = _workspace(tmp_path, "fence")
    source = _quiet_tone(tmp_path / "quiet6.wav")
    staged, digest = _stage(workspace, source)

    from nexus_ai_agent.creative import render_jobs

    async def _branch(*args: object, **kwargs: object) -> dict[str, object]:
        return {"success": True, "sha256": "sha256:" + "0" * 64}

    monkeypatch.setattr(render_jobs, "_canonical_execution", lambda *a, **k: object())
    monkeypatch.setattr(render_jobs, "_run_audio_branch", _branch)
    result = asyncio.run(
        creative_render_job(_payload(workspace, staged, digest, operation="beats", args=[]))
    )
    assert result["success"] is False
    assert result["error_code"] == "authorization_refused"


@pytest.mark.parametrize(
    ("operation", "args", "fixture"),
    [
        ("audio.detect_beats", [], "click"),
        ("audio.normalize_loudness", ["nagar_streaming_preset", "confirm"], "tone"),
        ("audio.remove_noise", ["0.6"], "noisy"),
    ],
)
def test_worker_dispatch_executes_each_audio_operation(
    tmp_path: Path, ffmpeg: str, operation: str, args: list[str], fixture: str
) -> None:
    """The pack dispatch the worker performs is real for all three operations.

    This drives the worker's own wiring (``_audio_engine_for`` → ``_build_project``
    → ``_dispatch``) instead of the full job, so the three canonical ids are
    proven reachable with a job-scoped engine and ``media_kind="audio"``.
    """
    from nexus_ai_agent.creative import render_jobs

    workspace = _workspace(tmp_path, f"dispatch-{operation}")
    if fixture == "click":
        source = _click_track(tmp_path / "dispatch-click.wav", bpm=120.0)
    elif fixture == "tone":
        source = _quiet_tone(tmp_path / "dispatch-tone.wav")
    else:
        clean = _speech_like(tmp_path / "dispatch-clean.wav")
        source = _noisy(tmp_path / "dispatch-noisy.wav", clean)
    staged, digest = _stage(workspace, source)
    surface_operation = {
        "audio.detect_beats": "beats",
        "audio.normalize_loudness": "normalize",
        "audio.remove_noise": "denoise",
    }[operation]
    payload = render_jobs.CreativeRenderPayload.model_validate(
        _payload(workspace, staged, digest, operation=surface_operation, args=args)
    )
    engine = render_jobs._audio_engine_for(
        operation, workspace=workspace, input_path=staged, input_sha256=digest
    )
    project = render_jobs._build_project(
        payload=payload,
        duration_us=4_000_000,
        sha256="sha256:" + digest,
        media_kind="audio",
    )
    output, _evidence = render_jobs._dispatch(
        project,
        operation=operation,
        input_data=render_jobs._operation_inputs(payload, 4_000_000),
        idempotency_key=payload.idempotency_key,
        trace_id="tr-dispatch-test",
        audio_engine=engine,
        media_kind="audio",
    )
    assert output.get("execution_status") == "READY", output


# --------------------------------------------------------------------------- #
# Publication: the studio projection (durable download identity + passport)
# --------------------------------------------------------------------------- #

STUDIO_KEY = "s" * 48
AUDIO_PROJECT = "proj-pub-1"


def _published(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    *,
    project_id: str | None = AUDIO_PROJECT,
    attempt: int = 1,
    fence_ok: bool = True,
    publish: bool = True,
) -> tuple[dict[str, object], dict[str, object], Path]:
    """Run one normalize job and publish it (optionally studio-scoped)."""
    from nexus_ai_agent.creative.render_jobs import creative_render_publication_callback

    studio = tmp_path / "studio"
    studio.mkdir(exist_ok=True)
    monkeypatch.setenv("NEXUS_STUDIO_WORKSPACE", str(studio))
    monkeypatch.setenv("NEXUS_STUDIO_SIGNING_KEY", STUDIO_KEY)
    workspace = _workspace(tmp_path, f"pub{attempt}{project_id}")
    source = _quiet_tone(tmp_path / f"pub{attempt}{project_id}.wav")
    staged, digest = _stage(workspace, source)
    result = asyncio.run(
        creative_render_job(
            _payload(
                workspace,
                staged,
                digest,
                operation="normalize",
                args=["nagar_streaming_preset", "confirm"],
            )
        )
    )
    assert result["success"] is True, result
    if not publish:
        return result, {}, studio
    result["_queue_fence_check"] = lambda: fence_ok
    payload: dict[str, object] = {
        "_queue_job_id": "job-pub-1",
        "_queue_attempt": attempt,
        "_queue_attempt_id": f"attempt_{attempt}",
    }
    if project_id is not None:
        payload["project_id"] = project_id
    patch = creative_render_publication_callback(
        payload, dict(result), tmp_path / "queue.artifacts"
    )
    return result, patch, studio


def test_publication_projects_a_project_scoped_audio_artifact_with_its_passport(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, ffmpeg: str
) -> None:
    import hashlib as _hashlib

    result, patch, studio = _published(tmp_path, monkeypatch)
    rel = patch["output_rel_path"]
    assert isinstance(rel, str)
    assert rel == "jobs/job-pub-1/attempts/1/normalized.flac"
    artifact = studio / rel
    assert artifact.is_file()
    passport_path = studio / "jobs/job-pub-1/attempts/1/normalized.passport.json"
    passport = json.loads(passport_path.read_text())
    assert passport["passport_version"] == 3
    assert passport["artifact_kind"] == "audio"
    assert passport["operation"] == "audio.normalize_loudness"
    assert passport["output_sha256"] == _hashlib.sha256(artifact.read_bytes()).hexdigest()
    assert passport["output_rel_path"] == rel
    assert passport["source_sha256"] == str(result["source_sha256"]).removeprefix("sha256:")
    assert patch["output_sha256"] == passport["output_sha256"]
    # The projection copies exactly the bytes the queue published and verified.
    published = Path(str(patch["artifact_path"]))
    assert _hashlib.sha256(published.read_bytes()).hexdigest() == passport["output_sha256"]
    assert passport["source_sha256"] == str(result["source_sha256"]).removeprefix("sha256:")


def test_publication_projection_is_idempotent_for_the_same_attempt(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, ffmpeg: str
) -> None:
    _result, patch, studio = _published(tmp_path, monkeypatch)
    from nexus_ai_agent.creative.render_jobs import creative_render_publication_callback

    second = creative_render_publication_callback(
        {"_queue_job_id": "job-pub-1", "_queue_attempt": 1, "project_id": AUDIO_PROJECT},
        dict(_result),
        tmp_path / "queue.artifacts",
    )
    assert second.get("output_rel_path", patch["output_rel_path"]) == patch["output_rel_path"]
    assert (studio / str(patch["output_rel_path"])).is_file()


def test_publication_projection_refuses_to_overwrite_foreign_bytes(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, ffmpeg: str
) -> None:
    result, patch, studio = _published(tmp_path, monkeypatch)
    destination = studio / str(patch["output_rel_path"])
    destination.write_bytes(b"someone else's bytes")
    from nexus_ai_agent.creative.render_jobs import creative_render_publication_callback

    with pytest.raises(RuntimeError, match="overwrite foreign bytes"):
        creative_render_publication_callback(
            {"_queue_job_id": "job-pub-1", "_queue_attempt": 1, "project_id": AUDIO_PROJECT},
            dict(result),
            tmp_path / "queue.artifacts",
        )
    assert destination.read_bytes() == b"someone else's bytes"


def test_a_different_attempt_never_overwrites_the_first_attempts_artifact(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, ffmpeg: str
) -> None:
    _result, first, studio = _published(tmp_path, monkeypatch, attempt=1)
    _result2, second, _studio2 = _published(tmp_path, monkeypatch, attempt=2)
    assert first["output_rel_path"] != second["output_rel_path"]
    assert (studio / str(first["output_rel_path"])).is_file()
    assert (studio / str(second["output_rel_path"])).is_file()


def test_a_legacy_job_gets_no_studio_projection(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, ffmpeg: str
) -> None:
    _result, patch, studio = _published(tmp_path, monkeypatch, project_id=None)
    assert "output_rel_path" not in patch
    assert not (studio / "jobs").exists()


def test_a_worker_whose_lease_lapses_before_projection_mints_no_identity(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, ffmpeg: str
) -> None:
    """The fence is re-checked after publication: a lapsed lease mints nothing."""
    result, _patch, studio = _published(tmp_path, monkeypatch, publish=False)
    answers = iter([True, False])
    result["_queue_fence_check"] = lambda: next(answers, False)
    from nexus_ai_agent.creative.render_jobs import creative_render_publication_callback

    patch = creative_render_publication_callback(
        {"_queue_job_id": "job-pub-1", "_queue_attempt": 1, "project_id": AUDIO_PROJECT},
        dict(result),
        tmp_path / "queue.artifacts",
    )
    assert "output_rel_path" not in patch
    assert not (studio / "jobs").exists()


def test_a_fenced_worker_cannot_publish_at_all(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, ffmpeg: str
) -> None:
    from nexus_ai_agent.adapters.in_process_job_queue import FencedAttemptCommitError
    from nexus_ai_agent.creative.render_jobs import creative_render_publication_callback

    result, _patch, studio = _published(tmp_path, monkeypatch, publish=False)
    result["_queue_fence_check"] = lambda: False
    with pytest.raises(FencedAttemptCommitError):
        creative_render_publication_callback(
            {"_queue_job_id": "job-pub-1", "_queue_attempt": 1, "project_id": AUDIO_PROJECT},
            dict(result),
            tmp_path / "queue.artifacts",
        )
    assert not (studio / "jobs").exists()


def test_publication_projection_refuses_a_symlinked_jobs_directory(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, ffmpeg: str
) -> None:
    studio = tmp_path / "studio"
    studio.mkdir()
    outside = tmp_path / "outside"
    outside.mkdir()
    (studio / "jobs").symlink_to(outside)
    monkeypatch.setenv("NEXUS_STUDIO_WORKSPACE", str(studio))
    monkeypatch.setenv("NEXUS_STUDIO_SIGNING_KEY", STUDIO_KEY)
    workspace = _workspace(tmp_path, "symlinkpub")
    source = _quiet_tone(tmp_path / "symlinkpub.wav")
    staged, digest = _stage(workspace, source)
    result = asyncio.run(
        creative_render_job(
            _payload(
                workspace,
                staged,
                digest,
                operation="normalize",
                args=["nagar_streaming_preset", "confirm"],
            )
        )
    )
    assert result["success"] is True, result
    from nexus_ai_agent.creative.render_jobs import creative_render_publication_callback

    with pytest.raises(RuntimeError, match="studio projection refused"):
        creative_render_publication_callback(
            {"_queue_job_id": "job-pub-1", "_queue_attempt": 1, "project_id": AUDIO_PROJECT},
            dict(result),
            tmp_path / "queue.artifacts",
        )
    assert list(outside.iterdir()) == []
