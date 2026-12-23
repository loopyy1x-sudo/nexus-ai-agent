"""Restricted shell tool: allowlisted commands sandboxed to the workspace.

Security model
--------------
The tool hands an argument vector to a real subprocess, so this module's
validation of that vector is the only thing standing between an agent and the
host filesystem.  Two independent, fail-closed mechanisms enforce it.

**M1 — declared flag grammar (primary).**  Every allowlisted command has an
explicit table of the flags it may receive.  A flag absent from the table is
*refused*, so the tool is safe against options it has never heard of — including
options added by a future coreutils/findutils/grep release.  Each entry declares
how many argument tokens the flag consumes and what they are:

``bool``
    consumes nothing (``ls -l``, ``grep -i``).
``value``
    consumes one token that is not a filesystem path (a number, word, or regex:
    ``grep -m 3``, ``find -name '*.py'``).
``path``
    consumes one token that must be a workspace-contained path
    (``grep -f PATTERNFILE``, ``find -newer FILE``).
``optional_value``
    consumes only a value attached with ``=`` (``ls --color=auto``); it never
    swallows the following token, which may be a real path.
``tuple``
    consumes several tokens, each with its own kind
    (``find -fprintf FILE FORMAT``).

The table is what makes the boundary *complete*: every token a command can open
as a file is either declared ``path`` (and therefore validated) or the flag is
refused outright.

**M2 — path-shaped argument net (defence in depth).**  Independently of the
tables, any token that lexically denotes an absolute or traversing path
(``/etc/passwd``, ``../x``, ``--file=/etc/x``, ``~/.ssh``) is validated against
the workspace boundary wherever it appears in the vector, in any position and in
any spelling.  M2 alone would not be sufficient — a bare relative name
(``-f secret``) is only recognised as a path if a table says the flag takes one
— which is exactly why M1 carries the weight and M2 catches the shapes a table
might mis-declare.

Both mechanisms route through
:class:`~nexus_ai_agent.tools.filesystem_policy.WorkspaceFilesystem`, which
rejects absolute paths, ``..`` segments, NUL bytes, non-POSIX spellings, and any
path carrying a symlink component.  Commands run with ``cwd`` set to the
workspace root and ``shell=False``, so no shell metacharacter is ever
interpreted.

Symlink-following options are refused outright
----------------------------------------------
``-L``/``-H``/``--dereference`` (``ls``), ``-R``/``--dereference-recursive``
(``grep``) and ``-L``/``-H``/``-follow`` (``find``) take no path argument, so no
amount of path validation would contain them: they make the *command* follow a
symlink it meets while walking, and one symlink inside the workspace then
redirects the read outside it.  Measured, not assumed — with a symlink
``ws/linkfile -> /tmp/secret.env`` present, ``grep -R TOP_SECRET .`` prints
``./linkfile:TOP_SECRET=42``.  The safe siblings (``ls -R``, ``grep -r``,
``find`` with its default ``-P``) were measured not to follow and are allowed.

Why not simply blocklist the known-dangerous options?
-----------------------------------------------------
That was the previous design, and it was defeated in practice:

* ``date`` is allowlisted, and ``date -f FILE`` (``--file=FILE``) makes GNU
  ``date`` read an arbitrary file line by line and echo each line back inside
  its own error text — a direct file-disclosure primitive;
* ``date -r FILE`` (``--reference=FILE``) confirms existence and mtime of any
  file on the host;
* ``grep --file=FILE`` and the attached spelling ``grep -fFILE`` were never
  inspected at all, because the old validator only looked at tokens
  *positionally* and only recognised the exact spellings ``-f``/``-newer``.

An enumeration of things to *forbid* can only ever cover the options someone
thought of; a declared set of things to *allow* covers the rest by default.
See ``docs/architecture/adr/0011-restricted-shell-flag-grammar.md``.
"""

from __future__ import annotations

import asyncio
import errno
import ntpath
import os
import shlex
import stat
import subprocess
import threading
from enum import Enum
from pathlib import Path
from typing import ClassVar, Final

from nexus_ai_agent.tools.base import BaseTool, RiskLevel
from nexus_ai_agent.tools.files import _workspace_root
from nexus_ai_agent.tools.filesystem_policy import FilesystemBoundaryError, WorkspaceFilesystem

#: Canonical operation capability required to invoke the restricted shell tool.
CAPABILITY_SHELL_EXEC: Final[str] = "shell:exec"


class FlagKind(str, Enum):
    """How an allowlisted flag consumes the tokens that follow it."""

    BOOL = "bool"
    VALUE = "value"
    PATH = "path"
    OPTIONAL_VALUE = "optional_value"
    #: Consumes several tokens, each with the kind named in a companion tuple.
    TUPLE = "tuple"


#: Upper bound on the characters a single command may return.  ``cat`` on a
#: large workspace file would otherwise hand the agent (and its context window)
#: an unbounded blob, so output is truncated to this many characters plus the
#: marker below.  The value leaves room for the marker inside the 200_000-char
#: budget the tool documents to callers.
_MAX_OUTPUT_CHARS = 200_000
_OUTPUT_TRUNCATION_MARKER = "[output truncated]"


class _WorkerDescriptor:
    """Exactly-one-closer ownership for the descriptor handed to a worker thread.

    ``asyncio.to_thread`` cannot be cancelled once the call is queued, and a
    cancelled coroutine must not close a descriptor its queued worker is about to
    spawn with.  Two closers therefore share this object: the worker (after it
    spawns) and the coroutine (when the call never started).  ``take`` transfers
    ownership; ``close_if_unclaimed`` closes only when no worker took it; every
    close is idempotent so a reused descriptor number is never closed twice.
    """

    def __init__(self, fd: int) -> None:
        self._fd: int | None = fd
        self._lock = threading.Lock()
        self._claimed = False

    def take(self) -> bool:
        with self._lock:
            if self._fd is None:
                return False
            self._claimed = True
            return True

    def close(self) -> None:
        with self._lock:
            fd, self._fd = self._fd, None
        if fd is not None:
            os.close(fd)

    def close_if_unclaimed(self) -> None:
        with self._lock:
            if self._claimed:
                return
        self.close()


# ---------------------------------------------------------------------------
# The declared flag grammar — one table per allowlisted command
# ---------------------------------------------------------------------------
#
# Rule: only flags listed here are accepted.  Anything absent is refused.
#
# Deliberately absent, in addition to the symlink-following options described in
# the module docstring: anything that opens a file we do not intend to open
# (``date -f/-r/--file/--reference``, ``grep -f/--file/--exclude-from``,
# ``find -files0-from``), anything that executes or deletes
# (``find -exec/-execdir/-ok/-okdir/-delete``), and anything that mutates host
# state (``date -s/--set``).

_LS_FLAGS: dict[str, FlagKind] = {
    # -- booleans ---------------------------------------------------------
    **{
        f: FlagKind.BOOL
        for f in (
            "-1",
            "-a",
            "--all",
            "-A",
            "--almost-all",
            "-b",
            "--escape",
            "-B",
            "--ignore-backups",
            "-c",
            "-C",
            "-d",
            "--directory",
            "-D",
            "--dired",
            "-f",
            "-F",
            "--classify",
            "--file-type",
            "-g",
            "-G",
            "-h",
            "--human-readable",
            "-i",
            "--inode",
            "-k",
            "-l",
            "-m",
            "-n",
            "--numeric-uid-gid",
            "-N",
            "--literal",
            "-o",
            "-p",
            "-q",
            "--quote-name",
            "-Q",
            "-r",
            "--reverse",
            "-R",
            "--recursive",
            "-s",
            "--size",
            "-S",
            "-t",
            "-u",
            "-U",
            "-v",
            "--si",
            "--zero",
            "--author",
            "--group-directories-first",
            "--full-time",
            "--color",
            "--hyperlink",
            "--help",
            "--version",
        )
    },
    # -- one non-path value ------------------------------------------------
    **{
        f: FlagKind.VALUE
        for f in (
            "-w",
            "--width",
            "-T",
            "--tabsize",
            "--block-size",
            "--format",
            "--time",
            "--time-style",
            "--sort",
            "--quoting-style",
            "--indicator-style",
            "-I",
            "--ignore",
            "--hide",
        )
    },
    # -- optional attached value (never swallows the next token) -----------
    "--color": FlagKind.OPTIONAL_VALUE,
    "--hyperlink": FlagKind.OPTIONAL_VALUE,
}

_CAT_FLAGS: dict[str, FlagKind] = {
    f: FlagKind.BOOL
    for f in (
        "-A",
        "--show-all",
        "-b",
        "--number-nonblank",
        "-e",
        "-E",
        "--show-ends",
        "-n",
        "--number",
        "-s",
        "--squeeze-blank",
        "-t",
        "-T",
        "--show-tabs",
        "-u",
        "-v",
        "--show-nonprinting",
        "--help",
        "--version",
    )
}

_PWD_FLAGS: dict[str, FlagKind] = {
    f: FlagKind.BOOL for f in ("-L", "--logical", "-P", "--physical", "--help", "--version")
}

_ECHO_FLAGS: dict[str, FlagKind] = {
    f: FlagKind.BOOL for f in ("-n", "-e", "-E", "--help", "--version")
}

#: ``date`` keeps only the read-only flags.  ``-f``/``--file``,
#: ``-r``/``--reference``, ``-s``/``--set``, ``--debug`` and ``--resolution``
#: are absent on purpose: two of them open arbitrary files and one would set the
#: system clock.  ``-d``/``--date`` *is* allowed — it parses the date string it
#: is handed and opens no file — but only when the operand is a *safe* string:
#: GNU ``date`` treats ``@EPOCH`` and ``+FORMAT`` as parse/format instructions,
#: while an operand that is neither (a bare relative name such as
#: ``date 092612302026``) is a *time-setting* operand that ``date`` tries to
#: apply to the clock.  ``_validate_args`` enforces that rule.
_DATE_FLAGS: dict[str, FlagKind] = {
    **{
        f: FlagKind.BOOL
        for f in (
            "-u",
            "--utc",
            "--universal",
            "-R",
            "--rfc-email",
            "--rfc-2822",
            "--rfc-822",
            "--help",
            "--version",
        )
    },
    # ``-d``/``--date`` take one value: a parse instruction, never a path.
    "-d": FlagKind.VALUE,
    "--date": FlagKind.VALUE,
    # ``-I[timespec]`` / ``--iso-8601[=timespec]`` take an optional attached value.
    "-I": FlagKind.OPTIONAL_VALUE,
    "--iso-8601": FlagKind.OPTIONAL_VALUE,
    # ``--rfc-3339=timespec`` requires its value.
    "--rfc-3339": FlagKind.VALUE,
}

_GREP_FLAGS: dict[str, FlagKind] = {
    **{
        f: FlagKind.BOOL
        for f in (
            "-E",
            "--extended-regexp",
            "-F",
            "--fixed-strings",
            "-G",
            "--basic-regexp",
            "-P",
            "--perl-regexp",
            "-a",
            "--text",
            "-b",
            "--byte-offset",
            "-c",
            "--count",
            "-h",
            "--no-filename",
            "-H",
            "--with-filename",
            "-i",
            "--ignore-case",
            "-y",
            "-I",
            "-l",
            "--files-with-matches",
            "-L",
            "--files-without-match",
            "-n",
            "--line-number",
            "-o",
            "--only-matching",
            "-q",
            "--quiet",
            "--silent",
            "-r",
            "--recursive",
            "-s",
            "--no-messages",
            "-U",
            "--binary",
            "-v",
            "--invert-match",
            "-w",
            "--word-regexp",
            "-x",
            "--line-regexp",
            "-z",
            "--null-data",
            "-Z",
            "--null",
            "--line-buffered",
            "-T",
            "--initial-tab",
            "--no-group-separator",
            "--help",
            "--version",
        )
    },
    **{
        f: FlagKind.VALUE
        for f in (
            "-e",
            "--regexp",
            "-m",
            "--max-count",
            "-A",
            "--after-context",
            "-B",
            "--before-context",
            "-C",
            "--context",
            "-d",
            "--directories",
            "-D",
            "--devices",
            "--binary-files",
            "--include",
            "--exclude",
            "--exclude-dir",
            "--label",
            "--group-separator",
        )
    },
    # ``--color[=WHEN]`` never swallows the next token.
    "--color": FlagKind.OPTIONAL_VALUE,
    "--colour": FlagKind.OPTIONAL_VALUE,
    # -- pattern *files*: the value must be a workspace path ---------------
    "-f": FlagKind.PATH,
    "--file": FlagKind.PATH,
    "--exclude-from": FlagKind.PATH,
}

#: ``find`` predates the getopt convention: every option is spelled as its own
#: whole word, so its tokens must never be split into short-flag clusters.
_FIND_FLAGS: dict[str, FlagKind] = {
    **{
        f: FlagKind.BOOL
        for f in (
            "-print",
            "-print0",
            "-ls",
            "-empty",
            "-readable",
            "-writable",
            "-executable",
            "-true",
            "-false",
            "-not",
            "-a",
            "-o",
            "-and",
            "-or",
            "-prune",
            "-quit",
            "-depth",
            "-noleaf",
            "-mount",
            "-xdev",
            "-daystart",
            "-ignore_readdir_race",
            "-noignore_readdir_race",
            "--help",
            "--version",
        )
    },
    **{
        f: FlagKind.VALUE
        for f in (
            "-name",
            "-iname",
            "-path",
            "-ipath",
            "-wholename",
            "-iwholename",
            "-regex",
            "-iregex",
            "-type",
            "-xtype",
            "-maxdepth",
            "-mindepth",
            "-size",
            "-mtime",
            "-atime",
            "-ctime",
            "-mmin",
            "-amin",
            "-cmin",
            "-user",
            "-group",
            "-uid",
            "-gid",
            "-perm",
            "-links",
            "-inum",
            "-printf",
            "-fstype",
            "-regextype",
            "-used",
            "-lname",
            "-ilname",
            "-context",
        )
    },
    # -- predicates whose value is a file ----------------------------------
    "-newer": FlagKind.PATH,
    "-anewer": FlagKind.PATH,
    "-cnewer": FlagKind.PATH,
    "-samefile": FlagKind.PATH,
    "-fprint": FlagKind.PATH,
    "-fprint0": FlagKind.PATH,
    "-fls": FlagKind.PATH,
    # ``-newerXY REFERENCE`` — the reference is a file.
    **{f"-newer{axis}": FlagKind.PATH for axis in "aBcCmMtT"},
    # ``-fprintf FILE FORMAT`` consumes a path and then a format string.
    "-fprintf": FlagKind.TUPLE,
}

#: Token kinds consumed by each ``TUPLE`` flag, in order.
_FLAG_TUPLES: dict[str, tuple[str, ...]] = {
    "-fprintf": ("path", "value"),
}

#: Flags that are refused by *absence* from the tables, but get a named reason
#: because an operator will plausibly try them and deserves to know why.
_NAMED_REFUSALS: dict[str, dict[str, str]] = {
    "find": {
        "-exec": "runs an arbitrary program",
        "-execdir": "runs an arbitrary program",
        "-ok": "runs an arbitrary program",
        "-okdir": "runs an arbitrary program",
        "-delete": "deletes files",
        "-files0-from": "reads an arbitrary file list",
        "-L": "follows symlinks, which can leave the workspace",
        "-H": "follows symlinks, which can leave the workspace",
        "-P": "changes symlink traversal semantics",
        "-follow": "follows symlinks, which can leave the workspace",
    },
    "date": {
        "-f": "reads an arbitrary file and echoes its lines back",
        "--file": "reads an arbitrary file and echoes its lines back",
        "-r": "reads an arbitrary file's metadata",
        "--reference": "reads an arbitrary file's metadata",
        "-s": "would set the system clock",
        "--set": "would set the system clock",
    },
    "grep": {
        "--exclude-from": "reads an arbitrary pattern file",
        "-R": "follows symlinks, which can leave the workspace",
        "--dereference-recursive": "follows symlinks, which can leave the workspace",
    },
    "ls": {
        "-L": "follows symlinks, which can leave the workspace",
        "--dereference": "follows symlinks, which can leave the workspace",
        "-H": "follows symlinks, which can leave the workspace",
        "--dereference-command-line": "follows symlinks, which can leave the workspace",
    },
}


class ShellCommandError(ValueError):
    """An argument vector violated the sandbox contract (fail closed)."""


#: How positional (non-flag) arguments are validated, per command.
#: ``paths``  — every positional must be a workspace path.
#: ``leading`` — positionals before the expression are paths (``find``).
#: ``paths_after_first`` — the first positional is a pattern (``grep``).
#: ``text``   — net-checked only; bare names are free text (``echo``, ``date``).
#: ``none``   — the command takes no positional arguments (``pwd``).
_POSITIONAL_POLICY: dict[str, str] = {
    "ls": "paths",
    "cat": "paths",
    "find": "leading",
    "grep": "paths_after_first",
    "echo": "text",
    "date": "text",
    "pwd": "none",
}


class ShellTool(BaseTool):
    """Run an allowlisted command whose file arguments stay inside the workspace."""

    name = "shell"
    description = "Run a restricted shell command (allowlisted, workspace-only)."
    risk_level = RiskLevel.GUARDED
    required_capability: ClassVar[str] = CAPABILITY_SHELL_EXEC

    ALLOWLIST: ClassVar[list[str]] = ["ls", "pwd", "echo", "cat", "grep", "find", "date"]

    #: Per-command declared grammar.  A command with no entry cannot run.
    FLAGS: ClassVar[dict[str, dict[str, FlagKind]]] = {
        "ls": _LS_FLAGS,
        "cat": _CAT_FLAGS,
        "pwd": _PWD_FLAGS,
        "echo": _ECHO_FLAGS,
        "grep": _GREP_FLAGS,
        "find": _FIND_FLAGS,
        "date": _DATE_FLAGS,
    }

    #: Commands whose short flags may be clustered (``-la`` == ``-l -a``).
    #: ``find`` is excluded: ``-name`` is one option, not ``-n -a -m -e``.
    BUNDLED_SHORT_FLAGS: ClassVar[frozenset[str]] = frozenset(
        {"ls", "cat", "pwd", "echo", "grep", "date"}
    )

    #: ``find`` expression tokens that name no file and take no argument.
    _FIND_EXPRESSION_TOKENS: ClassVar[frozenset[str]] = frozenset({"(", ")", "!", ","})

    #: ``grep`` flags that supply the pattern themselves.  Once one of these is
    #: seen, every remaining positional is a *file*, not the pattern.
    _GREP_PATTERN_SOURCES: ClassVar[frozenset[str]] = frozenset({"-e", "--regexp", "-f", "--file"})

    def __init__(self, enable_shell: bool, workspace_root: str | Path | None = None):
        self._workspace = WorkspaceFilesystem(workspace_root or _workspace_root())
        if not enable_shell:
            self.risk_level = RiskLevel.BLOCKED

    def bind_workspace(self, workspace_root: str | Path) -> None:
        self._workspace = WorkspaceFilesystem(workspace_root)

    # ── validation ──────────────────────────────────────────────────

    def _validate_path(self, arg: str, *, what: str = "argument", base: Path | None = None) -> None:
        """Reject traversal and symlink escapes before subprocess execution.

        ``base`` is the directory the command will actually run in.  Validating
        a relative name against the workspace root while the subprocess opens it
        relative to a sub-directory would check one path and open another.
        """
        try:
            if base is None:
                self._workspace.resolve(arg, allow_root=arg in ("", "."))
            else:
                self._workspace.resolve_from(base, arg, allow_root=arg in ("", "."))
        except (OSError, ValueError) as exc:
            raise ShellCommandError(f"Path is outside the workspace ({what}): {arg}") from exc

    @staticmethod
    def _looks_like_a_path(token: str) -> bool:
        """True for tokens that can only be a path, whatever the flag grammar says.

        Deliberately syntactic, so it stays independent of the tables.  A bare
        relative name (``notes.txt``) is *not* path-shaped: it can only name a
        workspace entry anyway, because the subprocess runs with ``cwd`` set to
        the workspace root.
        """
        if not token:
            return False
        if token.startswith(("/", "\\", "~")):
            return True
        if ntpath.splitdrive(token)[0]:
            return True
        return "/" in token or "\\" in token

    def _net_check(self, token: str, *, what: str, base: Path | None = None) -> None:
        """M2: a path-shaped token must be contained, in any position or spelling."""
        candidate = token
        if token.startswith("--") and "=" in token:
            candidate = token.partition("=")[2]
        if self._looks_like_a_path(candidate):
            self._validate_path(candidate, what=what, base=base)

    @staticmethod
    def _refusal(command: str, flag: str) -> ShellCommandError:
        reason = _NAMED_REFUSALS.get(command, {}).get(flag)
        detail = f" — it {reason}" if reason else ""
        return ShellCommandError(f"Flag not allowed for {command}: {flag}{detail}")

    def _flag_kinds(self, command: str, flag: str) -> tuple[str, ...]:
        """Resolve a flag token to the kinds of value-tokens it consumes."""
        kind = self.FLAGS[command].get(flag)
        if kind is None:
            raise self._refusal(command, flag)
        if kind is FlagKind.TUPLE:
            return _FLAG_TUPLES[flag]
        return (kind.value,)

    def _validate_args(self, command: str, args: list[str], *, base: Path | None = None) -> None:
        """Walk the vector once, accepting declared tokens and refusing the rest.

        Raises :class:`ShellCommandError` for an undeclared flag, a flag used
        with the wrong shape (``--flag=value`` on a boolean, a missing value),
        or any argument naming a path outside the workspace.  ``base`` is the
        resolved working directory the command will run in, so a relative name
        is validated against the file that will actually be opened.
        """
        if command not in self.FLAGS:  # pragma: no cover - the allowlist gate runs first
            raise ShellCommandError(f"Command not allowed: {command}")

        bundles = command in self.BUNDLED_SHORT_FLAGS
        positionals: list[str] = []
        find_paths: list[str] = []
        expression_started = False
        end_of_options = False
        #: ``grep`` only treats its *first* positional as a pattern when no
        #: pattern was supplied by a flag.  With ``-e``/``-f`` present, every
        #: positional is a file — so the positional policy depends on the flags
        #: actually seen, not on a fixed position.
        grep_pattern_supplied = False

        i = 0
        while i < len(args):
            token = args[i]

            if not end_of_options and token == "--":
                end_of_options = True
                for extra in args[i + 1 :]:
                    self._net_check(extra, what="argument after --", base=base)
                positionals.extend(args[i + 1 :])
                if command == "find":
                    find_paths.extend(args[i + 1 :])
                break

            if not end_of_options and token.startswith("-") and token != "-":
                i, consumed = self._consume_flag(command, args, i, bundles, base=base)
                if command == "find":
                    expression_started = True
                elif consumed in self._GREP_PATTERN_SOURCES:
                    grep_pattern_supplied = True
                continue

            # -- a positional token -----------------------------------------
            self._net_check(token, what="positional argument", base=base)
            if command == "find":
                if not expression_started:
                    if token in self._FIND_EXPRESSION_TOKENS:
                        expression_started = True
                    else:
                        find_paths.append(token)
                elif token not in self._FIND_EXPRESSION_TOKENS:
                    raise ShellCommandError(f"Unexpected token in a find expression: {token!r}")
            else:
                positionals.append(token)
            i += 1

        if command == "find":
            for path in find_paths:
                self._validate_path(path, what="find path", base=base)
        elif command == "date":
            self._validate_date_operands(positionals)
        else:
            self._validate_positionals(
                command, positionals, pattern_supplied=grep_pattern_supplied, base=base
            )

    def _consume_flag(
        self,
        command: str,
        args: list[str],
        index: int,
        bundles: bool,
        *,
        base: Path | None = None,
    ) -> tuple[int, str]:
        """Validate the flag token at ``index``.

        Returns ``(next_index, flag_name)``; the flag name is the spelling that
        actually consumed the value (the short option that terminated a cluster,
        not the cluster token), so the caller can reason about *which* option it
        saw rather than guessing from the surface token.
        """
        token = args[index]

        if token.startswith("--"):
            name, sep, attached = token.partition("=")
            kinds = self._flag_kinds(command, name)
            if kinds == ("bool",):
                if sep:
                    raise ShellCommandError(f"Flag does not take a value for {command}: {name}")
                self._net_check(token, what=f"value of {name}")
                return index + 1, name
            if kinds == ("optional_value",):
                # Never swallows the following token: it may be a real path.
                if sep:
                    self._check_piece(attached, "optional_value", command, name)
                self._net_check(token, what=f"value of {name}")
                return index + 1, name
            return (
                self._consume_kinds(
                    command, name, kinds, args, index, attached if sep else None, base=base
                ),
                name,
            )

        if not bundles:
            kinds = self._flag_kinds(command, token)
            if kinds == ("optional_value",):
                return index + 1, token
            return self._consume_kinds(command, token, kinds, args, index, None, base=base), token

        # Short-flag cluster: ``-la`` is ``-l -a``.  A value-taking flag must be
        # last in the cluster; its value may be attached (``-A3``) or the next
        # token (``-A 3``).
        cluster = token[1:]
        if not cluster:
            raise self._refusal(command, token)
        for position, char in enumerate(cluster):
            flag = f"-{char}"
            kinds = self._flag_kinds(command, flag)
            if kinds == ("bool",):
                continue
            remainder = cluster[position + 1 :] or None
            return (
                self._consume_kinds(command, flag, kinds, args, index, remainder, base=base),
                flag,
            )
        self._net_check(token, what="flag")
        return index + 1, token

    def _consume_kinds(
        self,
        command: str,
        flag: str,
        kinds: tuple[str, ...],
        args: list[str],
        index: int,
        attached: str | None,
        *,
        base: Path | None = None,
    ) -> int:
        """Consume and validate the value tokens a flag declares."""
        cursor = index + 1
        pending = attached
        for position, kind in enumerate(kinds):
            if kind == "bool":
                # Consumes nothing.  Reached for whole-word flags (``find -o``,
                # ``find -print0``); a ``bool`` never swallows the next token.
                continue
            if kind == "optional_value":
                if pending is not None:
                    self._check_piece(pending, kind, command, flag, base=base)
                    pending = None
                continue
            if pending is not None and position == 0:
                value = pending
                pending = None
            else:
                if cursor >= len(args):
                    raise ShellCommandError(f"Flag requires a value for {command}: {flag}")
                value = args[cursor]
                cursor += 1
            self._check_piece(value, kind, command, flag, base=base)
        return cursor

    def _check_piece(
        self,
        value: str,
        kind: str,
        command: str,
        flag: str,
        *,
        base: Path | None = None,
    ) -> None:
        """Validate one value token against both mechanisms."""
        if kind == "path":
            # M1: the table says this token is a file the command will open.
            self._validate_path(value, what=f"value of {flag}", base=base)
        elif self._looks_like_a_path(value):
            # M2: path-shaped values are contained whatever the table said.
            self._validate_path(value, what=f"value of {flag}", base=base)

    def _validate_date_operands(self, positionals: list[str]) -> None:
        """Refuse a ``date`` operand that would *set* the clock.

        GNU ``date`` applies a bare operand as a new time when it is not a parse
        or format instruction, so ``date 092612302026`` attempts
        ``settimeofday``.  Only operands that are explicitly a parse instruction
        (``@EPOCH``) or a format string (``+FORMAT``) are safe to hand through;
        every other operand is refused before the subprocess starts, and the
        refusal names ``+FORMAT`` so the caller knows the allowed shape.
        """
        for operand in positionals:
            if operand.startswith("+"):
                continue  # ``+FORMAT`` — display only, never a time set
            if operand.startswith("@"):
                continue  # ``@EPOCH`` — a parse instruction, opens nothing
            raise ShellCommandError(
                "date refuses this operand: it would set the system clock; "
                "use a read-only form such as 'date -d @EPOCH' or 'date +FORMAT'"
            )

    def _validate_positionals(
        self,
        command: str,
        positionals: list[str],
        *,
        pattern_supplied: bool = False,
        base: Path | None = None,
    ) -> None:
        policy = _POSITIONAL_POLICY.get(command)
        if policy == "none":
            if positionals:
                raise ShellCommandError(f"Command takes no arguments: {command} {positionals[0]!r}")
            return
        if policy == "text":
            return  # already net-checked
        if policy == "paths_after_first":
            # grep: the first positional is the pattern and may be any regex —
            # but only when no pattern came from ``-e``/``-f``.  With a flag
            # pattern present grep reads *every* positional as a file, so
            # treating the first as a pattern would leave a real file argument
            # unvalidated and make the second mechanism carry the boundary.
            targets = positionals if pattern_supplied else positionals[1:]
        elif policy == "paths":
            targets = positionals
        else:  # pragma: no cover - defensive
            raise ShellCommandError(f"unknown positional policy {policy!r}")
        for target in targets:
            if command == "cat" and target == "-":
                continue  # stdin marker: opens nothing on the filesystem
            self._validate_path(target, what="positional argument", base=base)

    # ── execution ───────────────────────────────────────────────────

    @staticmethod
    def _pin_directory_fd(target: Path) -> tuple[int, tuple[int, int]]:
        """Open ``target`` as a pinned non-symlink directory fd and capture its inode."""
        flags = os.O_RDONLY | os.O_CLOEXEC
        if hasattr(os, "O_DIRECTORY"):
            flags |= os.O_DIRECTORY
        if hasattr(os, "O_NOFOLLOW"):
            flags |= os.O_NOFOLLOW
        try:
            fd = os.open(target, flags)
        except OSError as exc:
            if exc.errno == errno.ELOOP:
                raise FilesystemBoundaryError(
                    "Workspace directory must not be a symlink.",
                    error_code="symlink_denied",
                ) from exc
            if exc.errno == errno.ENOTDIR:
                try:
                    if stat.S_ISLNK(os.lstat(target).st_mode):
                        raise FilesystemBoundaryError(
                            "Workspace directory must not be a symlink.",
                            error_code="symlink_denied",
                        ) from exc
                except OSError:
                    pass
            raise FilesystemBoundaryError(
                "Workspace directory is unavailable.",
                error_code="workspace_unavailable",
            ) from exc
        try:
            info = os.fstat(fd)
            if not stat.S_ISDIR(info.st_mode):
                raise FilesystemBoundaryError(
                    "Workspace directory is unavailable.",
                    error_code="workspace_unavailable",
                )
            return fd, (info.st_dev, info.st_ino)
        except BaseException:
            os.close(fd)
            raise

    @staticmethod
    def _verify_pinned_cwd(
        target: Path,
        pinned_fd: int,
        expected_identity: tuple[int, int],
    ) -> None:
        """Fail closed if ``target`` was swapped or turned into a symlink after pinning."""
        try:
            fd_info = os.fstat(pinned_fd)
            path_info = os.lstat(target)
        except OSError as exc:
            raise FilesystemBoundaryError(
                "Workspace directory changed during validation.",
                error_code="workspace_race_detected",
            ) from exc
        if stat.S_ISLNK(path_info.st_mode):
            raise FilesystemBoundaryError(
                "Workspace directory must not be a symlink.",
                error_code="symlink_denied",
            )
        if not stat.S_ISDIR(path_info.st_mode) or not stat.S_ISDIR(fd_info.st_mode):
            raise FilesystemBoundaryError(
                "Workspace directory is unavailable.",
                error_code="workspace_unavailable",
            )
        if (path_info.st_dev, path_info.st_ino) != expected_identity or (
            fd_info.st_dev,
            fd_info.st_ino,
        ) != expected_identity:
            raise FilesystemBoundaryError(
                "Workspace directory changed during validation.",
                error_code="workspace_race_detected",
            )

    async def execute(self, inputs: dict) -> dict:
        raw_cwd: str | None = None
        if "cwd" in inputs and inputs.get("cwd") is not None:
            candidate_cwd = inputs.get("cwd")
            if not isinstance(candidate_cwd, str) or not candidate_cwd.strip():
                return {
                    "success": False,
                    "output": "",
                    "error": "Invalid workspace cwd.",
                    "error_code": "invalid_input",
                }
            raw_cwd = candidate_cwd.strip()
            try:
                self._workspace.resolve(raw_cwd, allow_root=raw_cwd == ".")
            except FilesystemBoundaryError:
                return {
                    "success": False,
                    "output": "",
                    "error": "Path is outside the authorized workspace policy.",
                    "error_code": "path_outside_workspace",
                }
        command = str(inputs.get("command", "")).strip()
        if not command:
            return {
                "success": False,
                "output": "",
                "error": "Missing command",
                "error_code": "invalid_input",
            }
        # ``subprocess`` refuses an argument containing a NUL byte by raising
        # ``ValueError`` at call time.  That is a *typed* sandbox failure, not a
        # crash the caller must catch, so it is refused here where every other
        # policy violation is.
        if "\x00" in command:
            return {
                "success": False,
                "output": "",
                "error": "Invalid command (NUL byte)",
                "error_code": "invalid_input",
            }

        try:
            parts = shlex.split(command)
        except ValueError:
            return {
                "success": False,
                "output": "",
                "error": "Invalid command (bad quoting)",
                "error_code": "invalid_input",
            }
        if not parts:
            return {
                "success": False,
                "output": "",
                "error": "Invalid command",
                "error_code": "invalid_input",
            }

        if parts[0] not in self.ALLOWLIST:
            return {
                "success": False,
                "output": "",
                "error": f"Command not allowed: {parts[0]}",
                "error_code": "permission_denied",
            }

        try:
            # Resolve the working directory FIRST: argument validation must be
            # evaluated against the directory the subprocess will actually run
            # in, not against the workspace root.
            root = self._workspace.resolve(".", allow_root=True)
            cwd_target = (
                self._workspace.resolve(raw_cwd, allow_root=raw_cwd == ".")
                if raw_cwd is not None
                else root
            )
            self._validate_args(parts[0], parts[1:], base=cwd_target)
            pinned_fd, cwd_identity = self._pin_directory_fd(cwd_target)
        except ShellCommandError as exc:
            return {
                "success": False,
                "output": "",
                "error": str(exc),
                "error_code": "invalid_input",
            }
        except FilesystemBoundaryError as exc:
            return {
                "success": False,
                "output": "",
                "error": str(exc),
                "error_code": getattr(exc, "error_code", None) or "path_outside_workspace",
            }

        try:
            try:
                self._verify_pinned_cwd(cwd_target, pinned_fd, cwd_identity)
                # Also verify the workspace root itself was not replaced by a symlink.
                if root != cwd_target:
                    root_fd, root_identity = self._pin_directory_fd(root)
                    try:
                        self._verify_pinned_cwd(root, root_fd, root_identity)
                    finally:
                        os.close(root_fd)
            except FilesystemBoundaryError as exc:
                return {
                    "success": False,
                    "output": "",
                    "error": str(exc),
                    "error_code": getattr(exc, "error_code", None) or "workspace_race_detected",
                }

            # The worker owns its own descriptor.  ``asyncio.to_thread`` cannot
            # be cancelled once the call is queued, so the coroutine's ``finally``
            # must not close the descriptor the queued worker is about to use:
            # it would spawn with a dangling /proc/self/fd path.
            worker_fd = os.dup(pinned_fd)
            os.set_inheritable(worker_fd, False)
            proc_fd_cwd = Path(f"/proc/self/fd/{worker_fd}")
            spawn_cwd: Path = proc_fd_cwd if proc_fd_cwd.is_dir() else cwd_target
            worker = _WorkerDescriptor(worker_fd)

            def _run() -> subprocess.CompletedProcess[str]:
                if not worker.take():
                    # The coroutine was cancelled before this item started and
                    # already closed the descriptor; never touch it here.
                    return subprocess.CompletedProcess(parts, -1, "", "worker cancelled")
                try:
                    return subprocess.run(
                        parts,
                        capture_output=True,
                        text=True,
                        timeout=10,
                        check=False,
                        cwd=spawn_cwd,
                    )
                finally:
                    worker.close()

            try:
                proc = await asyncio.to_thread(_run)
                out = (proc.stdout or "") + (proc.stderr or "")
                if len(out) > _MAX_OUTPUT_CHARS:
                    out = out[:_MAX_OUTPUT_CHARS] + _OUTPUT_TRUNCATION_MARKER
                if proc.returncode != 0:
                    return {
                        "success": False,
                        "output": out,
                        "error": f"Exit {proc.returncode}",
                        "error_code": "command_failed",
                    }
                return {"success": True, "output": out, "error": None}
            except subprocess.TimeoutExpired:
                return {
                    "success": False,
                    "output": "",
                    "error": "Command timed out",
                    "error_code": "command_timeout",
                }
            except OSError:
                return {
                    "success": False,
                    "output": "",
                    "error": "Command execution failed.",
                    "error_code": "execution_error",
                }
            finally:
                # Covers cancellation (the worker keeps ownership when it started)
                # and a thread-pool that refused the call before it ran.
                worker.close_if_unclaimed()
        finally:
            os.close(pinned_fd)
