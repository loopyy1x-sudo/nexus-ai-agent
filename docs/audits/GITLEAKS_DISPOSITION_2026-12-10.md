# Gitleaks disposition — 2026-12-10

- Source report: [gitleaks-redacted-2026-12-10.json](gitleaks-redacted-2026-12-10.json)
- Scan: gitleaks 8.30.1 over the full mirror (2,802 commits, ~79.75 MB)
- Findings: **92**, every one from the `generic-api-key` rule
- Scope of this disposition: the 92 findings in that report, not a claim that the
  repository can never contain a secret

## Disposition summary

| Disposition | Count | Evidence class |
|---|---:|---|
| `TEST_FIXTURE` | 48 | `tests/**` values used to exercise redaction, idempotency and auth paths |
| `REDACTED_EVIDENCE` | 36 | dated `docs/audits/**` evidence files whose matched value is already redacted |
| `FALSE_POSITIVE_SOURCE_CONTEXT` | 5 | an environment-variable name, a field label, or an `idempotency_key` comparison |
| `FALSE_POSITIVE_HASH` | 2 | content digests in a dated `MANIFEST.json` |
| `AGENT_SCRATCHPAD_ABSENT` | 1 | `.openhands/memory/` working note that is gitignored and not in the tree |

## Why these are not live credentials

- **Test fixtures (48).** The matches are local constants such as
  `idempotency_key="…"`, `api_key="…"` and fixture signatures. They are asserted
  against by the same tests and never reach a network boundary. Representative
  files: `tests/unit/test_external_contracts.py`,
  `tests/unit/test_wave3_ibpc_durability.py`, `tests/unit/test_observability.py`.
- **Redacted evidence (36).** The dated `docs/audits/nagar_app_first_2026-12-05/`
  and `docs/audits/evidence/pr148-tribunal/` files already replace the matched
  value with a redaction marker; they are the evidence that a fail-closed path
  was exercised, not a credential store.
- **Source context (5).** The report's own `Match` field shows the context:
  `NEXUS_…`/`B2_…` are Pydantic `validation_alias` environment-variable names in
  `src/nexus_ai_agent/config/settings.py`; `Secret: …` is a field label in
  `src/nexus_ai_agent/creative/packs/ed25519.py`; `env1.idempotency_key == …` is
  a comparison in `src/nexus_ai_agent/creative/contracts/validation.py`; and
  `idempotencyKey=…` is a documented example in `integrations/trigger/README.md`.
- **Manifest hashes (2).** `docs/wave3d-closure-v4/MANIFEST.json` records file
  digests; the rule matched the digest text, not a credential.
- **Absent scratchpad (1).** `.openhands/memory/` is gitignored by policy and is
  not part of the tree.

## Limits and residual risk

- Three paths and five findings belong to commits that are not ancestors of the
  current `main` and are not present in this checkout; they are classified from
  the redacted match context, not by reading the raw value.
- If any of these values is later shown to be a real credential, the correct
  action is still revoke + rotate + remove it from history. This disposition does
  not authorize keeping a live secret.
- The redacted report is retained as the machine-readable evidence. It never
  contains the matched value.

**Conclusion:** the 92 findings in the 2026-12-10 report do not block merging the
audit or the merge-gate code. The repository-wide secret posture remains a
release-time concern, not a defect introduced by this PR.
