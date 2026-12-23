"""One workspace root, two accepted names, never two different values.

``NEXUS_STUDIO_WORKSPACE_ROOT`` is the Studio-facing spelling of
``NEXUS_WORKSPACE_ROOT``. Both must resolve to the same field, a disagreement
must fail closed, and the legacy bare ``WORKSPACE_ROOT`` must stay rejected so a
misconfigured deployment cannot silently use a different directory.
"""

from __future__ import annotations

import pytest
from pydantic import ValidationError

from nexus_ai_agent.config.settings import Settings

ROOT = "/srv/nexus-studio-workspace"


def _settings(monkeypatch: pytest.MonkeyPatch, **env: str) -> Settings:
    for name in ("NEXUS_WORKSPACE_ROOT", "NEXUS_STUDIO_WORKSPACE_ROOT", "WORKSPACE_ROOT"):
        monkeypatch.delenv(name, raising=False)
    for name, value in env.items():
        monkeypatch.setenv(name, value)
    return Settings(_env_file=None)


def test_the_studio_name_resolves_to_the_same_field(monkeypatch: pytest.MonkeyPatch) -> None:
    assert _settings(monkeypatch, NEXUS_STUDIO_WORKSPACE_ROOT=ROOT).workspace_root == ROOT


def test_the_canonical_name_still_wins(monkeypatch: pytest.MonkeyPatch) -> None:
    assert _settings(monkeypatch, NEXUS_WORKSPACE_ROOT=ROOT).workspace_root == ROOT


def test_both_names_agreeing_is_accepted(monkeypatch: pytest.MonkeyPatch) -> None:
    settings = _settings(monkeypatch, NEXUS_WORKSPACE_ROOT=ROOT, NEXUS_STUDIO_WORKSPACE_ROOT=ROOT)
    assert settings.workspace_root == ROOT


def test_two_different_roots_fail_closed(monkeypatch: pytest.MonkeyPatch) -> None:
    with pytest.raises(ValidationError, match="Conflicting NEXUS_WORKSPACE_ROOT"):
        _settings(
            monkeypatch,
            NEXUS_WORKSPACE_ROOT=ROOT,
            NEXUS_STUDIO_WORKSPACE_ROOT="/srv/other",
        )


def test_the_legacy_bare_name_is_still_refused(monkeypatch: pytest.MonkeyPatch) -> None:
    with pytest.raises(ValidationError, match="Legacy WORKSPACE_ROOT is unsupported"):
        _settings(monkeypatch, WORKSPACE_ROOT=ROOT)
