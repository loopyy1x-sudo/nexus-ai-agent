"""Audio and audio-less inputs per contract, with typed refusals.

Criterion 6 of claim ``nagar-timeline-trim-studio-lifecycle``: audio inputs
behave per contract and audio-less inputs are refused with TYPED codes —
never a raw FFmpeg filtergraph error under a generic failure, never a
half-written artifact.

The render lane is audio-bearing by contract, so a silent container is
refused with the same ``no_audio_stream`` code the audio lane already uses,
BEFORE any FFmpeg process runs. The admission model refuses cross-lane
field confusion (trim targets on an audio operation and vice versa) with
exact typed validation messages.

Real FFmpeg comes from the documented binary resolution chain (the
imageio-ffmpeg wheel); no codec or probe is mocked.
"""

from __future__ import annotations

import asyncio
import hashlib
import subprocess
from pathlib import Path
from typing import Any

import pytest
from pydantic import ValidationError

from nexus_ai_agent.config import settings as settings_module
from nexus_ai_agent.creative.render_jobs import creative_render_job
from nexus_ai_agent.creative.slideshow.ffmpeg import probe_video, resolve_ffmpeg_bin
from nexus_ai_agent.product.studio_submit import StudioRenderSubmission

#: The one typed message both lanes share for an audio-less container.
AUDIO_LESS_MESSAGE = "the staged container carries no readable audio stream"


def _digest(path: Path) -> str:
    """Bare lowercase SHA-256 of a real file (the payload's canonical spelling)."""
    return hashlib.sha256(path.read_bytes()).hexdigest()


def _encode(path: Path, *, audio: bool) -> None:
    """Encode a deterministic 1-second test clip, optionally with a tone."""
    binary = resolve_ffmpeg_bin()
    command = [
        binary,
        "-hide_banner",
        "-nostdin",
        "-loglevel",
        "error",
        "-f",
        "lavfi",
        "-i",
        "testsrc2=size=160x96:rate=25",
    ]
    if audio:
        command += ["-f", "lavfi", "-i", "sine=frequency=440:sample_rate=48000"]
    command += ["-t", "1", "-pix_fmt", "yuv420p", "-c:v", "libx264", "-y", str(path)]
    subprocess.run(command, check=True, timeout=60)


@pytest.fixture()
def workspace(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    """A job workspace under a private creative temp root (payload trust boundary)."""
    monkeypatch.setenv("CREATIVE_TEMP_DIR", str(tmp_path))
    settings_module.get_settings.cache_clear()
    wd = tmp_path / "creative_audioless01"
    wd.mkdir(parents=True)
    yield wd  # type: ignore[misc]
    settings_module.get_settings.cache_clear()


def _payload(workspace: Path, input_file: Path, **overrides: Any) -> dict[str, Any]:
    base: dict[str, Any] = {
        "command": "edit",
        "operation": "trim",
        "args": ["0", "1"],
        "workspace_dir": str(workspace),
        "input_path": str(input_file),
        "input_sha256": _digest(input_file),
        "media_duration_us": 1_000_000,
        "user_id": 42,
        "chat_id": 4242,
        "lang": "en",
        "idempotency_key": "creative:42:4242:audioless",
    }
    base.update(overrides)
    return base


def _run(payload: dict[str, Any]) -> dict[str, Any]:
    return asyncio.run(creative_render_job(payload))


# ── audio inputs behave per contract ─────────────────────────────────────────


def test_audio_bearing_input_trims_per_contract(workspace: Path) -> None:
    source = workspace / "input.mp4"
    _encode(source, audio=True)
    result = _run(_payload(workspace, source))
    assert result["success"] is True, result
    artifact = Path(result["artifact_path"])
    assert artifact.is_file() and artifact.stat().st_size > 0
    info = probe_video(artifact, binary=resolve_ffmpeg_bin())
    assert info.has_audio is True
    assert 700_000 <= int(result["duration_us"]) <= 1_300_000


# ── audio-less inputs are typed refusals with no partial state ───────────────


def test_audio_less_input_is_a_typed_no_audio_stream_refusal(workspace: Path) -> None:
    source = workspace / "input.mp4"
    _encode(source, audio=False)
    result = _run(_payload(workspace, source))
    assert result["success"] is False
    assert result["error_code"] == "no_audio_stream"
    assert result["error_detail"] == AUDIO_LESS_MESSAGE
    # No partial state: no artifact, no staging leftovers, nothing beyond the
    # staged input the refusal never mutated.
    assert not (workspace / "output.mp4").exists()
    assert list(workspace.glob(".*")) == []
    assert [entry.name for entry in workspace.iterdir()] == ["input.mp4"]


def test_audio_operation_on_audio_less_input_is_a_typed_refusal(workspace: Path) -> None:
    source = workspace / "input.mp4"
    _encode(source, audio=False)
    result = _run(_payload(workspace, source, command="audio", operation="normalize", args=[]))
    assert result["success"] is False
    assert result["error_code"] == "no_audio_stream"
    assert result["error_detail"] == AUDIO_LESS_MESSAGE
    assert [entry.name for entry in workspace.iterdir()] == ["input.mp4"]


def test_audio_operation_on_unreadable_media_is_a_typed_refusal(workspace: Path) -> None:
    source = workspace / "input.mp4"
    source.write_bytes(b"not a container at all")
    result = _run(_payload(workspace, source, command="audio", operation="normalize", args=[]))
    assert result["success"] is False
    assert result["error_code"] == "no_audio_stream"
    assert str(result["error_detail"]).startswith("unreadable media")
    assert [entry.name for entry in workspace.iterdir()] == ["input.mp4"]


def test_trim_on_unreadable_media_is_a_typed_invalid_request(workspace: Path) -> None:
    source = workspace / "input.mp4"
    source.write_bytes(b"not a container at all")
    result = _run(_payload(workspace, source))
    assert result["success"] is False
    assert result["error_code"] == "invalid_request"
    assert str(result["error_detail"]).startswith("unreadable media")
    assert not (workspace / "output.mp4").exists()


# ── admission: cross-lane field confusion is refused with exact messages ─────


def _trim_fields(**over: Any) -> dict[str, Any]:
    fields: dict[str, Any] = {
        "operation": "trim",
        "in_point_us": 0,
        "out_point_us": 500_000,
        "workspace_dir": "/tmp/creative_admission",
        "input_path": "/tmp/creative_admission/input.mp4",
        "media_duration_us": 1_000_000,
        "input_sha256": "0" * 64,
        "idempotency_key": "admission-audio-contract-1",
    }
    fields.update(over)
    return fields


def _audio_fields(**over: Any) -> dict[str, Any]:
    fields: dict[str, Any] = {
        "operation": "normalize",
        "workspace_dir": "/tmp/creative_admission",
        "input_path": "/tmp/creative_admission/input.mp4",
        "media_duration_us": 1_000_000,
        "input_sha256": "0" * 64,
        "idempotency_key": "admission-audio-contract-1",
    }
    fields.update(over)
    return fields


@pytest.mark.parametrize(
    ("fields", "message"),
    [
        (_trim_fields(profile="custom"), "trim does not take audio targets"),
        (_trim_fields(target_lufs=-14.0), "trim does not take audio targets"),
        (_trim_fields(confirmed=True), "trim does not take audio confirmation fields"),
        (_audio_fields(in_point_us=0), "audio operations do not take trim points"),
        (_audio_fields(target_lufs=-14.0), "normalize requires a profile"),
        (_audio_fields(input_sha256=None), "audio operations require input_sha256"),
        (_audio_fields(operation="beats", target_lufs=-14.0), "beats does not take"),
        (_audio_fields(operation="beats", confirmed=True), "beats does not take"),
    ],
)
def test_cross_lane_submission_fields_are_typed_admission_refusals(
    fields: dict[str, Any], message: str
) -> None:
    with pytest.raises(ValidationError, match=message):
        StudioRenderSubmission.model_validate(fields)
