# منشور عالی هماهنگی چندعاملی مهندسی‌شده (Pro-Max Zero-Collision Parallel Network)

> **قانون قطعی و تخطی‌ناپذیر سیستم (100% Mandatory Compliance):**
> «این مخزن تحت نظارت و توسعه موازی چند عامل هوش مصنوعی اداره می‌شود.
> هر عامل موظف است **بدون حتی یک میلی‌متر تداخل** با حوزه‌های انحصاری سایر عامل‌ها، با بالاترین کیفیت مهندسی در سطح Anthropic و OpenAI کار خود را به صورت هوشمندانه، بدون پس‌رفت (Zero Regression) و بدون باگ به سرانجام برساند.»

---

# AGENTS.md — Multi-Agent Coordination Contract (protocol v2)

> **Product frame (read first).** NEXUS is an *application* (web/mobile) with a living core; the Telegram bot is **one channel adapter**, not the product. Zero `telegram` imports in the core is the F1 target (five legacy importers outside `bot/` are frozen, and `tests/architecture/test_import_boundaries.py` rejects only *new* ones); the canonical identity type `Principal` already exists on `main` (`src/nexus_ai_agent/application/principal.py`, channel bindings, the SQL application directory and migration `c3b7a91e2f46`), while moving the remaining Telegram-keyed call sites onto it is still F1; and a new capability must be reachable without Telegram (review-enforced until a gate exists). Details, evidence and the migration ladder: [`docs/architecture/PRODUCT_FRAME.md`](docs/architecture/PRODUCT_FRAME.md).

Several agents work on this repository **in parallel, from separate sandboxes**. The only shared
medium between sandboxes is **this git repository**, so coordination is file-based: a claim board
committed and pushed through git, backed by a zero-dependency CLI
(`scripts/agent_board.py`) whose behaviour and schema are themselves tested
(`tests/unit/test_agent_board.py`).

The single authoritative coordination board is `.agents/board.json` on `main`.
`refs/nexus/board` is deprecated and non-authoritative: the shipped CLI never
reads it, and it can never grant execution authority. Branch and worktree boards
remain required overlap evidence, not a competing canonical authority (owner
decision Option B: the tree board is the only authority, and a ref-based board can
never grant execution authority).

The board is `.agents/board.json` (**schema 2**: `protocol`, `zones`, `claims`, `deferred_log`,
`takeover_log`, `next_work`, `history`). Structure is enforced, not requested.

## 1. The five rules

1. **CLAIM BEFORE YOU CODE.** `python scripts/agent_board.py show` → `... next --branch <your-branch>`
   → `... claim <task> --branch <your-branch>`. Commit **and push the board change immediately**:
   an unpushed claim does not exist for the other sandbox. Finish → `release`; blocked → `defer`
   (the Persian note template is built into the CLI).
2. **ONE OWNER PER FILE-ZONE.** Claims carry `exclusive_paths`. Before pushing, run
   `python scripts/agent_board.py check --files <changed,files> --branch <you>`; exit `1` means a
   proven overlap with another agent's live lease — do not push that work, pick another task or
   defer. Exit `2` means a source (git/remote/worktree) was unreadable — that is **not** a pass;
   retry once it is reachable. Only exit `0` means "every consulted source was readable and disjoint".
3. **BRANCH NAME IS THE CANONICAL IDENTITY.** Letters (A/B/C/…) are convenience labels only.
   A newcomer must state its identity as *its branch*, after checking `git ls-remote origin "arena/*"`,
   the open PRs, and this board. (The rule exists because three sessions once declared "agent E".)
4. **NO MANDATORY GATES OWNER (policy 2026-10-19).** Every agent runs its own gates
   (`make lint`, `make types`, `make test`) on its own branch and records its own evidence —
   the exact command, the observed result, and the SHA it ran against. A `gates_owner: true`
   claim is **optional and advisory only**: it never blocks another agent's work, CI, or a PR
   review, and its absence never makes the referee "unverifiable". Do **not** invent or restore
   an owner to satisfy the retired rule.
5. **LEASES EXPIRE (24 h TTL).** `show`/`next`/`gc` auto-release stale leases. Renew by re-running
   `claim` (heartbeat; refreshes the clock). `gates_owner` is optional; if claimed it stays
   exclusive (at most one at a time), but it is never a global lock on the project.

## 2. Evidence rules (new in v2)

- Every claimable task carries **`acceptance_criteria`** and **`evidence_required`** — a task without
  them cannot be claimed, and `tests/unit/test_agent_board.py` fails the board if one appears.
- A PR body states: task id, zone, the acceptance criteria met, the exact commands run, and their
  observed result. "Tests pass" without a command is not evidence.
- Honest status beats optimistic status: if a capability is implemented but not reachable, say so in
  the PR body, reproduce it, and record the reproduction in the claim note (`defer`).
- Numbers in documentation must be reproducible from the tree
  (`docs/architecture/TESTING.md` §6).

## 3. Local gate reproduction (the gotchas)

```bash
python -m venv .venv && . .venv/bin/activate   # or `make dev-bootstrap`: venv + pinned numpy 1.26.4 + `-e .[dev]`
pip install -e ".[dev]"          # editable install matters: the distribution-metadata test needs it
make lint && make types && make test
```

- `make lint` is `ruff check . && ruff format --check .` (both halves; a bare `ruff check` misses formatting) and `make types` is `mypy src` — `scripts/` is not type-gated.
- **Run `make truth-check` before pushing.** `OPERATION_TRUTH.json` is a generated projection of the live sources, so adding a suite file that names a creative operation id, or editing a registered operation, invalidates it and reds `test`/`python-parity` on an already-pushed SHA. `make test` runs the same gate (`tests/architecture/test_operation_truth_gate.py`), just slower.
- `make test` can die with `OSError: [Errno 28] No space left on device` (the mutation campaigns write >15 GB into pytest's temporary root), which pytest reports as *hundreds* of phantom failures. `make test-parity` runs the identical selection one test tree per process and names any tree that did not fit.
- `make board-check` and `make version-check` are stdlib-only, take about a second, and run in CI before any install.
- With only `PYTHONPATH=src` and no install, `tests/unit/test_version_command.py::test_running_version_matches_installed_distribution` fails for lack of distribution metadata; `pip install -e . --no-deps` fixes it (`docs/architecture/TESTING.md` §5.5).
- Known CI failure modes worth reading before a large slice (mutation-anchor counts pinned in two places, the PostgreSQL checkpoint golden embedding the migration head, one `creative.failed.<code>` per locale) are collected in `.agents/skills/nexus-nagar-one-engineering/SKILL.md`.
- **Wave 9 evidence is head-bound.** Any change outside `EVIDENCE_ONLY_PATHS` invalidates the latest `docs/audits/benchmarks/wave9_real_media_slice_*.json`; run `python scripts/benchmark_wave9_real_media_slice.py` at the new code head, rebind the previous artifact's `superseded_by`, and commit the artifact as an evidence-only commit. `tests/architecture/test_wave9_benchmark_evidence.py` is the enforcing test.

## 4. Board state (schema 2 — always verify with `show`)

The board is large and moves daily (`show` reported 215 claims at `2026-12-12T23:23Z`: 92 `done`, 65
`queued`, 24 `expired`, 14 `completed_merged`, 6 `completed_released`, 4 `deferred`, plus the live
leases), so any task table pasted here is stale within weeks. Read the live state instead:

```bash
python scripts/agent_board.py show                   # claims, zones, owners, generations, leases
python scripts/agent_board.py next --branch <you>    # sequenced work, with prerequisites
```

`show`, `next` and `gc` auto-release expired leases, so even a read-only run can modify
`.agents/board.json` (it bumps `updated_at`) — revert that change when it was not meant for your PR.

Closed waves, merged PRs and the recorded incidents live in `history` inside `.agents/board.json`; the
durable narrative is `docs/architecture/` plus `docs/audits/`.

## 5. شبکهٔ وظایف بعدی (read from the board, never from this file)

`next_work` in `.agents/board.json` holds **exactly ten** entries — a count
`tests/unit/test_agent_board.py` enforces — and is re-sequenced as work lands.
`python scripts/agent_board.py next --branch <you>` prints it with zones, prerequisites and
acceptance criteria. A task list written into a document is history, not a plan: this section used to
carry one, and it was stale before the next merge.

Deferred improvements (toolchain adoption triggers) are recorded in
`protocol.deferred_improvements` so they are not forgotten.

## 6. Merge order

- Every PR targets `main`: the `merge-base-guard` CI job reds a PR whose base is any other branch.
- The aggregate check is `merge-gate (all CI gates)`; it is **pull_request-only** because
  `merge-base-guard` is, and requiring it in branch protection is an owner action (the integration
  token cannot read or write protection).
- One task per PR, landed in the order `next_work` and the claim prerequisites give. Only `done` and
  `completed_merged` satisfy a prerequisite (`SATISFIED_STATUSES` in `scripts/agent_board.py`);
  `completed_released` frees the zone but still blocks its dependents.

`src/nexus_ai_agent/bot/handlers.py` remains the highest-conflict file in the repository: any agent
touching it must coordinate explicitly in the board note before pushing. The rule for
`.agents/board.json` or `AGENTS.md` conflicts is **newest state wins, and schema 2 must still pass
`tests/unit/test_agent_board.py`**.

## 7. Documentation contract (new in v2)

- `docs/architecture/*` are **living views** — update them in the same PR as the code that invalidated
  them; `docs/audits/` and `docs/history/` are dated records, never sources of truth.
- Every document must be indexed in `docs/README.md`, every relative link must resolve, and every
  diagram fence must be balanced: `pytest -q tests/unit/test_docs_integrity.py`.
- Every boundary rule must name its enforcing test in `docs/architecture/MODULE_MAP.md` §3.
- Architecture decisions that change **system behaviour** go to `docs/DECISION_LOG.md`; decisions about
  the **documentation/board layer** go to `docs/architecture/adr/`.
