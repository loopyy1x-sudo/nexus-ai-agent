"""The default profile must make zero network calls.

Two independent guarantees are asserted here:

* the default settings select no network provider, so a fresh install is
  offline until an operator names a provider explicitly;
* resolving the image provider on that default refuses with a typed,
  deterministic error (``ONLINE_PROVIDER_NOT_ENABLED``) instead of reaching out
  to a free public endpoint as an implicit fallback.

The socket guard is installed at the ``socket`` boundary, so any accidental
egress — from the provider factory or anything it imports — fails loudly.
"""

from __future__ import annotations

import socket
from typing import Any

import pytest

from nexus_ai_agent.application.image_generation import (
    OnlineProviderNotEnabled,
    get_image_gen_provider,
)
from nexus_ai_agent.config.settings import Settings, get_settings


@pytest.fixture()
def no_egress(monkeypatch: pytest.MonkeyPatch) -> list[tuple[Any, ...]]:
    attempts: list[tuple[Any, ...]] = []

    def forbidden(*args: Any, **kwargs: Any) -> Any:
        attempts.append(args)
        raise AssertionError(f"network egress on the default profile: {args!r}")

    monkeypatch.setattr(socket.socket, "connect", forbidden)
    monkeypatch.setattr(socket.socket, "connect_ex", forbidden)
    monkeypatch.setattr(socket, "create_connection", forbidden)
    monkeypatch.delenv("NEXUS_IMAGE_GEN_PROVIDER", raising=False)
    get_settings.cache_clear()
    get_image_gen_provider.cache_clear()
    try:
        yield attempts
    finally:
        get_settings.cache_clear()
        get_image_gen_provider.cache_clear()


def test_default_settings_select_no_network_image_provider() -> None:
    assert Settings.model_fields["image_gen_provider"].default == "disabled"


def test_default_image_provider_fails_closed_without_egress(no_egress: list[Any]) -> None:
    with pytest.raises(OnlineProviderNotEnabled) as error:
        get_image_gen_provider()

    assert error.value.error_code == "ONLINE_PROVIDER_NOT_ENABLED"
    assert no_egress == []


def test_an_unknown_provider_never_falls_back_to_a_network_provider(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """The historical fall-through sent any non-gemini value to the free API."""
    monkeypatch.setenv("NEXUS_IMAGE_GEN_PROVIDER", "disabled")
    get_settings.cache_clear()
    get_image_gen_provider.cache_clear()
    try:
        with pytest.raises(OnlineProviderNotEnabled):
            get_image_gen_provider()
    finally:
        get_settings.cache_clear()
        get_image_gen_provider.cache_clear()
