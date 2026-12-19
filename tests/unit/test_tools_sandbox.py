from __future__ import annotations

import asyncio
from pathlib import Path
from unittest.mock import patch

import pytest

from nexus_ai_agent.application.principal import PrincipalId
from nexus_ai_agent.cli import app as cli_app
from nexus_ai_agent.config.settings import Settings
from nexus_ai_agent.tools.base import BaseTool, RiskLevel
from nexus_ai_agent.tools.files import (
    CAPABILITY_FILE_LIST,
    CAPABILITY_FILE_READ,
    CAPABILITY_FILE_WRITE,
    ListDirTool,
    ReadFileTool,
    WorkspaceConfigurationError,
    WriteFileTool,
    _resolve_sandboxed,
    resolve_configured_workspace_root,
)
from nexus_ai_agent.tools.registry import ToolRegistry
from nexus_ai_agent.tools.system_shell import ShellTool


class _RaisingCapabilityTool(BaseTool):
    name = "cap_boom"
    description = "Raises internally."
    risk_level = RiskLevel.SAFE
    required_capability = "cap:boom"

    async def execute(self, inputs: dict) -> dict:
        raise RuntimeError("secret internal path /srv/private/key.pem")


class _CancellingTool(BaseTool):
    name = "cancel_me"
    description = "Raises CancelledError."
    risk_level = RiskLevel.SAFE
    required_capability = "cap:cancel"

    async def execute(self, inputs: dict) -> dict:
        raise asyncio.CancelledError()


class _EchoLegacyTool(BaseTool):
    name = "echo_legacy"
    description = "Legacy tool without required_capability."
    risk_level = RiskLevel.SAFE

    async def execute(self, inputs: dict) -> dict:
        return {"success": True, "output": str(inputs.get("msg", "")), "error": None}


@pytest.mark.asyncio
async def test_read_file_path_traversal(tmp_path, monkeypatch):
    monkeypatch.setenv("NEXUS_WORKSPACE_ROOT", str(tmp_path))
    tool = ReadFileTool()
    result = await tool.execute({"path": "../../../etc/passwd"})
    assert result["success"] is False
    assert result["error"]
    assert result["error_code"] == "path_outside_workspace"
    assert str(tmp_path) not in result["error"]


@pytest.mark.asyncio
async def test_write_file_sandboxed(tmp_path, monkeypatch):
    monkeypatch.setenv("NEXUS_WORKSPACE_ROOT", str(tmp_path))
    tool = WriteFileTool()
    result = await tool.execute({"path": "notes/hello.txt", "content": "hi"})
    assert result["success"] is True
    assert result["output"] == "Wrote notes/hello.txt"
    assert str(tmp_path) not in result["output"]
    assert (tmp_path / "notes" / "hello.txt").exists()


@pytest.mark.asyncio
async def test_shell_blocked_by_default(tmp_path: Path):
    registry = ToolRegistry(enable_shell=False, workspace_root=tmp_path)
    registry.register(ShellTool(enable_shell=False, workspace_root=tmp_path))
    result = await registry.run("shell", {"command": "ls"})
    assert result["success"] is False
    assert "disabled" in (result["error"] or "").lower()


@pytest.mark.asyncio
async def test_shell_allowlist(tmp_path: Path):
    registry = ToolRegistry(enable_shell=True, workspace_root=tmp_path)
    registry.register(ShellTool(enable_shell=True, workspace_root=tmp_path))
    result = await registry.run("shell", {"command": "rm -rf /"}, policy={"confirmed": True})
    assert result["success"] is False
    assert "not allowed" in (result["error"] or "").lower()


def test_settings_default_workspace_is_dedicated_and_reads_nexus_env(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.delenv("NEXUS_WORKSPACE_ROOT", raising=False)
    monkeypatch.delenv("WORKSPACE_ROOT", raising=False)
    assert Settings(_env_file=None).workspace_root == "data/workspace"
    monkeypatch.setenv("NEXUS_WORKSPACE_ROOT", "custom/ws")
    assert Settings(_env_file=None).workspace_root == "custom/ws"


def test_resolve_configured_workspace_root_rejects_unsafe_configs(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.chdir(tmp_path)
    with pytest.raises(WorkspaceConfigurationError, match="not configured"):
        resolve_configured_workspace_root(env={})
    for bad in ("", "   ", ".", "./", "..", "../escape", "sub/../escape", "/", "bad\x00ws"):
        with pytest.raises(WorkspaceConfigurationError):
            resolve_configured_workspace_root(bad)
    with pytest.raises(WorkspaceConfigurationError, match="traversal"):
        resolve_configured_workspace_root(str(tmp_path / "a" / ".." / "b"))
    with pytest.raises(WorkspaceConfigurationError, match="must be a path"):
        resolve_configured_workspace_root(123)  # type: ignore[arg-type]
    with pytest.raises(WorkspaceConfigurationError, match="current working directory"):
        resolve_configured_workspace_root(tmp_path)

    file_root = tmp_path / "afile"
    file_root.write_text("x", encoding="utf-8")
    with pytest.raises(WorkspaceConfigurationError, match="not a directory"):
        resolve_configured_workspace_root(file_root)

    target = tmp_path / "real_ws"
    target.mkdir()
    link = tmp_path / "link_ws"
    link.symlink_to(target)
    with pytest.raises(WorkspaceConfigurationError, match="symlink"):
        resolve_configured_workspace_root(link)

    for sentinel in (".git", ".env", "pyproject.toml"):
        app_dir = tmp_path / f"app_{sentinel.strip('.')}"
        app_dir.mkdir()
        (app_dir / sentinel).touch()
        with pytest.raises(WorkspaceConfigurationError, match="application root"):
            resolve_configured_workspace_root(app_dir)

    missing = tmp_path / "dedicated_missing"
    resolved = resolve_configured_workspace_root(missing)
    assert resolved == missing.resolve()
    assert not missing.exists()

    with patch("nexus_ai_agent.tools.files.os.lstat", side_effect=PermissionError("denied")):
        with pytest.raises(WorkspaceConfigurationError, match="inspected safely"):
            resolve_configured_workspace_root(target)

    # Relative dedicated subdirectory succeeds without matching cwd
    rel_resolved = resolve_configured_workspace_root("data/workspace")
    assert rel_resolved == (tmp_path / "data" / "workspace").resolve()
    assert _resolve_sandboxed("note.txt", workspace_root=target) == (target / "note.txt").resolve()


@pytest.mark.asyncio
async def test_unbound_file_tools_fail_closed_without_env(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.delenv("NEXUS_WORKSPACE_ROOT", raising=False)
    for tool in (ReadFileTool(), WriteFileTool(), ListDirTool()):
        result = await tool.execute({"path": "note.txt", "content": "x"})
        assert result["success"] is False
        assert result["error_code"] == "workspace_not_configured"

    monkeypatch.setenv("NEXUS_WORKSPACE_ROOT", ".")
    res = await ReadFileTool().execute({"path": "pyproject.toml"})
    assert res["success"] is False
    assert res["error_code"] == "workspace_invalid_config"

    with pytest.raises(ValueError, match="must not be empty"):
        ToolRegistry(workspace_root="")


@pytest.mark.asyncio
async def test_registry_authorization_and_capability_separation(tmp_path: Path) -> None:
    ws = tmp_path / "ws"
    ws.mkdir()
    (ws / "note.txt").write_text("hello", encoding="utf-8")
    principal = PrincipalId.new()

    registry = ToolRegistry(workspace_root=ws, require_authorization=True)
    registry.register(ReadFileTool())
    registry.register(WriteFileTool())
    registry.register(ListDirTool())

    # Missing principal fails closed even if inputs attempt to spoof identity/confirmation
    denied = await registry.run(
        "write_file",
        {"path": "pwn.txt", "content": "x", "principal": "user:alice", "confirmed": True},
        policy={"confirmed": True},
    )
    assert denied["success"] is False
    assert denied["error_code"] == "authorization_required"
    assert not (ws / "pwn.txt").exists()

    # Non-PrincipalId fails closed
    bad_principal = await registry.run(
        "read_file",
        {"path": "note.txt"},
        principal="user:alice",  # type: ignore[arg-type]
    )
    assert bad_principal["success"] is False
    assert bad_principal["error_code"] == "authorization_required"

    # Read capability permits read_file, denies write_file and list_dir
    ok_read = await registry.run(
        "read_file",
        {"path": "note.txt"},
        principal=principal,
        granted_capabilities={CAPABILITY_FILE_READ},
    )
    assert ok_read["success"] is True and ok_read["output"] == "hello"

    no_write = await registry.run(
        "write_file",
        {"path": "new.txt", "content": "data"},
        policy={"confirmed": True},
        principal=principal,
        granted_capabilities={CAPABILITY_FILE_READ},
    )
    assert no_write["success"] is False
    assert no_write["error_code"] == "permission_denied"
    assert not (ws / "new.txt").exists()

    no_list = await registry.run(
        "list_dir",
        {"path": "."},
        principal=principal,
        granted_capabilities={CAPABILITY_FILE_READ},
    )
    assert no_list["success"] is False
    assert no_list["error_code"] == "permission_denied"

    # Confirmation is strictly separate and still required after authorization
    needs_confirm = await registry.run(
        "write_file",
        {"path": "new.txt", "content": "data"},
        principal=principal,
        granted_capabilities={CAPABILITY_FILE_WRITE},
    )
    assert needs_confirm["needs_confirmation"] is True

    ok_write = await registry.run(
        "write_file",
        {"path": "new.txt", "content": "data"},
        policy={"confirmed": True},
        principal=principal,
        granted_capabilities={CAPABILITY_FILE_WRITE},
    )
    assert ok_write["success"] is True

    ok_list = await registry.run(
        "list_dir",
        {"path": "."},
        principal=principal,
        granted_capabilities={CAPABILITY_FILE_LIST},
    )
    assert ok_list["success"] is True and "new.txt" in ok_list["output"]

    # Invalid policy mapping fails closed
    bad_policy = await registry.run(
        "read_file",
        {"path": "note.txt"},
        policy="not-a-dict",  # type: ignore[arg-type]
        principal=principal,
        granted_capabilities={CAPABILITY_FILE_READ},
    )
    assert bad_policy["success"] is False
    assert bad_policy["error_code"] == "invalid_policy"


@pytest.mark.asyncio
async def test_registry_authorizer_callback_and_sanitized_errors(tmp_path: Path) -> None:
    calls: list[tuple[str, str, str]] = []

    def authorizer(principal: PrincipalId, tool_name: str, capability: str) -> bool:
        calls.append((str(principal), tool_name, capability))
        return capability == "echo_legacy" or capability == "cap:boom"

    alice = PrincipalId.new()
    registry = ToolRegistry(workspace_root=tmp_path, authorizer=authorizer)
    registry.register(_RaisingCapabilityTool())
    registry.register(_CancellingTool())
    registry.register(_EchoLegacyTool())

    # Unexpected exception in capability-scoped tool is sanitized
    boom = await registry.run("cap_boom", {}, principal=alice)
    assert boom["success"] is False
    assert boom["error_code"] == "internal_error"
    assert "secret" not in boom["error"]
    assert "/srv/private" not in boom["error"]

    # Non-capability tool authorized path succeeds
    ok = await registry.run("echo_legacy", {"msg": "hi"}, principal=alice)
    assert ok["success"] is True and ok["output"] == "hi"

    # Authorizer denial on non-capability tool fails closed
    def deny_all(_p: PrincipalId, _t: str, _c: str) -> bool:
        return False

    denying = ToolRegistry(authorizer=deny_all)
    denying.register(_EchoLegacyTool())
    denying.register(_RaisingCapabilityTool())
    assert (await denying.run("echo_legacy", {}, principal=alice))["error_code"] == (
        "permission_denied"
    )
    assert (await denying.run("cap_boom", {}, principal=alice))["error_code"] == (
        "permission_denied"
    )

    # CancelledError propagates
    cancelling = ToolRegistry()
    cancelling.register(_CancellingTool())
    with pytest.raises(asyncio.CancelledError):
        await cancelling.run("cancel_me", {})


def test_cli_does_not_mutate_process_workspace_env(monkeypatch: pytest.MonkeyPatch) -> None:
    from typer.testing import CliRunner

    runner = CliRunner()
    monkeypatch.setenv("NEXUS_WORKSPACE_ROOT", "sentinel/keep-me")
    with patch("nexus_ai_agent.config.settings.get_settings") as mock_settings:
        mock_settings.return_value = Settings(
            _env_file=None,
            workspace_root="data/workspace",
        )
        # Smoke runs offline with FakeLLMProvider and must not overwrite NEXUS_WORKSPACE_ROOT
        result = runner.invoke(cli_app, ["smoke", "hello"])
    import os

    assert os.environ.get("NEXUS_WORKSPACE_ROOT") == "sentinel/keep-me"
    # Even if optional runtime deps are absent, the CLI must never leave env mutated.
    assert result is not None
