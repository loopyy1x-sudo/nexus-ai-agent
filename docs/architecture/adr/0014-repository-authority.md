---
status: accepted
date: 2026-12-12
deciders: engineering agent, branch arena/decision-authority-20261212, task-4xa-authority-decision-20261212
consulted: board task-4xz-branch-hygiene-20261212 (branch inventory), issue #14 (carried over from bot523h#236)
informed: every future agent that clones this project
---

# 0014. `loopyy1x-sudo/nexus-ai-agent` is the single repository authority, and its tree board is the only board

## Context and Problem Statement

Two public repositories hold the same history: `bot523h/nexus-ai-agent` (created 2026-05-25) and
`loopyy1x-sudo/nexus-ai-agent` (created 2026-12-06T19:05:23Z). Only one has moved since. Nothing in
the tree said which one an agent must read, what happens to the other, or how to tell them apart, so a
session could claim work, read evidence, or open a pull request against the frozen copy and never know
it. The same ambiguity existed one level down for the coordination board: `bot523h#236` (carried here
as #14) recorded a `refs/nexus/board` git ref that self-declared authority while the shipped CLI only
ever read `.agents/board.json`.

## Decision Drivers

- One source of truth for code, evidence and coordination; two authorities produce divergent mainlines.
- No work may be stranded: issues and pull requests opened in the old repository must remain findable.
- A future agent must be able to *prove* which repository it is in, from the repository itself.
- The coordination board is the only shared medium between sandboxes, so its authority cannot be a ref
  that no tool reads.

## Considered Options

1. Keep both repositories live and reconcile them by periodic merges.
2. Freeze `bot523h/nexus-ai-agent` as a read-only archive and declare `loopyy1x-sudo/nexus-ai-agent`
   the single authority.
3. Delete `bot523h/nexus-ai-agent`.

## Decision Outcome

Chosen option: **2 — freeze the old repository as a read-only archive and declare
`loopyy1x-sudo/nexus-ai-agent` the single authority**, because it is the only option that keeps one
mainline while preserving every artifact a stranded issue or pull request refers to.

The direction of the move is not an assumption; it is measured:

```
gh api repos/loopyy1x-sudo/nexus-ai-agent/compare/b65e57af933482e5bc64f50d2824e8f8d0ebd718...main \
  --jq '{status,ahead_by,behind_by}'
{"status":"ahead","ahead_by":94,"behind_by":0}
```

`b65e57af` is the `main` tip of `bot523h/nexus-ai-agent` (committer date `2026-12-06T00:16:38Z`). The
result says it is an **ancestor** of this repository's `main`, which is 94 commits ahead of it and
**zero** commits behind: no commit exists only in the old mainline. The old repository's last push is
`2026-12-06T08:47:08Z`; this repository's is `2026-12-13T00:01:06Z`.

### Consequences

- (+) One mainline. A branch, an issue or a decision has exactly one home, and the board's claims are
  meaningful because every sandbox pushes to the same repository.
- (+) Stranded work stays reachable: the old repository is not deleted, so every issue number and pull
  request a document cites can still be read.
- (−) The old repository still accepts pushes at the GitHub level until the owner archives it; the
  freeze is a policy enforced by review, not by a permission bit.
- (~) PR and issue numbers restart here: this repository's pull-request count is still in the low
  two digits, while the archive reached #390. A bare `#390` in a document therefore means *the
  archive*, and must be written as `bot523h/nexus-ai-agent#390`.

### What happens to the old repository

- **Read-only archive.** No merges, no new branches, no board edits. Its `main` stays at `b65e57af`.
- **Archiving is an owner action** (`Settings → Archive this repository`); this decision records the
  intent and the evidence, it does not perform the GitHub-side change.
- **Stranded items were carried over with their evidence, not re-filed as rumours:**

  | Old item | Here | Verdict |
  |---|---|---|
  | `bot523h#239` test flakiness | #12 | open — the L4 certification half is fixed by PR #13; the remaining timing-based tests are not |
  | `bot523h#236` single board authority | #14 | closed by this record |
  | `bot523h#85` nightly backup failing | #15 | closed with run 48933097565 (`maintenance_backup_ok … verified=True`) |
  | `bot523h#387` engine/bot hardening | #17 | draft carry-over, 94 commits behind, needs a rebase |
  | `bot523h#390` foundation census + vision packs | #16 | draft carry-over, 94 commits behind, needs a rebase |

- **The board authority is the tree.** `.agents/board.json` (schema 2) is the only coordination board:
  `scripts/agent_board.py` reads it and nothing else, `tests/unit/test_agent_board.py` enforces its
  shape, and `git ls-remote origin 'refs/nexus/*'` returns nothing here. A ref-based board can never
  grant execution authority.

### How a future agent tells the two apart

Run any one of these; the first two are decisive.

1. `git config --get remote.origin.url` — the owner must be `loopyy1x-sudo`. `bot523h` is the archive.
2. `gh api repos/<owner>/<repo>/compare/b65e57af933482e5bc64f50d2824e8f8d0ebd718...main --jq .status`
   — `ahead` means you are in the authority; `behind` or `diverged` means you are not.
3. `gh pr list --state all --limit 100 | wc -l` — a low two-digit number here, versus 390 in the
   archive. A reference such as `#236` or `#390` in a document is an archive number.
4. `git log -1 --format=%cI origin/main` — `2026-12-12` or later here; `2026-12-06` in the archive.
5. `.agents/board.json` — live claims with `claimed_at` inside the 24 h TTL here; a static
   2026-12-06 board in the archive.

## Confirmation

- `pytest -q tests/unit/test_docs_integrity.py` fails if this record is missing from the ADR index, so
  the decision cannot silently disappear.
- The direction proof is one command and is re-runnable at any time (see the compare call above); it is
  also recorded in `docs/audits/branch-inventory-2026-12-12.json`.
- Review step: a pull request that treats `bot523h/nexus-ai-agent` as the place to merge, or that cites
  an archive issue number without the `bot523h/` prefix, is rejected under `AGENTS.md` §1 rule 3
  (the branch, not a letter, is the canonical identity, and the identity is bound to one repository).

## Pros and Cons of the Options

### 1. Keep both live and merge periodically

- (+) Nothing has to be archived.
- (−) Two mainlines with the same history diverge by construction; every merge is a conflict surface,
  and a claim on the board means two different things depending on which repository the reader used.

### 2. Freeze the old repository, authority here (chosen)

- (+) One mainline, one board, one place to claim and push.
- (+) The archive preserves the evidence trail for the numbers already cited in documents.
- (−) Requires a policy statement (this record) because GitHub permissions are not changed by it.

### 3. Delete the old repository

- (+) No ambiguity at all.
- (−) Destroys the issues, pull requests and check runs that documents cite as evidence, which is
  exactly the failure mode the evidence contract exists to prevent.

## More Information

- `AGENTS.md` §1 rules 2–3 (one owner per file-zone; the branch is the canonical identity) and §6
  (merge order) assume a single repository; this record makes that assumption explicit.
- `docs/audits/branch-inventory-2026-12-12.json` — the classified inventory of all 345 branches in
  this repository, including the two carried-over branches.
- `bot523h#236` → #14: the `refs/nexus/board` question, settled here in favour of the tree board.
- `docs/architecture/adr/0004-board-schema-2.md` — the board schema this record relies on.
