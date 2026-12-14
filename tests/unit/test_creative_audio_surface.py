"""Telegram ``/audio`` surface: Level C, argv typing and the confirmation binding.

The mapper is pure, so most assertions drive it without a bot.  The handler
tests use duck-typed fakes (no PTB, no network) and prove the three things the
surface is responsible for:

* a normalization *previews* and refuses until the caller types ``confirm``;
* the confirmed job's durable key is the ``(user, chat, source digest, profile,
  "confirm")`` tuple, so replaying the confirmation is the same job;
* invalid argv is refused with translated copy and never enqueued.
"""

from __future__ import annotations

import asyncio
from types import SimpleNamespace
from typing import Any

import pytest

from nexus_ai_agent.bot.creative_surface import (
    CreativeErrorCode,
    CreativeFailure,
    CreativeRequest,
    CreativeSurfaceMapper,
    audio_confirmation_key,
    build_creative_handlers,
)

DIGEST = "a" * 64


class _FakeQueue:
    def __init__(self) -> None:
        self.calls: list[dict[str, Any]] = []

    async def enqueue(self, *, job_type: str, idempotency_key: str, payload: dict[str, Any]) -> str:
        self.calls.append(
            {"job_type": job_type, "idempotency_key": idempotency_key, "payload": payload}
        )
        return f"job-{len(self.calls)}"


class _FakeFile:
    def __init__(self, data: bytes, path: str) -> None:
        self._data = data
        self.file_path = path

    async def download_to_drive(self, destination: Any) -> None:
        from pathlib import Path

        Path(destination).write_bytes(self._data)


class _FakeBot:
    def __init__(self, data: bytes, path: str = "audio/voice.wav") -> None:
        self._file = _FakeFile(data, path)

    async def get_file(self, file_id: str) -> _FakeFile:
        assert file_id == "file-1"
        return self._file


class _FakeMessage:
    def __init__(self, message_id: int = 41, duration: int = 4) -> None:
        self.message_id = message_id
        self.reply_to_message = SimpleNamespace(
            video=None,
            document=None,
            audio=SimpleNamespace(file_id="file-1", duration=duration, file_size=2048),
        )
        self.replies: list[str] = []

    async def reply_text(self, text: str) -> None:
        self.replies.append(text)


def _update(message: _FakeMessage | None = None) -> Any:
    return SimpleNamespace(
        message=message or _FakeMessage(),
        effective_user=SimpleNamespace(id=7, language_code="en"),
        effective_chat=SimpleNamespace(id=8),
    )


def _context(*args: str, bot: Any | None = None) -> Any:
    return SimpleNamespace(args=list(args), bot=bot)


# --------------------------------------------------------------------------- #
# mapper: pure argv typing
# --------------------------------------------------------------------------- #


def _request(operation: str, args: tuple[str, ...] = (), **overrides: Any) -> CreativeRequest:
    base: dict[str, Any] = {
        "command": "audio",
        "operation": operation,
        "args": args,
        "media_file_id": "file-1",
        "media_duration_s": 4.0,
        "media_file_size": 2048,
    }
    base.update(overrides)
    return CreativeRequest(**base)


def test_audio_allowed_set_is_exactly_the_three_engine_operations() -> None:
    assert CreativeSurfaceMapper.ALLOWED["audio"] == frozenset({"beats", "normalize", "denoise"})
    # The pack's other audio ids stay unreachable from the surface.
    for refused in ("remove_vocal", "deess", "duck_music", "beat_sync_cut"):
        mapped = CreativeSurfaceMapper().map(_request(refused))
        assert isinstance(mapped, CreativeFailure)
        assert mapped.code is CreativeErrorCode.INVALID_REQUEST


def test_normalize_without_confirm_is_a_preview_not_a_job() -> None:
    mapped = CreativeSurfaceMapper().map(_request("normalize", ("nagar_streaming_preset",)))
    assert isinstance(mapped, CreativeFailure)
    assert mapped.code is CreativeErrorCode.CONFIRMATION_REQUIRED
    assert mapped.message_key == "creative.audio.preview_normalize"
    assert mapped.params == {
        "profile": "nagar_streaming_preset",
        "lufs": -14.0,
        "dbtp": -1.0,
        "lra": 11.0,
    }


def test_normalize_with_confirm_is_admitted() -> None:
    mapped = CreativeSurfaceMapper().map(_request("normalize", ("ebu_r128_broadcast", "confirm")))
    assert isinstance(mapped, CreativeRequest)
    assert mapped.args == ("ebu_r128_broadcast", "confirm")


@pytest.mark.parametrize(
    "args",
    [
        ("custom", "1", "2", "3", "confirm"),  # custom targets are API-only
        ("bogus_profile", "confirm"),
        ("nagar_streaming_preset", "-16", "confirm"),  # locked profile takes no targets
        ("nagar_streaming_preset", "confirm", "extra"),
    ],
)
def test_invalid_normalize_argv_is_refused(args: tuple[str, ...]) -> None:
    mapped = CreativeSurfaceMapper().map(_request("normalize", args))
    assert isinstance(mapped, CreativeFailure)
    assert mapped.message_key == "creative.audio.invalid_args"


@pytest.mark.parametrize("strength", ["2.0", "-0.1", "loud"])
def test_invalid_denoise_strength_is_refused(strength: str) -> None:
    mapped = CreativeSurfaceMapper().map(_request("denoise", (strength,)))
    assert isinstance(mapped, CreativeFailure)
    assert mapped.message_key == "creative.audio.invalid_args"


def test_denoise_argv_is_typed() -> None:
    mapper = CreativeSurfaceMapper()
    assert isinstance(mapper.map(_request("denoise", ())), CreativeRequest)
    assert isinstance(mapper.map(_request("denoise", ("0.8", "nospeech"))), CreativeRequest)
    assert isinstance(mapper.map(_request("denoise", ("0.0",))), CreativeRequest)


def test_beats_takes_no_arguments() -> None:
    mapped = CreativeSurfaceMapper().map(_request("beats", ("fast",)))
    assert isinstance(mapped, CreativeFailure)
    assert mapped.message_key == "creative.audio.invalid_args"


def test_audio_requires_a_replied_media() -> None:
    mapped = CreativeSurfaceMapper().map(_request("beats", (), media_file_id=None))
    assert isinstance(mapped, CreativeFailure)
    assert mapped.code is CreativeErrorCode.NOT_REPLIED


def test_audio_respects_the_telegram_caps() -> None:
    mapper = CreativeSurfaceMapper()
    too_long = mapper.map(_request("beats", (), media_duration_s=31.0))
    assert isinstance(too_long, CreativeFailure)
    assert too_long.code is CreativeErrorCode.LIMIT_EXCEEDED
    too_big = mapper.map(_request("beats", (), media_file_size=51 * 1024 * 1024))
    assert isinstance(too_big, CreativeFailure)
    assert too_big.code is CreativeErrorCode.MEDIA_TOO_LARGE


# --------------------------------------------------------------------------- #
# Level C binding
# --------------------------------------------------------------------------- #


def test_confirmation_key_is_derived_from_media_and_profile() -> None:
    base = audio_confirmation_key(
        user_id=7, chat_id=8, input_sha256=DIGEST, profile="nagar_streaming_preset"
    )
    assert base.startswith("creative:audio-confirm:")
    assert base == audio_confirmation_key(
        user_id=7, chat_id=8, input_sha256=DIGEST, profile="nagar_streaming_preset"
    )
    assert base != audio_confirmation_key(
        user_id=7, chat_id=8, input_sha256="b" * 64, profile="nagar_streaming_preset"
    )
    assert base != audio_confirmation_key(
        user_id=7, chat_id=8, input_sha256=DIGEST, profile="ebu_r128_broadcast"
    )
    assert base != audio_confirmation_key(
        user_id=9, chat_id=8, input_sha256=DIGEST, profile="nagar_streaming_preset"
    )


# --------------------------------------------------------------------------- #
# handlers: staging → payload → one queue
# --------------------------------------------------------------------------- #


def test_handler_map_is_the_public_command_vocabulary() -> None:
    handlers = build_creative_handlers(_FakeQueue())  # type: ignore[arg-type]
    assert sorted(handlers) == ["audio", "caption", "edit", "grade"]


def test_beats_is_enqueued_with_the_measured_digest(tmp_path: Any, monkeypatch: Any) -> None:
    monkeypatch.setenv("CREATIVE_TEMP_DIR", str(tmp_path))
    from nexus_ai_agent.config import settings as settings_module

    settings_module.get_settings.cache_clear()
    queue = _FakeQueue()
    handlers = build_creative_handlers(queue)  # type: ignore[arg-type]
    update = _update()
    asyncio.run(handlers["audio"](update, _context("beats", bot=_FakeBot(b"RIFF-audio"))))
    settings_module.get_settings.cache_clear()

    assert len(queue.calls) == 1
    call = queue.calls[0]
    assert call["job_type"] == "creative_render"
    payload = call["payload"]
    assert payload["command"] == "audio"
    assert payload["operation"] == "beats"
    assert payload["args"] == []
    import hashlib

    assert payload["input_sha256"] == hashlib.sha256(b"RIFF-audio").hexdigest()
    assert payload["idempotency_key"] == "creative:7:8:41"
    assert update.message.replies and "beats" in update.message.replies[-1]


def test_normalize_preview_replies_and_never_enqueues(tmp_path: Any, monkeypatch: Any) -> None:
    monkeypatch.setenv("CREATIVE_TEMP_DIR", str(tmp_path))
    from nexus_ai_agent.config import settings as settings_module

    settings_module.get_settings.cache_clear()
    queue = _FakeQueue()
    handlers = build_creative_handlers(queue)  # type: ignore[arg-type]
    update = _update()
    asyncio.run(
        handlers["audio"](
            update, _context("normalize", "nagar_streaming_preset", bot=_FakeBot(b"audio"))
        )
    )
    settings_module.get_settings.cache_clear()
    assert queue.calls == []
    assert "-14" in update.message.replies[-1]


def test_confirmed_normalize_uses_the_level_c_key(tmp_path: Any, monkeypatch: Any) -> None:
    monkeypatch.setenv("CREATIVE_TEMP_DIR", str(tmp_path))
    from nexus_ai_agent.config import settings as settings_module

    settings_module.get_settings.cache_clear()
    queue = _FakeQueue()
    handlers = build_creative_handlers(queue)  # type: ignore[arg-type]
    data = b"same-audio-bytes"
    asyncio.run(
        handlers["audio"](
            _update(),
            _context("normalize", "nagar_streaming_preset", "confirm", bot=_FakeBot(data)),
        )
    )
    asyncio.run(
        handlers["audio"](
            _update(_FakeMessage(message_id=42)),
            _context("normalize", "nagar_streaming_preset", "confirm", bot=_FakeBot(data)),
        )
    )
    settings_module.get_settings.cache_clear()

    assert len(queue.calls) == 2
    first, second = queue.calls
    assert first["idempotency_key"].startswith("creative:audio-confirm:")
    assert first["idempotency_key"] == second["idempotency_key"], (
        "a replayed confirmation for the same media must be the same job"
    )
    assert first["payload"]["args"] == ["nagar_streaming_preset", "confirm"]
    assert first["payload"]["input_sha256"] == second["payload"]["input_sha256"]


def test_invalid_argv_never_enqueues(tmp_path: Any, monkeypatch: Any) -> None:
    monkeypatch.setenv("CREATIVE_TEMP_DIR", str(tmp_path))
    from nexus_ai_agent.config import settings as settings_module

    settings_module.get_settings.cache_clear()
    queue = _FakeQueue()
    handlers = build_creative_handlers(queue)  # type: ignore[arg-type]
    update = _update()
    asyncio.run(handlers["audio"](update, _context("denoise", "2.5", bot=_FakeBot(b"x"))))
    settings_module.get_settings.cache_clear()
    assert queue.calls == []
    assert update.message.replies, "the refusal must be answered"
