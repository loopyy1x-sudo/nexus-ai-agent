"""Adversarial tests for the physical workspace boundary."""

from __future__ import annotations

from pathlib import Path

import pytest

from nexus_ai_agent.tools.files import ListDirTool, ReadFileTool, WriteFileTool
from nexus_ai_agent.tools.filesystem_policy import FilesystemBoundaryError, WorkspaceFilesystem
from nexus_ai_agent.tools.registry import ToolRegistry


@pytest.mark.asyncio
async def test_tools_reject_symlink_escape_for_read_write_and_list(tmp_path: Path) -> None:
    workspace = tmp_path / "workspace"
    outside = tmp_path / "outside"
    workspace.mkdir()
    outside.mkdir()
    (outside / "secret.txt").write_text("secret", encoding="utf-8")
    (outside / "nested").mkdir()

    try:
        (workspace / "secret.txt").symlink_to(outside / "secret.txt")
        (workspace / "nested").symlink_to(outside / "nested", target_is_directory=True)
    except OSError as exc:  # pragma: no cover - Windows without symlink privilege
        pytest.skip(f"symlinks unavailable: {exc}")

    read = await ReadFileTool(workspace).execute({"path": "secret.txt"})
    write = await WriteFileTool(workspace).execute(
        {"path": "nested/new.txt", "content": "must not escape"}
    )
    listed = await ListDirTool(workspace).execute({"path": "nested"})

    assert read["success"] is False
    assert write["success"] is False
    assert listed["success"] is False
    assert not (outside / "nested" / "new.txt").exists()


@pytest.mark.asyncio
async def test_registry_workspace_is_instance_local(tmp_path: Path) -> None:
    first = tmp_path / "first"
    second = tmp_path / "second"
    first.mkdir()
    second.mkdir()
    (first / "value.txt").write_text("first", encoding="utf-8")
    (second / "value.txt").write_text("second", encoding="utf-8")

    # Constructing the second registry must not redirect the first registry.
    registry_a = ToolRegistry(workspace_root=first)
    registry_b = ToolRegistry(workspace_root=second)
    assert registry_a.workspace_root == first
    assert registry_b.workspace_root == second

    # Registration binds each tool to its own root; no process-global
    # environment is needed to make two compositions deterministic.
    tool_a = ReadFileTool(first)
    tool_b = ReadFileTool(first)
    registry_a.register(tool_a)
    registry_b.register(tool_b)
    a = await tool_a.execute({"path": "value.txt"})
    b = await tool_b.execute({"path": "value.txt"})
    assert a["output"] == "first"
    assert b["output"] == "second"


def test_policy_rejects_absolute_windows_and_traversal_spellings(tmp_path: Path) -> None:
    policy = WorkspaceFilesystem(tmp_path)
    for raw in ("../secret", "/etc/passwd", r"..\secret", r"C:\Windows\secret", r"\\server\share"):
        with pytest.raises(FilesystemBoundaryError):
            policy.resolve(raw)


def test_policy_rejects_workspace_root_as_file_operand(tmp_path: Path) -> None:
    """'.' must be a typed boundary error, never an AssertionError crash."""
    policy = WorkspaceFilesystem(tmp_path)
    for operation in (
        lambda: policy.read_text("."),
        lambda: policy.write_text(".", "x"),
        lambda: policy.unlink("."),
    ):
        with pytest.raises(FilesystemBoundaryError, match="file path is required"):
            operation()


def test_policy_does_not_follow_leaf_symlink_on_unlink(tmp_path: Path) -> None:
    workspace = tmp_path / "workspace"
    outside = tmp_path / "outside.txt"
    workspace.mkdir()
    outside.write_text("keep", encoding="utf-8")
    link = workspace / "link.txt"
    try:
        link.symlink_to(outside)
    except OSError as exc:  # pragma: no cover - Windows without symlink privilege
        pytest.skip(f"symlinks unavailable: {exc}")

    with pytest.raises(FilesystemBoundaryError):
        WorkspaceFilesystem(workspace).unlink("link.txt")
    assert outside.read_text(encoding="utf-8") == "keep"
    assert link.is_symlink()


@pytest.mark.asyncio
async def test_file_tools_enforce_resource_limits_and_atomic_overwrite(tmp_path: Path) -> None:
    ws = tmp_path / "ws"
    ws.mkdir()

    # Invalid tool bounds fail immediately
    for bad in (0, -1, True):
        with pytest.raises(ValueError, match="max_bytes"):
            ReadFileTool(ws, max_bytes=bad)
        with pytest.raises(ValueError, match="max_bytes"):
            WriteFileTool(ws, max_bytes=bad)
        with pytest.raises(ValueError, match="max_entries"):
            ListDirTool(ws, max_entries=bad)

    reader = ReadFileTool(ws, max_bytes=5)
    writer = WriteFileTool(ws, max_bytes=5)
    lister = ListDirTool(ws, max_entries=2)

    assert (await writer.execute({"path": "a.txt", "content": "12345"}))["success"] is True
    too_big = await writer.execute({"path": "b.txt", "content": "123456"})
    assert too_big["success"] is False and too_big["error_code"] == "resource_limit_exceeded"
    assert not (ws / "b.txt").exists()

    # overwrite=False preserves existing file
    exists_err = await writer.execute({"path": "a.txt", "content": "new", "overwrite": False})
    assert exists_err["success"] is False and exists_err["error_code"] == "already_exists"
    assert (ws / "a.txt").read_text(encoding="utf-8") == "12345"

    # overwrite=True replaces atomically
    replaced = await writer.execute({"path": "a.txt", "content": "abc"})
    assert replaced["success"] is True and replaced["output"] == "Wrote a.txt"
    assert (ws / "a.txt").read_text(encoding="utf-8") == "abc"

    # Read bound enforced before decoding
    (ws / "big.txt").write_text("123456", encoding="utf-8")
    assert (await reader.execute({"path": "a.txt"}))["output"] == "abc"
    read_too_big = await reader.execute({"path": "big.txt"})
    assert (
        read_too_big["success"] is False and read_too_big["error_code"] == "resource_limit_exceeded"
    )

    # List bound enforced during scandir
    assert (await lister.execute({}))["success"] is True
    assert (await lister.execute({"path": ""}))["success"] is True
    (ws / "c.txt").write_text("x", encoding="utf-8")
    list_too_big = await lister.execute({"path": "."})
    assert (
        list_too_big["success"] is False and list_too_big["error_code"] == "resource_limit_exceeded"
    )

    # Input type validation
    assert (await reader.execute("bad"))["error_code"] == "invalid_input"  # type: ignore[arg-type]
    assert (await reader.execute({}))["error_code"] == "invalid_input"
    assert (await reader.execute({"path": 123}))["error_code"] == "invalid_input"
    assert (await writer.execute({"path": "x.txt", "content": 123}))["error_code"] == (
        "invalid_input"
    )
    assert (await writer.execute({"path": "x.txt", "content": "ok", "overwrite": "yes"}))[
        "error_code"
    ] == "invalid_input"


@pytest.mark.asyncio
async def test_file_tools_reject_fifo_and_do_not_block(tmp_path: Path) -> None:
    import os

    ws = tmp_path / "ws"
    ws.mkdir()
    fifo = ws / "pipe"
    os.mkfifo(fifo)
    res = await ReadFileTool(ws).execute({"path": "pipe"})
    assert res["success"] is False
    assert res["error_code"] == "invalid_input"
    assert str(ws) not in res["error"]


@pytest.mark.asyncio
async def test_file_tools_error_classification_and_privacy(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    import asyncio
    import errno

    from nexus_ai_agent.tools import files as files_mod
    from nexus_ai_agent.tools import filesystem_policy as policy_mod
    from nexus_ai_agent.tools.filesystem_policy import FilesystemIntegrityError

    ws = tmp_path / "ws"
    ws.mkdir()
    reader = ReadFileTool(ws)
    writer = WriteFileTool(ws)
    lister = ListDirTool(ws)

    for code, expected in (
        (errno.ENOENT, "not_found"),
        (errno.EACCES, "permission_denied"),
        (errno.EPERM, "permission_denied"),
        (errno.EROFS, "read_only_workspace"),
        (errno.ENOSPC, "storage_exhausted"),
        (errno.ENOTDIR, "invalid_input"),
        (errno.EISDIR, "invalid_input"),
        (errno.EIO, "filesystem_error"),
    ):
        err = OSError(code, f"raw detail {ws}")
        out = files_mod._format_tool_error(err)
        assert out["error_code"] == expected
        assert str(ws) not in str(out["error"])

    assert (
        files_mod._format_tool_error(FilesystemIntegrityError("bad hash"))["error_code"]
        == "filesystem_integrity_error"
    )
    assert (
        files_mod._format_tool_error(FilesystemBoundaryError("workspace root does not exist"))[
            "error_code"
        ]
        == "workspace_unavailable"
    )
    assert (
        files_mod._format_tool_error(
            FilesystemBoundaryError("workspace root could not be opened safely")
        )["error_code"]
        == "workspace_unavailable"
    )
    assert (
        files_mod._format_tool_error(FilesystemBoundaryError("something unexpected"))["error_code"]
        == "filesystem_error"
    )
    assert (
        files_mod._format_tool_error(RuntimeError(f"leak {ws}"))["error_code"] == "internal_error"
    )
    assert str(ws) not in str(files_mod._format_tool_error(RuntimeError(f"leak {ws}"))["error"])

    # Non-POSIX fails closed with unsupported_platform
    monkeypatch.setattr(policy_mod.os, "name", "unsupported")
    res = await reader.execute({"path": "x.txt"})
    assert res["success"] is False and res["error_code"] == "unsupported_platform"
    monkeypatch.undo()

    # CancelledError propagates from all three file tools
    def raise_cancel(*_a, **_kw):
        raise asyncio.CancelledError()

    monkeypatch.setattr(WorkspaceFilesystem, "read_text", raise_cancel)
    with pytest.raises(asyncio.CancelledError):
        await reader.execute({"path": "x.txt"})
    monkeypatch.setattr(WorkspaceFilesystem, "write_text", raise_cancel)
    with pytest.raises(asyncio.CancelledError):
        await writer.execute({"path": "x.txt", "content": "hi"})
    monkeypatch.setattr(WorkspaceFilesystem, "list_names", raise_cancel)
    with pytest.raises(asyncio.CancelledError):
        await lister.execute({"path": "."})


def test_env_example_uses_dedicated_workspace_default() -> None:
    env_example = Path(".env.example").read_text(encoding="utf-8")
    assert "NEXUS_WORKSPACE_ROOT=/app/data/workspace" in env_example
    assert "NEXUS_WORKSPACE_ROOT=." not in env_example


@pytest.mark.asyncio
async def test_write_file_reports_post_publish_durability_error_honestly(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    import errno

    from nexus_ai_agent.tools import files as files_mod
    from nexus_ai_agent.tools.filesystem_policy import WorkspaceFilesystem

    ws = tmp_path / "ws"
    ws.mkdir(mode=0o700)
    writer = WriteFileTool(ws)

    def fail_dir_fsync(_fd: int) -> None:
        raise OSError(errno.EIO, f"fsync failed on {ws}")

    monkeypatch.setattr(WorkspaceFilesystem, "_fsync_dir_fd", staticmethod(fail_dir_fsync))
    res = await writer.execute({"path": "published.txt", "content": "already-there"})
    assert res["success"] is False
    assert res["error_code"] == "post_publish_durability_error"
    assert res["published"] is True
    assert res["stage"] == "dir_fsync"
    assert str(ws) not in str(res["error"])
    assert (ws / "published.txt").read_text(encoding="utf-8") == "already-there"

    # Strict root fd checks surface typed sanitized errors
    assert (
        files_mod._format_tool_error(
            FilesystemBoundaryError("workspace root changed since validation")
        )["error_code"]
        == "workspace_identity_changed"
    )
    assert (
        files_mod._format_tool_error(
            FilesystemBoundaryError("workspace root is owned by an unexpected user")
        )["error_code"]
        == "workspace_invalid_config"
    )
    assert (
        files_mod._format_tool_error(
            FilesystemBoundaryError("workspace root permissions are too permissive")
        )["error_code"]
        == "workspace_invalid_config"
    )
    assert (
        files_mod._format_tool_error(FilesystemBoundaryError("file already exists"))["error_code"]
        == "already_exists"
    )


@pytest.mark.asyncio
async def test_repeated_operations_do_not_leak_file_descriptors(tmp_path: Path) -> None:
    import os

    ws = tmp_path / "fd_ws"
    ws.mkdir(mode=0o700)
    writer = WriteFileTool(ws)
    reader = ReadFileTool(ws)
    lister = ListDirTool(ws)

    def _open_fd_count() -> int:
        return len(os.listdir("/proc/self/fd"))

    # Warm up
    await writer.execute({"path": "f.txt", "content": "ok"})
    await reader.execute({"path": "f.txt"})
    await lister.execute({"path": "."})
    before = _open_fd_count()

    for i in range(20):
        assert (await writer.execute({"path": "f.txt", "content": f"v{i}"}))["success"] is True
        assert (await reader.execute({"path": "f.txt"}))["output"] == f"v{i}"
        assert (await lister.execute({"path": "."}))["success"] is True
        assert (await reader.execute({"path": "missing.txt"}))["success"] is False
        assert (await reader.execute({"path": "../escape"}))["success"] is False

    after = _open_fd_count()
    assert after == before, f"FD leak detected: before={before}, after={after}"
