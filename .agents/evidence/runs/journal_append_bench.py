"""Measure retention-journal append cost and footprint for a fixed history size.

Usage: python journal_append_bench.py <repo_src_dir> <history_size> <output_json>

Replays identical records through ``QuarantineRetention._append_journal_record``.
Reports active-journal bytes and per-append time for the first and last 10% of
the run.  One warm-up run is executed and discarded, then three measured runs.
"""

from __future__ import annotations

import json
import shutil
import statistics
import sys
import tempfile
import time
from pathlib import Path

src, history, out = sys.argv[1], int(sys.argv[2]), Path(sys.argv[3])
sys.path.insert(0, src)

from nexus_ai_agent.execution.staging import QuarantineRetention  # noqa: E402


def one_run(workdir: Path) -> dict[str, float]:
    root = workdir / "staging_root"
    root.mkdir(parents=True)
    retention = QuarantineRetention(root)
    times: list[float] = []
    for sequence in range(history):
        record = {
            "phase": "intent" if sequence % 2 == 0 else "outcome",
            "sweep_id": f"s{sequence // 2:06d}",
            "worker": "bench",
            "sequence": sequence,
            "payload": "x" * 120,
        }
        start = time.perf_counter()
        retention._append_journal_record(record)
        times.append((time.perf_counter() - start) * 1000.0)
    journal = root / "retention_journal.jsonl"
    active_bytes = journal.stat().st_size if journal.exists() else 0
    active_lines = len(journal.read_text().splitlines()) if journal.exists() else 0
    archive = root / "retention_journal_archive"
    archive_bytes = sum(p.stat().st_size for p in archive.glob("*")) if archive.exists() else 0
    tenth = max(1, history // 10)
    return {
        "active_bytes": active_bytes,
        "active_lines": active_lines,
        "archive_bytes": archive_bytes,
        "ms_first_10pct_mean": statistics.fmean(times[:tenth]),
        "ms_last_10pct_mean": statistics.fmean(times[-tenth:]),
        "ms_total": sum(times),
    }


runs: list[dict[str, float]] = []
for index in range(4):  # index 0 = warm-up, discarded
    workdir = Path(tempfile.mkdtemp(prefix="journal-bench-"))
    try:
        result = one_run(workdir)
    finally:
        shutil.rmtree(workdir, ignore_errors=True)
    if index > 0:
        runs.append(result)

summary: dict[str, object] = {"history_size": history, "src": src, "runs": runs}
for key in ("ms_last_10pct_mean", "ms_total", "active_bytes", "active_lines"):
    values = [float(r[key]) for r in runs]
    mean = statistics.fmean(values)
    cv = (statistics.pstdev(values) / mean * 100.0) if mean else 0.0
    summary[f"{key}_mean"] = mean
    summary[f"{key}_cv_pct"] = round(cv, 2)
out.write_text(json.dumps(summary, indent=2, sort_keys=True), encoding="utf-8")
printed = {k: v for k, v in summary.items() if k.endswith(("_mean", "_cv_pct"))}
print(json.dumps(printed, indent=1))
