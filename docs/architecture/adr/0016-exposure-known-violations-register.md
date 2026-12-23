---
status: accepted
date: 2026-12-21
deciders: engineering agent, mission NAGAR-OPENHANDS-CONT4, local branch only (no PR yet)
consulted: OPERATION_TRUTH.json (generated), tests/architecture/test_exposure_matches_truth.py
informed: every agent that touches exposure, the perception pack, or the Arena remediation mission
---

# 0016. The exposure known-violations register is a shrink-only record, not a second authority

## Context and Problem Statement

The invariant "UI cannot lie" says an operation may be advertised only when it is verified.
On `main` three `audio.*` perception operations are advertised while their artifact stage is not
`COMPLETE` and no proof exists. The gate that enforces the invariant therefore cannot start green
unless it knows about them.

Recording them inside the gate module (`KNOWN_TRUTH_VIOLATIONS` in the test) looked harmless but had
two costs. First, the truth generator scans `tests/**/*.py` for operation ids, so naming an operation
in a test rewrites the generated `OPERATION_TRUTH.json` — a file an active board claim owns, and a
generated file nobody may hand-edit. Second, a dict of id → free-text reason cannot carry an owner or
a disposition, so a reader could not tell a tolerated pre-existing leak from a newly granted one.

## Decision

The register moves to `tests/architecture/exposure_known_violations.json` (data, not code) and:

1. **grants nothing.** It has no power to expose, verify, activate or excuse anything new; the gate
   fails on any operation that is exposed and unverified unless it is listed here.
2. **is shrink-only.** An entry that stops being a violation fails the suite, and an entry naming an
   unknown operation fails it, so the list can only get shorter.
3. **carries `disposition`, `owner` and `reason` per entry**, plus `not_a_second_authority: true` and
   `real_fix_owner` at the top level, so every entry routes to the mission that must fix it.
4. **is not the fix.** The real fix for `audio.remove_noise` (artifact `PARTIAL`, D2 blocker) is the
   Arena remediation mission producing a `PROVEN` artifact; this register only keeps the gate honest
   until then.

## Consequences

- Good: the generated truth file is untouched by test-only changes, so a test can name an operation
  without colliding with the claim that owns `OPERATION_TRUTH.json`.
- Good: a new leak is a red suite, demonstrated by a negative control (adding `caption.transcribe`
  fails `test_known_truth_violations_are_still_real_and_may_only_shrink`; removing it goes green).
- Bad: two files must agree (the register and the truth projection); the shrink-only test is what
  keeps them agreeing, and it runs in `make test`.
- Neutral: the register is data, so a reviewer reads a diff of JSON, not of Python.

## Confirmation

`pytest -q tests/architecture/test_exposure_matches_truth.py` — six tests, including
`test_the_register_is_not_a_second_authority` and the shrink-only test. Negative control recorded in
`deliverables/T4_NEGATIVE_CONTROL.log`.
