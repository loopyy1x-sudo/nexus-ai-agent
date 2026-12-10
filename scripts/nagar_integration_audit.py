"""Rebuild the NAGAR old-PR map and re-verify prior unique branches.

The audit is read-only.  It compares each branch's own merge-base-to-tip diff with
current main; it never uses the union of files touched by all branch commits.
"""

from __future__ import annotations

import argparse
import ast
import collections
import difflib
import hashlib
import json
import re
import subprocess
from pathlib import Path
from typing import Any

PREVIOUS_LEDGER_REV = "220355c505986468ab0c0d304d70111dd2630521"
PREVIOUS_LEDGER_PATH = "docs/audits/branch_ledger_2026-12-09.json"
AUDIT_DATE = "2026-12-10"
MERGE_RE = re.compile(r"^Merge pull request #(\d+) from bot523h/(.+)$")
SQUASH_RE = re.compile(r"\(#(\d+)\)$")
EXPERIMENT_RE = re.compile(
    r"\b(experiment(?:al)?|spike|prototype|research|poc|proof[- ]of[- ]concept|"
    r"not intended to merge)\b",
    re.IGNORECASE,
)
RESEARCH_PREFIXES = (
    "research/",
    "docs/research/",
    "docs/research",
    "notebooks/",
    "scratch/",
    ".scratch/",
)
NOISE_PREFIXES = (".agents/board.json",)
DUPLICATE_TIPS = {
    "6322f92efe773f178a1fac7025ead8e32b9b514a": [
        "arena/0d83aeb9-nexus-ai-agent",
        "arena/98256240-nexus-ai-agent",
        "arena/fd837e50-nexus-ai-agent",
    ],
    "1795327bbd92796d016a96c354837ca90f6453af": [
        "arena/571c132e-nexus-ai-agent",
        "arena/veritas-neuro-physical-cinema",
    ],
    "e9c58a3083d3a6ca0d47c4c9bd4c9fe633e77a5e": [
        "arena/c0f0bd81-nexus-ai-agent",
        "arena/c472c71a-nexus-ai-agent",
    ],
    "acaeb61a26c91fd0bb38cd4cccd2d6746f1980c2": [
        "arena/m11-final-evidence",
        "arena/m11-live-truth",
    ],
    "3f09aba7deda843de389ff2520bedc942c14ef82": [
        "overnight/nagar-20261004",
        "sync/nagar-gatec-20261005",
    ],
}


class Git:
    def __init__(self, repo: Path) -> None:
        self.repo = repo

    def run(self, *args: str, check: bool = True, input_text: str | None = None) -> str:
        proc = subprocess.run(
            ["git", "--git-dir", str(self.repo), *args],
            input=input_text,
            text=True,
            capture_output=True,
            check=False,
        )
        if check and proc.returncode:
            raise RuntimeError(f"git {' '.join(args)} failed: {proc.stderr.strip()}")
        return proc.stdout

    def bytes(self, *args: str, input_bytes: bytes | None = None) -> bytes:
        proc = subprocess.run(
            ["git", "--git-dir", str(self.repo), *args],
            input=input_bytes,
            capture_output=True,
            check=False,
        )
        if proc.returncode:
            raise RuntimeError(proc.stderr.decode("utf-8", "replace").strip())
        return proc.stdout


class CatFile:
    def __init__(self, git: Git) -> None:
        self.proc = subprocess.Popen(
            ["git", "--git-dir", str(git.repo), "cat-file", "--batch"],
            stdin=subprocess.PIPE,
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
        )

    def read(self, oid: str) -> tuple[str, bytes]:
        assert self.proc.stdin is not None and self.proc.stdout is not None
        self.proc.stdin.write((oid + "\n").encode())
        self.proc.stdin.flush()
        header = self.proc.stdout.readline().decode().strip().split()
        if len(header) != 3:
            raise RuntimeError(f"cat-file failed for {oid}: {header}")
        _, kind, size_text = header
        size = int(size_text)
        data = self.proc.stdout.read(size)
        self.proc.stdout.read(1)
        return kind, data

    def close(self) -> None:
        assert self.proc.stdin is not None
        self.proc.stdin.close()
        self.proc.wait(timeout=10)


def normalize_lines(data: bytes) -> list[str]:
    text = data.decode("utf-8")
    return [line.strip() for line in text.splitlines() if line.strip()]


def normalized_digest(lines: list[str]) -> str:
    return hashlib.sha256("\n".join(lines).encode("utf-8")).hexdigest()


def python_symbols(data: bytes) -> dict[str, str]:
    tree = ast.parse(data.decode("utf-8"))
    symbols: dict[str, str] = {}
    for node in tree.body:
        if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef)):
            signature = ast.dump(node.args, include_attributes=False)
            if node.returns is not None:
                signature += " -> " + ast.dump(node.returns, include_attributes=False)
            symbols[node.name] = signature
        elif isinstance(node, ast.ClassDef):
            signature = ast.dump(
                ast.Tuple(elts=list(node.bases), ctx=ast.Load()), include_attributes=False
            )
            symbols[node.name] = signature
    return symbols


def is_noise(path: str) -> bool:
    return any(path == prefix or path.startswith(prefix) for prefix in NOISE_PREFIXES)


def is_research_path(path: str) -> bool:
    return any(path.startswith(prefix) for prefix in RESEARCH_PREFIXES)


def patch_ids(git: Git, revision_range: str) -> set[str]:
    stream = git.run("log", "--format=%H", "-p", "--no-merges", "--binary", revision_range)
    proc = subprocess.run(
        ["git", "--git-dir", str(git.repo), "patch-id", "--stable"],
        input=stream,
        text=True,
        capture_output=True,
        check=True,
    )
    return {line.split()[1] for line in proc.stdout.splitlines() if len(line.split()) == 2}


def commit_patch_id(git: Git, commit: str) -> str:
    stream = git.run("show", "--format=%H", "-p", "--no-ext-diff", "--binary", commit)
    proc = subprocess.run(
        ["git", "--git-dir", str(git.repo), "patch-id", "--stable"],
        input=stream,
        text=True,
        capture_output=True,
        check=True,
    )
    return proc.stdout.split()[1] if proc.stdout.strip() else ""


def diff_patch_id(git: Git, base: str, tip: str) -> str:
    stream = git.run("diff", "--binary", "--full-index", base, tip)
    proc = subprocess.run(
        ["git", "--git-dir", str(git.repo), "patch-id", "--stable"],
        input=stream,
        text=True,
        capture_output=True,
        check=True,
    )
    return proc.stdout.split()[1] if proc.stdout.strip() else ""


def changed_files(git: Git, base: str, tip: str) -> list[dict[str, str]]:
    raw = git.bytes("diff", "--name-status", "--no-renames", "-z", base, tip)
    parts = raw.decode("utf-8", "surrogateescape").split("\0")
    rows: list[dict[str, str]] = []
    index = 0
    while index < len(parts):
        status = parts[index]
        index += 1
        if not status:
            continue
        path = parts[index]
        index += 1
        rows.append({"status": status, "path": path})
    return rows


def blob_oid(git: Git, revision: str, path: str) -> str | None:
    proc = subprocess.run(
        ["git", "--git-dir", str(git.repo), "rev-parse", "--verify", f"{revision}:{path}"],
        text=True,
        capture_output=True,
        check=False,
    )
    return proc.stdout.strip() if proc.returncode == 0 else None


def build_main_blob_index(git: Git, main: str) -> tuple[dict[str, list[str]], dict[str, list[str]]]:
    exact: dict[str, list[str]] = collections.defaultdict(list)
    normalized: dict[str, list[str]] = collections.defaultdict(list)
    raw = git.run("ls-tree", "-r", "-z", main)
    cat = CatFile(git)
    try:
        for entry in raw.split("\0"):
            if not entry:
                continue
            metadata, path = entry.split("\t", 1)
            _mode, kind, oid = metadata.split()
            if kind != "blob":
                continue
            exact[oid].append(path)
            if Path(path).suffix.lower() in {".py", ".md", ".txt", ".json", ".yml", ".yaml"}:
                try:
                    _, data = cat.read(oid)
                    if b"\0" not in data:
                        normalized[normalized_digest(normalize_lines(data))].append(path)
                except (UnicodeDecodeError, RuntimeError, SyntaxError):
                    continue
    finally:
        cat.close()
    return dict(exact), dict(normalized)


def compare_file(
    git: Git,
    cat: CatFile,
    main: str,
    tip: str,
    path: str,
    main_exact: dict[str, list[str]],
    main_normalized: dict[str, list[str]],
) -> dict[str, Any]:
    branch_oid = blob_oid(git, tip, path)
    main_oid = blob_oid(git, main, path)
    result: dict[str, Any] = {
        "path": path,
        "branch_blob": branch_oid,
        "main_blob": main_oid,
        "method": "UNMATCHED",
        "ratio": 0.0,
        "citation": "",
    }
    if branch_oid is None:
        if main_oid is None:
            result.update(method="EXACT", ratio=1.0, citation=f"{main}:{path} (absent both)")
            return result
        result["reason"] = "deleted on branch"
        return result
    _, branch_data = cat.read(branch_oid)
    if main_oid is not None:
        _, main_data = cat.read(main_oid)
        if branch_data == main_data:
            result.update(method="EXACT", ratio=1.0, citation=f"{main}:{path}")
            return result
        if b"\0" not in branch_data and b"\0" not in main_data:
            try:
                branch_lines = normalize_lines(branch_data)
                main_lines = normalize_lines(main_data)
                ratio = difflib.SequenceMatcher(None, branch_lines, main_lines).ratio()
                result["ratio"] = round(ratio, 6)
                if ratio >= 0.90:
                    result.update(method="NORMALIZED_LINES_90", citation=f"{main}:{path}")
                    return result
                if path.endswith(".py"):
                    branch_symbols = python_symbols(branch_data)
                    main_symbols = python_symbols(main_data)
                    if branch_symbols and all(
                        main_symbols.get(name) == signature
                        for name, signature in branch_symbols.items()
                    ):
                        result.update(method="PYTHON_AST_SYMBOLS", citation=f"{main}:{path}")
                        return result
            except (UnicodeDecodeError, SyntaxError, ValueError):
                result["reason"] = "text or Python AST comparison failed"
                return result
        else:
            result["reason"] = "binary content differs"
            return result
    else:
        moved = main_exact.get(branch_oid, [])
        if moved:
            result.update(method="MOVED_EXACT", ratio=1.0, citation=f"{main}:{moved[0]}")
            return result
        if b"\0" not in branch_data:
            try:
                digest = normalized_digest(normalize_lines(branch_data))
                moved_normalized = main_normalized.get(digest, [])
                if moved_normalized:
                    result.update(
                        method="MOVED_NORMALIZED_90",
                        ratio=1.0,
                        citation=f"{main}:{moved_normalized[0]}",
                    )
                    return result
            except UnicodeDecodeError:
                pass
        result["reason"] = "path absent from main and content not found elsewhere"
    return result


def old_pr_map(git: Git, main: str, branches: list[dict[str, Any]]) -> dict[str, Any]:
    records: dict[int, dict[str, Any]] = {}
    merge_log = (
        git.run("main", "--no-walk")
        if False
        else git.run("log", main, "--merges", "--format=%H%x09%s%x09%an%x09%ae%x09%cI")
    )
    for line in merge_log.splitlines():
        sha, subject, author, email, date = line.split("\t", 4)
        match = MERGE_RE.match(subject)
        if not match:
            continue
        number = int(match.group(1))
        records[number] = {
            "old_pr": number,
            "merge_sha": sha,
            "branch": match.group(2),
            "subject": subject,
            "author": author,
            "email": email,
            "date": date,
            "kind": "MERGE_COMMIT",
        }
    squash_log = git.run("log", main, "--no-merges", "--format=%H%x09%s%x09%an%x09%ae%x09%cI")
    for line in squash_log.splitlines():
        sha, subject, author, email, date = line.split("\t", 4)
        match = SQUASH_RE.search(subject)
        if not match:
            continue
        number = int(match.group(1))
        records.setdefault(
            number,
            {
                "old_pr": number,
                "merge_sha": sha,
                "branch": "",
                "subject": subject,
                "author": author,
                "email": email,
                "date": date,
                "kind": "SQUASH_COMMIT",
            },
        )
    for record in records.values():
        sha = record["merge_sha"]
        if record["kind"] == "MERGE_COMMIT":
            files = git.run("diff", "--name-status", f"{sha}^1", sha)
            record["patch_id"] = diff_patch_id(git, f"{sha}^1", sha)
        else:
            files = git.run("diff", "--name-status", f"{sha}^", sha)
            record["patch_id"] = diff_patch_id(git, f"{sha}^", sha)
        record["files"] = sorted(files.splitlines())
        record["tree_diff"] = sorted(line for line in files.splitlines() if line)
    by_branch = {record["branch"]: record for record in records.values() if record["branch"]}
    by_patch: dict[str, list[dict[str, Any]]] = collections.defaultdict(list)
    by_files: dict[tuple[str, ...], list[dict[str, Any]]] = collections.defaultdict(list)
    for record in records.values():
        if record["patch_id"]:
            by_patch[record["patch_id"]].append(record)
        by_files[tuple(record["tree_diff"])].append(record)
    rows: list[dict[str, Any]] = []
    for branch in branches:
        name = branch["name"]
        tip = branch["tip_sha"]
        row: dict[str, Any] = {"branch": name, "tip_sha": tip, "old_pr": None, "method": "UNMAPPED"}
        direct = by_branch.get(name)
        if direct:
            row.update(
                old_pr=direct["old_pr"], method="MERGE_SUBJECT", merge_sha=direct["merge_sha"]
            )
            rows.append(row)
            continue
        base = git.run("merge-base", main, tip).strip()
        branch_patch_id = diff_patch_id(git, base, tip)
        patch_matches = {record["old_pr"]: record for record in by_patch.get(branch_patch_id, [])}
        if len(patch_matches) == 1:
            record = next(iter(patch_matches.values()))
            row.update(old_pr=record["old_pr"], method="PATCH_ID", merge_sha=record["merge_sha"])
            rows.append(row)
            continue
        own_tree_diff = tuple(
            sorted(f"{item['status']}\t{item['path']}" for item in changed_files(git, base, tip))
        )
        file_matches = by_files.get(own_tree_diff, [])
        if len(file_matches) == 1:
            record = file_matches[0]
            row.update(
                old_pr=record["old_pr"],
                method="TREE_DIFF_EQUALITY",
                merge_sha=record["merge_sha"],
            )
            rows.append(row)
            continue
        metadata = git.run("show", "-s", "--format=%s%x09%an%x09%ae%x09%cI", tip).strip()
        subject, author, email, date = metadata.split("\t", 3)
        candidates: list[tuple[float, dict[str, Any]]] = []
        for record in records.values():
            subject_ratio = difflib.SequenceMatcher(
                None, subject.lower(), re.sub(r"\s*\(#\d+\)$", "", record["subject"]).lower()
            ).ratio()
            same_author = (
                author.lower() == record["author"].lower()
                or email.lower() == record["email"].lower()
            )
            try:
                from datetime import datetime

                delta_days = abs(
                    (
                        datetime.fromisoformat(date.replace("Z", "+00:00"))
                        - datetime.fromisoformat(record["date"].replace("Z", "+00:00"))
                    ).days
                )
            except ValueError:
                delta_days = 9999
            if same_author and delta_days <= 45 and subject_ratio >= 0.65:
                candidates.append((subject_ratio - delta_days / 1000, record))
        if candidates:
            candidates.sort(key=lambda item: item[0], reverse=True)
            if len(candidates) == 1 or candidates[0][0] - candidates[1][0] >= 0.10:
                record = candidates[0][1]
                row.update(
                    old_pr=record["old_pr"],
                    method="SUBJECT_AUTHOR_DATE_PROXIMITY",
                    merge_sha=record["merge_sha"],
                )
        rows.append(row)
    duplicate_groups = []
    for tip, names in DUPLICATE_TIPS.items():
        canonical = sorted(names)[0]
        duplicate_groups.append({"tip_sha": tip, "canonical": canonical, "branches": names})
        for row in rows:
            if row["branch"] in names and row["branch"] != canonical:
                row["duplicate_of"] = canonical
    return {
        "records": list(records.values()),
        "branch_rows": rows,
        "duplicate_groups": duplicate_groups,
    }


def classify_branch(
    git: Git,
    cat: CatFile,
    main: str,
    branch: dict[str, Any],
    old_pr: int | None,
    main_exact: dict[str, list[str]],
    main_normalized: dict[str, list[str]],
    canonical_duplicates: dict[str, str],
) -> dict[str, Any]:
    name = branch["name"]
    tip = branch["tip_sha"]
    base = git.run("merge-base", main, tip).strip()
    ahead_behind = git.run("rev-list", "--left-right", "--count", f"{main}...{tip}").strip()
    behind, ahead = (int(value) for value in ahead_behind.split())
    shortstat = git.run("diff", "--shortstat", base, tip).strip()
    files = changed_files(git, base, tip)
    comparisons = [
        compare_file(git, cat, main, tip, item["path"], main_exact, main_normalized)
        for item in files
    ]
    own_commits = git.run("rev-list", "--reverse", f"{main}..{tip}").splitlines()
    commit_text = git.run("log", "--format=%H%n%s%n%b%x00", f"{main}..{tip}")
    experimental_marker = bool(EXPERIMENT_RE.search(name) or EXPERIMENT_RE.search(commit_text))
    research_confined = bool(files) and all(is_research_path(item["path"]) for item in files)
    not_intended = "not intended to merge" in commit_text.lower()
    canonical = canonical_duplicates.get(tip)
    row: dict[str, Any] = {
        "branch": name,
        "tip_sha": tip,
        "merge_base": base,
        "ahead": ahead,
        "behind": behind,
        "own_diff_stats": shortstat,
        "own_files": files,
        "comparisons": comparisons,
        "old_pr": old_pr,
        "commands": {
            "merge_base": f"git merge-base {main} refs/heads/{name}",
            "ahead_behind": f"git rev-list --left-right --count {main}...refs/heads/{name}",
            "own_diff": f"git diff --name-status --no-renames {base} refs/heads/{name}",
            "own_diff_stats": f"git diff --shortstat {base} refs/heads/{name}",
            "content": (
                "scripts/nagar_integration_audit.py compare_file "
                "(cat-file + normalized lines + Python AST)"
            ),
        },
        "tests_present": any(item["path"].startswith("tests/") for item in files),
        "own_commits": own_commits,
    }
    if canonical and canonical != name:
        row.update(classification="DUPLICATE_OF", duplicate_of=canonical, reason="identical tip")
        return row
    substantive = [item for item in comparisons if not is_noise(item["path"])]
    noise_only = bool(comparisons) and not substantive
    equivalent_methods = {"EXACT", "NORMALIZED_LINES_90", "PYTHON_AST_SYMBOLS"}
    substantive_equivalent = bool(substantive) and all(
        item["method"] in equivalent_methods for item in substantive
    )
    moved_only = bool(substantive) and all(
        item["method"] in {"MOVED_EXACT", "MOVED_NORMALIZED_90"} for item in substantive
    )
    unknown = [
        item for item in comparisons if item.get("reason") == "text or Python AST comparison failed"
    ]
    if old_pr is not None and substantive_equivalent:
        row.update(classification="MERGED_VIA_OLD_PR", reason=f"old#{old_pr} content verified")
    elif substantive_equivalent:
        row.update(
            classification="MERGED_CONTENT_EQUIVALENT",
            reason="all substantive content matched main",
        )
    elif moved_only:
        citations = sorted({item["citation"] for item in substantive})
        row.update(classification="SUPERSEDED", reason="content moved in main", citations=citations)
    elif experimental_marker and (research_confined or not_intended):
        row.update(
            classification="EXPERIMENTAL",
            reason="explicit experiment/research marker and confined or not-intended note",
        )
    elif noise_only:
        row.update(
            classification="NOISE", reason="board/evidence-only change", decision="DROP_KEEP_BRANCH"
        )
    elif unknown:
        row.update(
            classification="UNKNOWN",
            reason="; ".join(f"{item['path']}: {item['reason']}" for item in unknown),
        )
    else:
        row.update(classification="UNIQUE_VALUABLE", reason="substantive unmatched content")
    return row


def feature_for(row: dict[str, Any]) -> str:
    name = row["branch"]
    known = {
        "arena/01a0cf29-nexus-ai-agent": "observability M0",
        "arena/01a0cf50-nexus-ai-agent": "observability M0",
        "arena/01a0cf30-nexus-ai-agent": "claim-lease/inbox",
        "arena/01a0cf98-nexus-ai-agent": "stateful scale-zero PG",
        "arena/01a0d244-nexus-ai-agent": "portrait/scene packs + OTIO",
        "arena/01a0d2a2-nexus-ai-agent": "portrait/scene packs + OTIO",
        "arena/01a0d2d6-nexus-ai-agent": "creative integration",
        "arena/01a0cf4c-nexus-ai-agent": "access guard",
        "arena/01a0cb3f-nexus-ai-agent": "reachability",
        "arena/execution-core-v1-nexus-ai-agent": "execution-core-v1 (old#241)",
        "automation/debt-watchdog": "debt-watchdog (old#296)",
        "openhands/omni-recovery-integration-20261105": "omni-recovery (old#316)",
    }
    if name in known:
        return known[name]
    if "01a0181931-" in name:
        return "collision governance"
    paths = [item["path"] for item in row["own_files"]]
    if any("observability" in path or "metrics" in path or "slo" in path for path in paths):
        return "observability"
    if any("access_guard" in path or "ssrf_guard" in path or "security" in path for path in paths):
        return "security/access"
    if any("stateful" in path or "postgres" in path or "migrations" in path for path in paths):
        return "stateful/storage"
    if any("creative" in path or "otio" in path or "pack" in path for path in paths):
        return "creative runtime/packs"
    if any("execution" in path or "job" in path or "lifecycle" in path for path in paths):
        return "execution/job lifecycle"
    if any("maintenance" in path or "backup" in path or "resilience" in path for path in paths):
        return "maintenance/resilience"
    if all(path.startswith("tests/") for path in paths):
        return "tests only"
    if all(path.startswith("docs/") or Path(path).suffix == ".md" for path in paths):
        return "docs/contracts"
    return "other substantive"


def score_feature(name: str, rows: list[dict[str, Any]]) -> dict[str, Any]:
    value = 3
    risk = 3
    if name in {
        "observability M0",
        "claim-lease/inbox",
        "execution-core-v1 (old#241)",
        "omni-recovery (old#316)",
    }:
        value = 5
        risk = 4
    elif name in {
        "stateful scale-zero PG",
        "portrait/scene packs + OTIO",
        "creative integration",
        "access guard",
        "reachability",
        "collision governance",
        "debt-watchdog (old#296)",
    }:
        value = 4
        risk = 4
    elif name in {"security/access", "stateful/storage", "execution/job lifecycle"}:
        value = 4
        risk = 5
    elif name in {"docs/contracts", "tests only"}:
        value = 2
        risk = 2
    if any(row["classification"] == "UNKNOWN" for row in rows):
        risk = max(risk, 4)
    return {
        "feature": name,
        "branches": [row["branch"] for row in rows],
        "value": value,
        "risk": risk,
        "tests_present": any(row["tests_present"] for row in rows),
        "recommendation": ("PORT_AFTER_GATES" if value / risk >= 1.0 else "REVIEW_FIRST"),
    }


def merge_tree_conflicts(git: Git, main: str, tip: str) -> dict[str, Any]:
    proc = subprocess.run(
        ["git", "--git-dir", str(git.repo), "merge-tree", "--write-tree", "--name-only", main, tip],
        text=True,
        capture_output=True,
        check=False,
    )
    conflicts = [
        line
        for line in proc.stdout.splitlines()
        if line and not re.fullmatch(r"[0-9a-f]{40}", line)
    ]
    return {
        "command": f"git merge-tree --write-tree --name-only {main} {tip}",
        "exit_code": proc.returncode,
        "conflict_count": len(conflicts),
        "conflict_paths": conflicts,
    }


def render_summary(
    payload: dict[str, Any],
    *,
    artifact_name: str | None = None,
    artifact_url: str | None = None,
    ledger_sha256: str | None = None,
) -> str:
    counts = payload["classification_counts"]
    mapping_counts = payload["old_pr_coverage"]["all_branch_methods"]
    lines = [
        "# Branch ledger summary — 2026-12-10",
        "",
        f"- Audit: `NAGAR-INTEGRATION-002`; main: `{payload['main_sha']}`.",
        "- Full machine ledger: `branch_ledger_2026-12-10.json` in Actions artifact "
        f"`{artifact_name or 'PENDING_ARTIFACT_VERIFICATION'}`.",
        f"- Full ledger SHA-256: `{ledger_sha256 or 'PENDING_ARTIFACT_VERIFICATION'}`.",
        f"- Artifact URL: `{artifact_url or 'PENDING_ARTIFACT_VERIFICATION'}`.",
        "- The Actions-generated ledger is canonical. It was produced before artifact "
        "metadata was made summary-only; local regeneration with the corrected generator "
        "can differ at the byte level. The hash above comes from independent verification "
        "of the downloaded artifact bytes.",
        "- In the corrected generator, artifact metadata values are summary-only and are "
        "not embedded in the machine ledger, so `--ledger-sha256` cannot become "
        "self-referential.",
        "- The prior 20,802-line JSON and 663-line Markdown ledgers are preserved in the "
        "same 90-day artifact and removed from the working tree without history rewrite.",
        "",
        "## Method",
        "",
        "For each of the 166 previously `UNIQUE_UNMERGED` branches, the audit used "
        "`git merge-base main B..B` own diffs, never a union of all commit files. Every "
        "changed file was compared with current main by exact bytes, at least 90% "
        "normalized non-blank line match, or Python AST top-level names/signatures. "
        "Missing paths were also checked for exact/normalized content elsewhere in main. "
        "Old PR matches use merge subjects first, then stable patch-id, touched-file "
        "tree-diff equality, and conservative subject/author/date proximity.",
        "",
        "Historical CI remains `UNVERIFIABLE_HISTORICAL`; no stale-base green run is merge "
        "evidence. All rows cite the main SHA, tip SHA, merge-base, and commands in the "
        "machine ledger.",
        "",
        "## Counts",
        "",
        "| Classification | Count |",
        "|---|---:|",
    ]
    for key in (
        "MERGED_VIA_OLD_PR",
        "MERGED_CONTENT_EQUIVALENT",
        "SUPERSEDED",
        "NOISE",
        "EXPERIMENTAL",
        "DUPLICATE_OF",
        "UNIQUE_VALUABLE",
        "UNKNOWN",
    ):
        lines.append(f"| {key} | {counts.get(key, 0)} |")
    lines.extend(
        [
            "",
            "## Old#N coverage",
            "",
            f"Parsed old-PR records: **{len(payload['old_pr_records'])}** "
            f"({sum(record['kind'] == 'MERGE_COMMIT' for record in payload['old_pr_records'])} "
            "merge, "
            f"{sum(record['kind'] == 'SQUASH_COMMIT' for record in payload['old_pr_records'])} "
            "squash).",
            "",
            "| Match method | All branches | Prior unique subset |",
            "|---|---:|---:|",
        ]
    )
    for method in (
        "MERGE_SUBJECT",
        "PATCH_ID",
        "TREE_DIFF_EQUALITY",
        "SUBJECT_AUTHOR_DATE_PROXIMITY",
        "UNMAPPED",
    ):
        lines.append(
            f"| {method} | {mapping_counts.get(method, 0)} | "
            f"{payload['old_pr_coverage']['prior_unique_methods'].get(method, 0)} |"
        )
    lines.extend(
        [
            "",
            "## Duplicate-tip canonical choices",
            "",
            "| Tip | Canonical | Other refs |",
            "|---|---|---|",
        ]
    )
    for group in payload["duplicate_groups"]:
        others = [name for name in group["branches"] if name != group["canonical"]]
        lines.append(
            f"| `{group['tip_sha'][:12]}` | `{group['canonical']}` | "
            + " \\| ".join(f"`{name}`" for name in others)
            + " |"
        )
    lines.extend(
        [
            "",
            "## Feature groups and proposed order",
            "",
            "| Order | Feature | Value | Risk | Ratio | Conflicts | Tests | Recommendation |",
            "|---:|---|---:|---:|---:|---:|---|---|",
        ]
    )
    for index, feature in enumerate(payload["features"], 1):
        lines.append(
            f"| {index} | {feature['feature']} | {feature['value']} | {feature['risk']} | "
            f"{feature['value'] / feature['risk']:.2f} | {feature['conflict_count']} | "
            f"{'Y' if feature['tests_present'] else 'N'} | {feature['recommendation']} |"
        )
    lines.extend(
        [
            "",
            "## Branch rows",
            "",
            "| Branch | Tip | Merge-base | Ahead/behind | Own diff | Class | old#N | Evidence |",
            "|---|---|---|---:|---|---|---:|---|",
        ]
    )
    for row in payload["branches"]:
        evidence = next(
            (item["citation"] for item in row["comparisons"] if item["citation"]),
            row["comparisons"][0]["path"] if row["comparisons"] else "no changed files",
        )
        lines.append(
            f"| `{row['branch']}` | `{row['tip_sha'][:12]}` | `{row['merge_base'][:12]}` | "
            f"{row['ahead']}/{row['behind']} | {row['own_diff_stats'] or '0 files'} | "
            f"{row['classification']} | {row['old_pr'] or '—'} | `{evidence}` |"
        )
    lines.extend(
        [
            "",
            "## Caveats",
            "",
            "- Content equivalence is not a claim that behavior, security, or performance "
            "is identical; it is the requested content-level screen.",
            "- `UNKNOWN` rows require owner/component review before any archival or port decision.",
            "- `DUPLICATE_OF` uses the lexicographically first branch as canonical; the owner "
            "may choose another canonical ref.",
            "- Conflict counts are `git merge-tree --write-tree --name-only` estimates against "
            "the cited main SHA, not merge authorization.",
            "- Local artifact/log download in this sandbox fails at GitHub's blob/result "
            "store with `EOF`; the verification evidence is from the independent Actions "
            "verify job, not from a local copy.",
            "",
            "## Owner decision sheet",
            "",
            "- [ ] Accept the content-level classifications? yes/no",
            "- [ ] Keep all UNKNOWN branches pending review? yes/no",
            "- [ ] Approve the proposed feature order for a later authorized phase? yes/no",
            "- [ ] Authorize ports after fresh current-main CI and security/evidence review? "
            "yes/no",
            "- [ ] Authorize archival of NOISE/DUPLICATE_OF branches? yes/no",
        ]
    )
    return "\n".join(lines) + "\n"


def main() -> None:
    parser = argparse.ArgumentParser()
    parser.add_argument("--repo", type=Path, required=True)
    parser.add_argument("--out", type=Path, required=True)
    parser.add_argument("--summary", type=Path)
    parser.add_argument("--artifact-name")
    parser.add_argument("--artifact-url")
    parser.add_argument("--ledger-sha256")
    args = parser.parse_args()
    git = Git(args.repo)
    main_sha = git.run("rev-parse", "refs/heads/main").strip()
    previous = json.loads(git.run("show", f"{PREVIOUS_LEDGER_REV}:{PREVIOUS_LEDGER_PATH}"))
    prior_unique = [
        branch for branch in previous["branches"] if branch["classification"] == "UNIQUE_UNMERGED"
    ]
    refs = git.run("for-each-ref", "--format=%(refname)%09%(objectname)", "refs/heads").splitlines()
    branches = []
    for line in refs:
        ref, tip = line.split("\t", 1)
        name = ref.removeprefix("refs/heads/")
        if name != "main":
            branches.append({"name": name, "tip_sha": tip})
    mapping = old_pr_map(git, main_sha, branches)
    map_by_branch = {row["branch"]: row for row in mapping["branch_rows"]}
    main_exact, main_normalized = build_main_blob_index(git, main_sha)
    canonical_duplicates = {tip: sorted(names)[0] for tip, names in DUPLICATE_TIPS.items()}
    cat = CatFile(git)
    rows: list[dict[str, Any]] = []
    try:
        for branch in prior_unique:
            old = map_by_branch.get(branch["name"], {})
            rows.append(
                classify_branch(
                    git,
                    cat,
                    main_sha,
                    branch,
                    old.get("old_pr"),
                    main_exact,
                    main_normalized,
                    canonical_duplicates,
                )
            )
    finally:
        cat.close()
    counts = collections.Counter(row["classification"] for row in rows)
    all_methods = collections.Counter(row["method"] for row in mapping["branch_rows"])
    unique_names = {branch["name"] for branch in prior_unique}
    unique_methods = collections.Counter(
        row["method"] for row in mapping["branch_rows"] if row["branch"] in unique_names
    )
    feature_rows: dict[str, list[dict[str, Any]]] = collections.defaultdict(list)
    for row in rows:
        if row["classification"] in {"UNIQUE_VALUABLE", "UNKNOWN"}:
            feature_rows[feature_for(row)].append(row)
    features = []
    for name, group in feature_rows.items():
        feature = score_feature(name, group)
        estimates = [merge_tree_conflicts(git, main_sha, row["tip_sha"]) for row in group]
        feature["conflict_count"] = max(item["conflict_count"] for item in estimates)
        feature["merge_tree"] = estimates
        features.append(feature)
    features.sort(
        key=lambda item: (-(item["value"] / item["risk"]), -item["value"], item["feature"])
    )
    payload = {
        "audit_id": "NAGAR-INTEGRATION-002",
        "date_utc": AUDIT_DATE,
        "main_sha": main_sha,
        "previous_ledger_revision": PREVIOUS_LEDGER_REV,
        "previous_unique_count": len(prior_unique),
        "branch_count_excluding_main": len(branches),
        "classification_counts": dict(sorted(counts.items())),
        "old_pr_coverage": {
            "all_branch_methods": dict(sorted(all_methods.items())),
            "prior_unique_methods": dict(sorted(unique_methods.items())),
        },
        "old_pr_records": mapping["records"],
        "old_pr_branch_rows": mapping["branch_rows"],
        "duplicate_groups": mapping["duplicate_groups"],
        "branches": rows,
        "features": features,
        "historical_ci_policy": "UNVERIFIABLE_HISTORICAL",
    }
    args.out.parent.mkdir(parents=True, exist_ok=True)
    args.out.write_text(json.dumps(payload, indent=2, sort_keys=True) + "\n", encoding="utf-8")
    if args.summary:
        args.summary.parent.mkdir(parents=True, exist_ok=True)
        args.summary.write_text(
            render_summary(
                payload,
                artifact_name=args.artifact_name,
                artifact_url=args.artifact_url,
                ledger_sha256=args.ledger_sha256,
            ),
            encoding="utf-8",
        )
    print(
        json.dumps(
            {"main_sha": main_sha, "counts": payload["classification_counts"]}, sort_keys=True
        )
    )


if __name__ == "__main__":
    main()
