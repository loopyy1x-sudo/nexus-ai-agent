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
    canonical_app_root,
    provision_workspace_root,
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

    # Relative dedicated subdirectory anchors to canonical_app_root, NOT transient cwd
    expected_rel = (canonical_app_root() / "data" / "workspace").resolve()
    rel_resolved = resolve_configured_workspace_root("data/workspace")
    assert rel_resolved == expected_rel
    assert _resolve_sandboxed("note.txt", workspace_root=target) == (target / "note.txt").resolve()

    # Running from two different CWDs produces the exact same canonical workspace
    cwd_a = tmp_path / "cwd_a"
    cwd_b = tmp_path / "cwd_b"
    cwd_a.mkdir()
    cwd_b.mkdir()
    monkeypatch.chdir(cwd_a)
    from_a = resolve_configured_workspace_root("data/workspace")
    monkeypatch.chdir(cwd_b)
    from_b = resolve_configured_workspace_root("data/workspace")
    assert from_a == from_b == expected_rel

    # Application root itself is rejected even when cwd != app_root
    fake_app = tmp_path / "fake_app"
    fake_app.mkdir()
    with pytest.raises(WorkspaceConfigurationError, match="application root"):
        resolve_configured_workspace_root(fake_app, base_dir=fake_app)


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

    # granted_capabilities alone still enforces capability separation
    cap_only = ToolRegistry(workspace_root=ws, require_authorization=False)
    cap_only.register(ReadFileTool())
    cap_only.register(WriteFileTool())
    assert (
        await cap_only.run(
            "write_file",
            {"path": "nope.txt", "content": "x"},
            policy={"confirmed": True},
            granted_capabilities={CAPABILITY_FILE_READ},
        )
    )["error_code"] == "permission_denied"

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

    # Authorizer raising unexpected exception fails closed without leaking sentinel
    def exploding_authorizer(_p: PrincipalId, _t: str, _c: str) -> bool:
        raise RuntimeError("DB_PASSWORD=s3cr3t /srv/internal/auth.db")

    exploding = ToolRegistry(workspace_root=tmp_path, authorizer=exploding_authorizer)
    exploding.register(_EchoLegacyTool())
    exploding_res = await exploding.run("echo_legacy", {}, principal=alice)
    assert exploding_res["success"] is False
    assert exploding_res["error_code"] == "authorization_error"
    assert "s3cr3t" not in str(exploding_res)
    assert "/srv/internal" not in str(exploding_res)

    # Non-bool truthy return from authorizer fails closed (strict `is True`)
    truthy_non_bool = ToolRegistry(
        workspace_root=tmp_path,
        authorizer=lambda _p, _t, _c: "deny",  # type: ignore[arg-type,return-value]
    )
    truthy_non_bool.register(_EchoLegacyTool())
    non_bool_res = await truthy_non_bool.run("echo_legacy", {}, principal=alice)
    assert non_bool_res["success"] is False
    assert non_bool_res["error_code"] == "permission_denied"

    # CancelledError from authorizer propagates cleanly
    def cancelling_authorizer(_p: PrincipalId, _t: str, _c: str) -> bool:
        raise asyncio.CancelledError()

    cancelling_auth = ToolRegistry(authorizer=cancelling_authorizer)
    cancelling_auth.register(_EchoLegacyTool())
    with pytest.raises(asyncio.CancelledError):
        await cancelling_auth.run("echo_legacy", {}, principal=alice)

    # CancelledError propagates
    cancelling = ToolRegistry()
    cancelling.register(_CancellingTool())
    with pytest.raises(asyncio.CancelledError):
        await cancelling.run("cancel_me", {})


def test_cli_does_not_mutate_process_workspace_env(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    import os

    from typer.testing import CliRunner

    runner = CliRunner()
    ws = tmp_path / "cli_ws"
    cwd_a = tmp_path / "cwd_a"
    cwd_b = tmp_path / "cwd_b"
    cwd_a.mkdir()
    cwd_b.mkdir()
    monkeypatch.setenv("NEXUS_WORKSPACE_ROOT", "sentinel/keep-me")
    with patch("nexus_ai_agent.config.settings.get_settings") as mock_settings:
        mock_settings.return_value = Settings(
            _env_file=None,
            workspace_root=str(ws),
        )
        # Smoke provisions fresh workspace with 0o700 and never mutates NEXUS_WORKSPACE_ROOT
        monkeypatch.chdir(cwd_a)
        res_a = runner.invoke(cli_app, ["smoke", "hello"])
        assert res_a.exit_code == 0
        assert ws.is_dir()
        assert (ws.stat().st_mode & 0o777) == 0o700
        monkeypatch.chdir(cwd_b)
        res_b = runner.invoke(cli_app, ["smoke", "hello again"])
        assert res_b.exit_code == 0
    assert os.environ.get("NEXUS_WORKSPACE_ROOT") == "sentinel/keep-me"

    # Unsafe workspace configuration fails cleanly in both smoke and run_bot
    with patch("nexus_ai_agent.config.settings.get_settings") as mock_settings:
        mock_settings.return_value = Settings(_env_file=None, workspace_root=".")
        bad_smoke = runner.invoke(cli_app, ["smoke", "hello"])
        assert bad_smoke.exit_code == 1
        assert "Invalid or unsafe workspace configuration." in bad_smoke.output
        bad_run = runner.invoke(cli_app, ["run-bot"])
        assert bad_run.exit_code == 1
        assert "Invalid or unsafe workspace configuration." in bad_run.output

    # Valid run-bot startup provisions and binds workspace + shell tool without mutating env
    from unittest.mock import MagicMock

    ws_run = tmp_path / "run_bot_ws"
    fake_app = MagicMock()
    with (
        patch("nexus_ai_agent.config.settings.get_settings") as mock_settings,
        patch("nexus_ai_agent.storage.migrations.ensure_startup_schema") as mock_schema,
        patch("nexus_ai_agent.cli.build_llm_provider") as mock_llm,
        patch("nexus_ai_agent.memory.long_term.LongTermMemory"),
        patch("nexus_ai_agent.storage.langgraph_checkpoint.get_checkpointer"),
        patch("nexus_ai_agent.orchestration.graph.compile_graph") as mock_compile,
        patch("nexus_ai_agent.bot.app.build_application", return_value=fake_app),
    ):
        mock_settings.return_value = Settings(
            _env_file=None,
            workspace_root=str(ws_run),
            enable_shell=True,
            db_path=str(tmp_path / "app.sqlite"),
            checkpoint_path=str(tmp_path / "cp.sqlite"),
            vector_path=str(tmp_path / "vec.sqlite"),
        )
        mock_schema.return_value = {"backend": "sqlite", "source": "test"}
        mock_llm.return_value = (MagicMock(), "fake")
        ok_run = runner.invoke(cli_app, ["run-bot"])
    assert ok_run.exit_code == 0
    assert ws_run.is_dir()
    assert (ws_run.stat().st_mode & 0o777) == 0o700
    assert os.environ.get("NEXUS_WORKSPACE_ROOT") == "sentinel/keep-me"
    run_registry = mock_compile.call_args.args[3]
    assert run_registry.workspace_root == ws_run.resolve()
    assert run_registry._require_authorization is True


@pytest.mark.asyncio
async def test_workspace_parent_symlink_owner_mode_toctou_and_provisioning(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    import os
    import stat

    from nexus_ai_agent.tools import files as files_mod
    from nexus_ai_agent.tools import filesystem_policy as policy_mod

    # 1. Symlinked parent component is rejected before .resolve()
    real_parent = tmp_path / "real_parent"
    real_parent.mkdir()
    sym_parent = tmp_path / "sym_parent"
    sym_parent.symlink_to(real_parent)
    with pytest.raises(WorkspaceConfigurationError, match="symlink components"):
        resolve_configured_workspace_root(sym_parent / "ws")
    with pytest.raises(WorkspaceConfigurationError, match="symlink components"):
        provision_workspace_root(sym_parent / "ws")

    # 2. Ancestor lstat permission error fails closed
    real_lstat = os.lstat

    def fail_parent_lstat(path, *args, **kwargs):
        if Path(path) == real_parent:
            raise PermissionError(13, "denied")
        return real_lstat(path, *args, **kwargs)

    monkeypatch.setattr(files_mod.os, "lstat", fail_parent_lstat)
    with pytest.raises(WorkspaceConfigurationError, match="inspected safely"):
        resolve_configured_workspace_root(real_parent / "ws")
    monkeypatch.setattr(files_mod.os, "lstat", real_lstat)

    # 3. Unexpected UID owner rejected at config validation
    owned_ws = tmp_path / "owned_ws"
    owned_ws.mkdir(mode=0o700)
    real_geteuid = os.geteuid
    monkeypatch.setattr(files_mod.os, "geteuid", lambda: real_geteuid() + 1)
    with pytest.raises(WorkspaceConfigurationError, match="unexpected user"):
        resolve_configured_workspace_root(owned_ws)
    monkeypatch.setattr(files_mod.os, "geteuid", real_geteuid)

    # 4. Pre-existing group-writable / world-writable directories rejected
    for bad_mode in (0o775, 0o777):
        wide_ws = tmp_path / f"wide_{bad_mode:o}"
        wide_ws.mkdir()
        wide_ws.chmod(bad_mode)
        assert (stat.S_IMODE(wide_ws.stat().st_mode) & 0o022) != 0
        with pytest.raises(WorkspaceConfigurationError, match="too permissive"):
            resolve_configured_workspace_root(wide_ws)

    # 5. TOCTOU root swap between bind/validation and execute() is caught via inode pin
    swap_ws = tmp_path / "swap_ws"
    swap_ws.mkdir(mode=0o700)
    (swap_ws / "legit.txt").write_text("legit", encoding="utf-8")
    reader = ReadFileTool(swap_ws)
    assert (await reader.execute({"path": "legit.txt"}))["output"] == "legit"
    moved_ws = tmp_path / "moved_ws"
    swap_ws.rename(moved_ws)
    swap_ws.mkdir(mode=0o700)
    (swap_ws / "secret.txt").write_text("attacker-swapped", encoding="utf-8")
    swapped_res = await reader.execute({"path": "secret.txt"})
    assert swapped_res["success"] is False
    assert swapped_res["error_code"] == "workspace_identity_changed"
    assert "attacker-swapped" not in str(swapped_res)

    # 6. Fresh-install provisioning creates missing hierarchy with 0o700 and persists
    fresh_ws = tmp_path / "fresh" / "data" / "workspace"
    assert not fresh_ws.exists()
    # Read tool alone does NOT auto-create missing workspace
    missing_res = await ReadFileTool(fresh_ws).execute({"path": "note.txt"})
    assert missing_res["success"] is False
    assert missing_res["error_code"] == "workspace_unavailable"
    assert not fresh_ws.exists()

    provisioned = provision_workspace_root(fresh_ws)
    assert provisioned == fresh_ws.resolve()
    assert (fresh_ws.stat().st_mode & 0o777) == 0o700
    assert (fresh_ws.parent.stat().st_mode & 0o777) == 0o700
    assert (await WriteFileTool(fresh_ws).execute({"path": "p.txt", "content": "saved"}))[
        "success"
    ] is True
    # Simulated restart with new tool instance reads persisted data
    assert (await ReadFileTool(fresh_ws).execute({"path": "p.txt"}))["output"] == "saved"

    # 7. provision_workspace_root handles concurrent FileExistsError race safely
    race_ws = tmp_path / "race_ws"
    real_mkdir = os.mkdir

    def racing_mkdir(path, mode=0o777, *, dir_fd=None):
        real_mkdir(path, mode=0o700, dir_fd=dir_fd)
        raise FileExistsError(17, "already created by peer")

    monkeypatch.setattr(files_mod.os, "mkdir", racing_mkdir)
    assert provision_workspace_root(race_ws) == race_ws.resolve()
    monkeypatch.setattr(files_mod.os, "mkdir", real_mkdir)

    # 8. provision_workspace_root refuses non-POSIX and open failures
    monkeypatch.setattr(files_mod.os, "name", "unsupported")
    with pytest.raises(policy_mod.FilesystemBoundaryError, match="unavailable"):
        provision_workspace_root(tmp_path / "nonposix_ws")
    monkeypatch.setattr(files_mod.os, "name", "posix")

    monkeypatch.setattr(
        files_mod, "_open_directory", lambda *a, **kw: (_ for _ in ()).throw(PermissionError("no"))
    )
    with pytest.raises(WorkspaceConfigurationError, match="opened safely"):
        provision_workspace_root(tmp_path / "denied_ws")

    # 9. Installed-package layout refuses relative paths (no silent cwd or lib/ fallback)
    #    while still accepting an explicit valid absolute path.
    installed_ws = tmp_path / "explicit_installed_ws"
    installed_ws.mkdir(mode=0o700)
    with patch.object(
        Path,
        "resolve",
        return_value=Path("/usr/lib/python3.11/site-packages/nexus_ai_agent/tools/files.py"),
    ):
        with pytest.raises(WorkspaceConfigurationError, match="installed packages"):
            canonical_app_root()
        with pytest.raises(WorkspaceConfigurationError, match="installed packages"):
            resolve_configured_workspace_root("data/workspace")
    with patch(
        "nexus_ai_agent.tools.files.canonical_app_root",
        side_effect=WorkspaceConfigurationError("installed packages"),
    ):
        assert resolve_configured_workspace_root(installed_ws) == installed_ws.resolve()

    # 10. Leaf lstat permission error and mid-loop provision open error fail closed
    real_lstat2 = os.lstat

    def fail_leaf_lstat(path, *args, **kwargs):
        if Path(path) == installed_ws:
            raise PermissionError(13, "denied")
        return real_lstat2(path, *args, **kwargs)

    # Bypass ancestor check so the leaf lstat branch itself is exercised
    with (
        patch("nexus_ai_agent.tools.files._reject_symlink_ancestors"),
        patch("nexus_ai_agent.tools.files.os.lstat", side_effect=fail_leaf_lstat),
    ):
        with pytest.raises(WorkspaceConfigurationError, match="inspected safely"):
            resolve_configured_workspace_root(installed_ws)

    call_count = {"n": 0}
    real_open_dir = files_mod._open_directory

    def fail_second_open(name, *, dir_fd=None):
        call_count["n"] += 1
        if call_count["n"] == 2:
            raise PermissionError(13, "denied")
        return real_open_dir(name, dir_fd=dir_fd)

    with patch("nexus_ai_agent.tools.files._open_directory", side_effect=fail_second_open):
        with pytest.raises(WorkspaceConfigurationError, match="opened safely"):
            provision_workspace_root(tmp_path / "open_fail_ws")


@pytest.mark.asyncio
async def test_s1_5_graph_and_executor_principal_propagation_and_durability(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    import errno

    from langgraph.checkpoint.memory import MemorySaver

    from nexus_ai_agent.agents.executor_agent import ExecutorAgent
    from nexus_ai_agent.llm.fake_llm import FakeLLMProvider
    from nexus_ai_agent.memory.long_term import LongTermMemory
    from nexus_ai_agent.orchestration.graph import _executor_agent, compile_graph
    from nexus_ai_agent.tools.filesystem_policy import WorkspaceFilesystem

    ws = tmp_path / "s15_ws"
    ws.mkdir(mode=0o700)
    (ws / "سلام.txt").write_text("سلام نگار", encoding="utf-8")

    alice = PrincipalId.new()
    bob = PrincipalId.new()
    llm = FakeLLMProvider()

    registry = ToolRegistry(workspace_root=ws, require_authorization=True)
    registry.register(ReadFileTool())
    registry.register(WriteFileTool())
    registry.register(ListDirTool())

    def _state(
        tool: str,
        inputs: dict,
        *,
        user_id: int = 1,
        confirmed: bool = False,
    ) -> dict:
        step: dict = {"id": 1, "tool": tool, "inputs": inputs, "status": "pending"}
        if confirmed:
            step["confirmed"] = True
        return {
            "thread_id": f"t-{user_id}",
            "chat_id": user_id,
            "user_id": user_id,
            "correlation_id": f"c-{user_id}",
            "messages": [{"role": "user", "content": "run task"}],
            "intent": "task",
            "active_persona": "gemma",
            "current_task": {"goal": "file op", "steps": [step]},
            "tool_results": [],
            "memory_context": "",
            "response": "",
            "error": None,
            "turn_count": 0,
            "moderation_passed": True,
        }

    # 1. Direct _executor_agent: valid principal + read capability reads Unicode file
    ok_read = await _executor_agent(
        _state("read_file", {"path": "سلام.txt"}),
        tool_registry=registry,
        principal=alice,
        granted_capabilities={CAPABILITY_FILE_READ},
    )
    assert ok_read["tool_results"][0]["success"] is True
    assert ok_read["response"] == "سلام نگار"

    # 2. Missing principal fails closed and preserves error_code (not clobbered to tool_failure)
    no_auth = await _executor_agent(
        _state("read_file", {"path": "سلام.txt", "principal": str(alice)}),
        tool_registry=registry,
    )
    assert no_auth["tool_results"][0]["success"] is False
    assert no_auth["tool_results"][0]["error_code"] == "authorization_required"
    assert no_auth["error"].startswith("authorization_required:")

    # 3. Read capability cannot execute write_file
    no_write = await _executor_agent(
        _state("write_file", {"path": "x.txt", "content": "no"}, confirmed=True),
        tool_registry=registry,
        principal=alice,
        granted_capabilities={CAPABILITY_FILE_READ},
    )
    assert no_write["tool_results"][0]["error_code"] == "permission_denied"
    assert not (ws / "x.txt").exists()

    # 4. Concurrent independent requests stay isolated
    res_alice, res_bob = await asyncio.gather(
        _executor_agent(
            _state("read_file", {"path": "سلام.txt"}, user_id=10),
            tool_registry=registry,
            principal=alice,
            granted_capabilities={CAPABILITY_FILE_READ},
        ),
        _executor_agent(
            _state("read_file", {"path": "سلام.txt"}, user_id=20),
            tool_registry=registry,
            principal=bob,
            granted_capabilities=set(),
        ),
    )
    assert res_alice["tool_results"][0]["success"] is True
    assert res_bob["tool_results"][0]["error_code"] == "permission_denied"

    # 5. ExecutorAgent propagates principal/capabilities and retains ZERO mutable auth state
    agent = ExecutorAgent(llm, registry=registry)
    ea_ok = await agent.run(
        _state("write_file", {"path": "ea.txt", "content": "ok"}, confirmed=True),
        principal=alice,
        granted_capabilities={CAPABILITY_FILE_WRITE},
    )
    assert ea_ok["tool_results"][0]["success"] is True
    ea_after = await agent.run(_state("read_file", {"path": "ea.txt"}))
    assert ea_after["tool_results"][0]["success"] is False
    assert ea_after["tool_results"][0]["error_code"] == "authorization_required"

    # 6. Post-publish durability error survives Registry -> _executor_agent -> ExecutorAgent
    monkeypatch.setattr(
        WorkspaceFilesystem,
        "_fsync_dir_fd",
        staticmethod(lambda _fd: (_ for _ in ()).throw(OSError(errno.EIO, f"boom {ws}"))),
    )
    g_post = await _executor_agent(
        _state("write_file", {"path": "g_pub.txt", "content": "persisted"}, confirmed=True),
        tool_registry=registry,
        principal=alice,
        granted_capabilities={CAPABILITY_FILE_WRITE},
    )
    assert g_post["tool_results"][0]["error_code"] == "post_publish_durability_error"
    assert g_post["tool_results"][0]["published"] is True
    assert g_post["tool_results"][0]["retryable"] is False
    assert g_post["tool_results"][0]["stage"] == "dir_fsync"
    assert str(ws) not in g_post["response"]
    assert (ws / "g_pub.txt").read_text(encoding="utf-8") == "persisted"

    ea_post = await agent.run(
        _state("write_file", {"path": "e_pub.txt", "content": "persisted"}, confirmed=True),
        principal=alice,
        granted_capabilities={CAPABILITY_FILE_WRITE},
    )
    assert ea_post["tool_results"][0]["error_code"] == "post_publish_durability_error"
    assert ea_post["tool_results"][0]["published"] is True
    assert ea_post["tool_results"][0]["retryable"] is False
    assert ea_post["tool_results"][0]["stage"] == "dir_fsync"
    assert (ws / "e_pub.txt").read_text(encoding="utf-8") == "persisted"
    monkeypatch.undo()

    # 7. compile_graph(..., authorization_provider=...) fails closed on bad/raising provider
    long_term = LongTermMemory(":memory:", llm)
    cp = MemorySaver()
    bad_graph = compile_graph(
        llm,
        cp,
        long_term,
        registry,
        authorization_provider=lambda _s: (_ for _ in ()).throw(
            RuntimeError("SECRET_AUTH_BACKEND_FAIL /srv/key")
        ),
    )
    # Invoke executor node directly via the compiled graph structure
    exec_fn = bad_graph.nodes["executor_agent"].bound.afunc
    bad_out = await exec_fn(_state("read_file", {"path": "سلام.txt"}))
    assert bad_out["tool_results"][0]["error_code"] == "authorization_error"
    assert "SECRET_AUTH_BACKEND_FAIL" not in str(bad_out)
    assert "/srv/key" not in str(bad_out)

    malformed_graph = compile_graph(
        llm,
        cp,
        long_term,
        registry,
        authorization_provider=lambda _s: "not-a-tuple",  # type: ignore[arg-type,return-value]
    )
    mal_out = await malformed_graph.nodes["executor_agent"].bound.afunc(
        _state("read_file", {"path": "سلام.txt"})
    )
    assert mal_out["tool_results"][0]["error_code"] == "authorization_error"

    # Bad authorization_provider with no pending step also fails closed cleanly
    no_pending_state = _state("read_file", {"path": "سلام.txt"})
    no_pending_state["current_task"] = {"goal": "done", "steps": []}
    mal_empty = await malformed_graph.nodes["executor_agent"].bound.afunc(no_pending_state)
    assert mal_empty["tool_results"][0]["error_code"] == "authorization_error"
    assert mal_empty["tool_results"][0]["step_id"] is None

    # Post-publish result without stage key still preserves published=True, retryable=False
    class _PostPublishNoStageRegistry:
        async def run(self, *_a, **_kw):
            return {
                "success": False,
                "output": "",
                "error": "Post-publish failure.",
                "error_code": "post_publish_durability_error",
                "published": True,
            }

    no_stage_out = await _executor_agent(
        _state("write_file", {"path": "ns.txt", "content": "x"}, confirmed=True),
        tool_registry=_PostPublishNoStageRegistry(),  # type: ignore[arg-type]
    )
    assert no_stage_out["tool_results"][0]["published"] is True
    assert no_stage_out["tool_results"][0]["retryable"] is False
    assert "stage" not in no_stage_out["tool_results"][0]

    ok_graph = compile_graph(
        llm,
        cp,
        long_term,
        registry,
        authorization_provider=lambda s: (
            (alice, {CAPABILITY_FILE_READ}) if s.get("user_id") == 1 else (bob, set())
        ),
    )
    ok_exec = ok_graph.nodes["executor_agent"].bound.afunc
    g_ok = await ok_exec(_state("read_file", {"path": "سلام.txt"}, user_id=1))
    g_deny = await ok_exec(_state("read_file", {"path": "سلام.txt"}, user_id=2))
    assert g_ok["tool_results"][0]["success"] is True
    assert g_ok["response"] == "سلام نگار"
    assert g_deny["tool_results"][0]["error_code"] == "permission_denied"


@pytest.mark.asyncio
async def test_v7_a1_f01_missing_or_invalid_grants_fail_closed(tmp_path: Path) -> None:
    """F01/A01-A24: valid principal without explicit set grants is denied."""
    ws = tmp_path / "ws"
    ws.mkdir(mode=0o700)
    (ws / "secret.txt").write_text("secret-payload", encoding="utf-8")

    alice = PrincipalId.new()
    bob = PrincipalId.new()
    registry = ToolRegistry(workspace_root=ws, require_authorization=True)
    registry.register(ReadFileTool())
    registry.register(WriteFileTool())
    registry.register(ListDirTool())

    # A04: valid principal with granted_capabilities=None MUST fail closed
    for tool_name, payload, policy in (
        ("read_file", {"path": "secret.txt"}, None),
        ("write_file", {"path": "pwn.txt", "content": "nope"}, {"confirmed": True}),
        ("list_dir", {"path": "."}, None),
    ):
        res = await registry.run(
            tool_name,
            payload,
            policy=policy,
            principal=alice,
            granted_capabilities=None,
        )
        assert res["success"] is False
        assert res["error_code"] == "permission_denied"
    assert not (ws / "pwn.txt").exists()

    # A15: string/bytes/list/dict capability representations MUST fail closed (no substring match)
    for bad_caps in (
        "file:read_and_write",
        b"file:read",
        ["file:read"],
        {"file:read": True},
        42,
    ):
        res = await registry.run(
            "read_file",
            {"path": "secret.txt"},
            principal=alice,
            granted_capabilities=bad_caps,  # type: ignore[arg-type]
        )
        assert res["success"] is False
        assert res["error_code"] == "permission_denied"

    # A03: no principal with valid-looking grants denied in protected mode
    no_p = await registry.run(
        "read_file",
        {"path": "secret.txt"},
        principal=None,
        granted_capabilities=frozenset({CAPABILITY_FILE_READ}),
    )
    assert no_p["error_code"] == "authorization_required"

    # A05/A06/A10/A11/A12/A13: exact set matching + disjoint concurrent principals
    assert (
        await registry.run(
            "read_file", {"path": "secret.txt"}, principal=alice, granted_capabilities=set()
        )
    )["error_code"] == "permission_denied"
    assert (
        await registry.run(
            "read_file",
            {"path": "secret.txt"},
            principal=alice,
            granted_capabilities={"unrelated:cap"},
        )
    )["error_code"] == "permission_denied"
    assert (
        await registry.run(
            "read_file",
            {"path": "secret.txt"},
            principal=alice,
            granted_capabilities={CAPABILITY_FILE_LIST},
        )
    )["error_code"] == "permission_denied"

    r_ok, w_deny, r_deny, w_ok = await asyncio.gather(
        registry.run(
            "read_file",
            {"path": "secret.txt"},
            principal=alice,
            granted_capabilities={CAPABILITY_FILE_READ},
        ),
        registry.run(
            "write_file",
            {"path": "denied.txt", "content": "x"},
            policy={"confirmed": True},
            principal=alice,
            granted_capabilities={CAPABILITY_FILE_READ},
        ),
        registry.run(
            "read_file",
            {"path": "secret.txt"},
            principal=bob,
            granted_capabilities={CAPABILITY_FILE_WRITE},
        ),
        registry.run(
            "write_file",
            {"path": "bob.txt", "content": "ok"},
            policy={"confirmed": True},
            principal=bob,
            granted_capabilities={CAPABILITY_FILE_WRITE},
        ),
    )
    assert r_ok["success"] is True and r_ok["output"] == "secret-payload"
    assert w_deny["error_code"] == "permission_denied"
    assert r_deny["error_code"] == "permission_denied"
    assert w_ok["success"] is True
    assert not (ws / "denied.txt").exists()
    assert (ws / "bob.txt").read_text(encoding="utf-8") == "ok"


@pytest.mark.asyncio
async def test_v7_a1_f03_f04_typed_errors_and_publish_outcomes(tmp_path: Path) -> None:
    """F03/F04: message-independent error codes + distinct errno & unknown-outcome."""
    import errno
    from unittest.mock import patch

    from nexus_ai_agent.agents.executor_agent import ExecutorAgent
    from nexus_ai_agent.llm.fake_llm import FakeLLMProvider
    from nexus_ai_agent.tools.files import _format_tool_error
    from nexus_ai_agent.tools.filesystem_policy import (
        FilesystemBoundaryError,
        PublicationOutcomeUnknownError,
    )

    # F03: typed error_code wins regardless of message text
    assert (
        _format_tool_error(
            FilesystemBoundaryError("reworded message", error_code="already_exists")
        )["error_code"]
        == "already_exists"
    )
    assert (
        _format_tool_error(
            FilesystemBoundaryError("different text", error_code="path_outside_workspace")
        )["error_code"]
        == "path_outside_workspace"
    )
    unk = _format_tool_error(PublicationOutcomeUnknownError("ambiguous", stage="replace"))
    assert unk["error_code"] == "publication_outcome_unknown"
    assert unk["published"] is None
    assert unk["retryable"] is False
    assert unk["reconcile_required"] is True

    # F04: os.link errno classification (no EPERM conflation with EOPNOTSUPP)
    ws = tmp_path / "ws"
    ws.mkdir(mode=0o700)
    alice = PrincipalId.new()
    registry = ToolRegistry(workspace_root=ws, require_authorization=True)
    registry.register(WriteFileTool())

    for err_no, expected_code in (
        (errno.EOPNOTSUPP, "unsupported_operation"),
        (errno.EXDEV, "cross_device_link"),
        (errno.EROFS, "read_only_filesystem"),
        (errno.ENOSPC, "quota_exceeded"),
        (errno.EPERM, "permission_denied"),
        (errno.EACCES, "permission_denied"),
    ):
        with patch(
            "nexus_ai_agent.tools.filesystem_policy.os.link",
            side_effect=OSError(err_no, "simulated"),
        ):
            res = await registry.run(
                "write_file",
                {"path": f"e_{err_no}.txt", "content": "x", "overwrite": False},
                policy={"confirmed": True},
                principal=alice,
                granted_capabilities={CAPABILITY_FILE_WRITE},
            )
        assert res["success"] is False
        assert res["error_code"] == expected_code

    # Unknown outcome on os.replace(EIO) propagates through ExecutorAgent with staging preserved
    before_staging = {p.name for p in ws.iterdir() if p.name.startswith(".staging-")}
    agent = ExecutorAgent(llm=FakeLLMProvider(), registry=registry)
    with patch(
        "nexus_ai_agent.tools.filesystem_policy.os.replace",
        side_effect=OSError(errno.EIO, "i/o fault"),
    ):
        out = await agent.run(
            {
                "current_task": {
                    "steps": [
                        {
                            "id": "s1",
                            "status": "pending",
                            "tool": "write_file",
                            "inputs": {"path": "u.txt", "content": "x", "overwrite": True},
                            "confirmed": True,
                        }
                    ]
                },
                "tool_results": [],
            },
            principal=alice,
            granted_capabilities={CAPABILITY_FILE_WRITE},
        )
    tr = out["tool_results"][0]
    assert tr["error_code"] == "publication_outcome_unknown"
    assert tr["published"] is None
    assert tr["retryable"] is False
    assert tr["reconcile_required"] is True
    after_staging = {p.name for p in ws.iterdir() if p.name.startswith(".staging-")}
    assert len(after_staging - before_staging) == 1
