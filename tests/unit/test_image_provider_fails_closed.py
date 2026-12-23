"""No image provider is chosen by default, and a silent fallback is impossible.

``pollinations`` is a network service with a data/cost consequence, so it may
only be selected by an operator who named it in ``NEXUS_IMAGE_GEN_PROVIDER``.
A fresh install must refuse rather than quietly reach the internet (the
"no silent fake/external fallback" rule).
"""

from __future__ import annotations

from typing import Any

import pytest

from nexus_ai_agent.application import image_generation
from nexus_ai_agent.application.image_generation import (
    OnlineProviderNotEnabled,
    get_image_gen_provider,
)
from nexus_ai_agent.creative.image_gen.pollinations_adapter import PollinationsAdapter


class _Settings:
    def __init__(self, provider: str) -> None:
        self.image_gen_provider = provider
        self.creative_gemini_api_key = None
        self.image_gen_paid_tier = False
        self.image_gen_model = "gemini-2.5-flash-image"
        self.image_gen_estimated_cost_usd = 0.0


@pytest.fixture(autouse=True)
def _clear_cache() -> Any:
    get_image_gen_provider.cache_clear()
    yield
    get_image_gen_provider.cache_clear()


def test_the_default_provider_is_none_and_refuses(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(image_generation, "get_settings", lambda: _Settings(""))
    with pytest.raises(OnlineProviderNotEnabled) as caught:
        get_image_gen_provider()
    assert caught.value.error_code == "ONLINE_PROVIDER_NOT_ENABLED"
    assert "pollinations" in str(caught.value)


def test_an_unknown_provider_never_falls_back(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(image_generation, "get_settings", lambda: _Settings("openai"))
    with pytest.raises(OnlineProviderNotEnabled):
        get_image_gen_provider()


def test_pollinations_requires_an_explicit_choice(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(image_generation, "get_settings", lambda: _Settings("pollinations"))
    assert isinstance(get_image_gen_provider(), PollinationsAdapter)


def test_the_selected_provider_is_cached_for_the_process(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(image_generation, "get_settings", lambda: _Settings("pollinations"))
    assert get_image_gen_provider() is get_image_gen_provider()
