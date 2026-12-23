"""``run-bot`` must fail closed, and earlier, when no model is configured.

Telegram stays preserved but disabled outside v1.  The only intended behaviour
change of the fail-closed LLM factory is that the command now stops *before*
constructing the bot application, with a deterministic error, instead of
starting a long poll against a provider that cannot answer.

These tests prove, without any network access:

* an unsafe workspace is still reported as a workspace error (the boundary is
  validated first, so a missing model cannot mask it);
* with a valid workspace and no provider/model, the command exits non-zero with
  ``MODEL_NOT_INSTALLED`` and ``build_application`` is never called;
* with ``NEXUS_ALLOW_FAKE_LLM=1`` the command proceeds to build the application
  exactly as before (the opt-in path is unchanged).
"""

from __future__ import annotations

from pathlib import Path
from typing import Any
from unittest.mock import patch

import pytest
from typer.testing import CliRunner

from nexus_ai_agent.cli import app as cli_app
from nexus_ai_agent.config.settings import Settings

runner = CliRunner()


def _settings(tmp_path: Path, **overrides: Any) -> Settings:
    workspace = tmp_path / "ws"
    workspace.mkdir(exist_ok=True)
    base: dict[str, Any] = {
        "_env_file": None,
        "workspace_root": str(workspace),
        "db_path": str(tmp_path / "state.sqlite3"),
        "NEXUS_ALLOW_FAKE_LLM": False,
        "enable_shell": False,
    }
    base.update(overrides)
    return Settings(**base)


def test_unsafe_workspace_is_reported_before_the_model_error(tmp_path: Path) -> None:
    """A workspace fault is never masked by MODEL_NOT_INSTALLED."""
    with patch("nexus_ai_agent.config.settings.get_settings") as get_settings:
        get_settings.return_value = _settings(tmp_path, workspace_root="/proc/forbidden")
        result = runner.invoke(cli_app, ["run-bot", "--mode", "polling"])

    assert result.exit_code == 1
    assert "Invalid or unsafe workspace configuration." in result.output
    assert "MODEL_NOT_INSTALLED" not in result.output


def test_run_bot_stops_before_polling_when_no_model_is_installed(tmp_path: Path) -> None:
    """No provider, no model: exit non-zero and never construct the bot."""
    built: list[Any] = []

    def _forbidden_build(*args: Any, **kwargs: Any) -> Any:
        built.append((args, kwargs))
        raise AssertionError("the bot application must not be built without a model")

    with (
        patch("nexus_ai_agent.config.settings.get_settings") as get_settings,
        patch("nexus_ai_agent.bot.app.build_application", _forbidden_build),
    ):
        get_settings.return_value = _settings(tmp_path)
        result = runner.invoke(cli_app, ["run-bot", "--mode", "polling"])

    assert built == []
    assert result.exit_code != 0
    assert "MODEL_NOT_INSTALLED" in result.output
    assert "Starting bot in polling mode" not in result.output


def test_run_bot_keeps_working_when_the_fake_llm_is_explicitly_allowed(
    tmp_path: Path,
) -> None:
    """The documented opt-in path still reaches the application build."""
    calls: list[str] = []

    class _Stop(Exception):
        pass

    def _build(*args: Any, **kwargs: Any) -> Any:
        calls.append("built")
        raise _Stop("stop before polling")

    with (
        patch("nexus_ai_agent.config.settings.get_settings") as get_settings,
        patch("nexus_ai_agent.bot.app.build_application", _build),
    ):
        get_settings.return_value = _settings(tmp_path, NEXUS_ALLOW_FAKE_LLM=True)
        result = runner.invoke(cli_app, ["run-bot", "--mode", "polling"])

    assert calls == ["built"]
    assert result.exit_code != 0  # _Stop aborted the command
    assert "LLM engine" in result.output


@pytest.mark.parametrize("mode", ["polling", "webhook"])
def test_no_mode_reaches_the_network_without_a_model(tmp_path: Path, mode: str) -> None:
    with (
        patch("nexus_ai_agent.config.settings.get_settings") as get_settings,
        patch("nexus_ai_agent.bot.app.build_application") as build,
    ):
        get_settings.return_value = _settings(tmp_path)
        result = runner.invoke(cli_app, ["run-bot", "--mode", mode])

    build.assert_not_called()
    assert result.exit_code != 0
    assert "MODEL_NOT_INSTALLED" in result.output
