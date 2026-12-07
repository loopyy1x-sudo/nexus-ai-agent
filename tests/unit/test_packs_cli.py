"""Golden tests for ``nexus packs doctor`` (task-155).

The doctor is the single health check that combines manifest verification,
runtime capability resolution and composition consistency.  The healthy path
drives the real registry; every failure path injects exactly one issue so the
exit code is proven, not assumed.
"""

from __future__ import annotations

import json
from types import SimpleNamespace
from typing import Any

import pytest
from typer.testing import CliRunner

from nexus_ai_agent.cli import app

runner = CliRunner()


def _invoke(*args: str) -> Any:
    return runner.invoke(app, ["packs", "doctor", *args])


def test_doctor_reports_a_healthy_composition() -> None:
    result = _invoke()
    assert result.exit_code == 0, result.output
    assert "capability pack(s) checked" in result.output
    assert "packs doctor: healthy" in result.output


def test_doctor_json_is_machine_readable_and_healthy() -> None:
    result = _invoke("--json")
    assert result.exit_code == 0, result.output
    payload = json.loads(result.output)
    assert payload["ok"] is True
    assert payload["problems"] == []
    assert payload["composition_issues"] == []
    assert payload["stale_capabilities"] == {}
    assert len(payload["packs"]) >= 9
    assert all(row["ok"] for row in payload["packs"])


def test_doctor_fails_closed_on_a_composition_issue(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(
        "nexus_ai_agent.creative.packs.runtime.composition_issues",
        lambda root=None: ("pack directory 'x' ships a manifest but has no composition entry",),
    )
    result = _invoke()
    assert result.exit_code == 1, result.output
    assert "composition: pack directory 'x'" in result.output


def test_doctor_fails_closed_on_a_stale_capability(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(
        "nexus_ai_agent.creative.packs.runtime.stale_capabilities",
        lambda: {"nexus.fake.pack": ("fake.op",)},
    )
    result = _invoke()
    assert result.exit_code == 1, result.output
    assert "stale: nexus.fake.pack: fake.op" in result.output


def test_doctor_fails_closed_on_a_manifest_error(monkeypatch: pytest.MonkeyPatch) -> None:
    issue = SimpleNamespace(code="bad_manifest", message="boom", severity="error")
    report = SimpleNamespace(ok=False, errors=(issue,), signature_state="placeholder")
    manifest = SimpleNamespace(version="1.0.0", capabilities=("fake.op",))
    pack = SimpleNamespace(
        package_id="nexus.fake.pack",
        manifest=manifest,
        report=report,
        active=False,
        pending_capabilities=(),
    )

    class _Registry:
        def register_builtin(self) -> list[Any]:
            return [pack]

        def builtin_packs(self) -> list[Any]:
            return [pack]

    monkeypatch.setattr("nexus_ai_agent.cli._packs_registry", lambda: _Registry())
    result = _invoke()
    assert result.exit_code == 1, result.output
    assert "nexus.fake.pack: bad_manifest: boom" in result.output
