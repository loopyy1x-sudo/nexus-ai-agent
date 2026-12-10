# Branch ledger summary — 2026-12-10

- Audit: `NAGAR-INTEGRATION-002`; main: `4c7980cf59287a5168fd2cbe28f74be875b9f058`.
- Full machine ledger: `branch_ledger_2026-12-10.json` in Actions artifact `nexus-nagar-backup-48447335362`.
- Full ledger SHA-256: `dbf5cda0ab1a81aebc2db7875c3992ec857d2c87e0fb987fb39eb7fa0225d2f6`.
- Artifact URL: `https://github.com/loopyy1x-sudo/nexus-ai-agent/actions/runs/48447335362`.
- The Actions-generated ledger is canonical. It was produced before artifact metadata was made summary-only; local regeneration with the corrected generator can differ at the byte level. The hash above comes from independent verification of the downloaded artifact bytes.
- In the corrected generator, artifact metadata values are summary-only and are not embedded in the machine ledger, so `--ledger-sha256` cannot become self-referential.
- The prior 20,802-line JSON and 663-line Markdown ledgers are preserved in the same 90-day artifact and removed from the working tree without history rewrite.

## Method

For each of the 166 previously `UNIQUE_UNMERGED` branches, the audit used `git merge-base main B..B` own diffs, never a union of all commit files. Every changed file was compared with current main by exact bytes, at least 90% normalized non-blank line match, or Python AST top-level names/signatures. Missing paths were also checked for exact/normalized content elsewhere in main. Old PR matches use merge subjects first, then stable patch-id, touched-file tree-diff equality, and conservative subject/author/date proximity.

Historical CI remains `UNVERIFIABLE_HISTORICAL`; no stale-base green run is merge evidence. All rows cite the main SHA, tip SHA, merge-base, and commands in the machine ledger.

## Counts

| Classification | Count |
|---|---:|
| MERGED_VIA_OLD_PR | 3 |
| MERGED_CONTENT_EQUIVALENT | 8 |
| SUPERSEDED | 0 |
| NOISE | 18 |
| EXPERIMENTAL | 0 |
| DUPLICATE_OF | 1 |
| UNIQUE_VALUABLE | 136 |
| UNKNOWN | 0 |

## Old#N coverage

Parsed old-PR records: **186** (130 merge, 56 squash).

| Match method | All branches | Prior unique subset |
|---|---:|---:|
| MERGE_SUBJECT | 77 | 3 |
| PATCH_ID | 0 | 0 |
| TREE_DIFF_EQUALITY | 17 | 9 |
| SUBJECT_AUTHOR_DATE_PROXIMITY | 1 | 1 |
| UNMAPPED | 242 | 153 |

## Duplicate-tip canonical choices

| Tip | Canonical | Other refs |
|---|---|---|
| `6322f92efe77` | `arena/0d83aeb9-nexus-ai-agent` | `arena/98256240-nexus-ai-agent` \| `arena/fd837e50-nexus-ai-agent` |
| `1795327bbd92` | `arena/571c132e-nexus-ai-agent` | `arena/veritas-neuro-physical-cinema` |
| `e9c58a3083d3` | `arena/c0f0bd81-nexus-ai-agent` | `arena/c472c71a-nexus-ai-agent` |
| `acaeb61a26c9` | `arena/m11-final-evidence` | `arena/m11-live-truth` |
| `3f09aba7deda` | `overnight/nagar-20261004` | `sync/nagar-gatec-20261005` |

## Feature groups and proposed order

| Order | Feature | Value | Risk | Ratio | Conflicts | Tests | Recommendation |
|---:|---|---:|---:|---:|---:|---|---|
| 1 | claim-lease/inbox | 5 | 4 | 1.25 | 12 | Y | PORT_AFTER_GATES |
| 2 | execution-core-v1 (old#241) | 5 | 4 | 1.25 | 20 | Y | PORT_AFTER_GATES |
| 3 | observability M0 | 5 | 4 | 1.25 | 12 | Y | PORT_AFTER_GATES |
| 4 | omni-recovery (old#316) | 5 | 4 | 1.25 | 2 | N | PORT_AFTER_GATES |
| 5 | access guard | 4 | 4 | 1.00 | 30 | Y | PORT_AFTER_GATES |
| 6 | collision governance | 4 | 4 | 1.00 | 18 | Y | PORT_AFTER_GATES |
| 7 | creative integration | 4 | 4 | 1.00 | 85 | Y | PORT_AFTER_GATES |
| 8 | debt-watchdog (old#296) | 4 | 4 | 1.00 | 0 | N | PORT_AFTER_GATES |
| 9 | portrait/scene packs + OTIO | 4 | 4 | 1.00 | 45 | Y | PORT_AFTER_GATES |
| 10 | reachability | 4 | 4 | 1.00 | 22 | Y | PORT_AFTER_GATES |
| 11 | stateful scale-zero PG | 4 | 4 | 1.00 | 51 | Y | PORT_AFTER_GATES |
| 12 | creative runtime/packs | 3 | 3 | 1.00 | 169 | Y | PORT_AFTER_GATES |
| 13 | maintenance/resilience | 3 | 3 | 1.00 | 9 | Y | PORT_AFTER_GATES |
| 14 | observability | 3 | 3 | 1.00 | 175 | Y | PORT_AFTER_GATES |
| 15 | other substantive | 3 | 3 | 1.00 | 45 | Y | PORT_AFTER_GATES |
| 16 | docs/contracts | 2 | 2 | 1.00 | 2 | N | PORT_AFTER_GATES |
| 17 | tests only | 2 | 2 | 1.00 | 0 | Y | PORT_AFTER_GATES |
| 18 | execution/job lifecycle | 4 | 5 | 0.80 | 16 | Y | REVIEW_FIRST |
| 19 | security/access | 4 | 5 | 0.80 | 231 | Y | REVIEW_FIRST |
| 20 | stateful/storage | 4 | 5 | 0.80 | 82 | Y | REVIEW_FIRST |

## Branch rows

| Branch | Tip | Merge-base | Ahead/behind | Own diff | Class | old#N | Evidence |
|---|---|---|---:|---|---|---:|---|
| `arena/01a0181931-collision-governance` | `e2a461447255` | `e5b326b2eaf6` | 9/1771 | 9 files changed, 1554 insertions(+), 10 deletions(-) | UNIQUE_VALUABLE | — | `4c7980cf59287a5168fd2cbe28f74be875b9f058:tests/unit/test_agent_board.py` |
| `arena/01a0181931-parity-guard-fix` | `1c6bcb4dcad9` | `e5b326b2eaf6` | 2/1771 | 2 files changed, 94 insertions(+), 17 deletions(-) | MERGED_CONTENT_EQUIVALENT | — | `4c7980cf59287a5168fd2cbe28f74be875b9f058:tests/unit/test_ci_extras_parity.py` |
| `arena/01a0181931-rendering-lane-boundary` | `ab199feb373f` | `e5b326b2eaf6` | 1/1771 | 2 files changed, 121 insertions(+), 10 deletions(-) | MERGED_CONTENT_EQUIVALENT | — | `4c7980cf59287a5168fd2cbe28f74be875b9f058:tests/architecture/test_rendering_lane_boundary.py` |
| `arena/01a0c3aa-nexus-ai-agent` | `994293971383` | `48f280c5a1f1` | 15/1702 | 40 files changed, 2353 insertions(+), 158 deletions(-) | UNIQUE_VALUABLE | — | `4c7980cf59287a5168fd2cbe28f74be875b9f058:scripts/extras_matrix.py` |
| `arena/01a0c625-nexus-ai-agent` | `f5b253a63820` | `b422512911fd` | 1/1937 | 2 files changed, 601 insertions(+), 1 deletion(-) | UNIQUE_VALUABLE | — | `.agents/board.json` |
| `arena/01a0cb3f-nexus-ai-agent` | `02ce194db3f2` | `192b227ae3d8` | 4/1887 | 16 files changed, 3218 insertions(+), 282 deletions(-) | UNIQUE_VALUABLE | — | `.agents/board.json` |
| `arena/01a0cb4d-nexus-ai-agent` | `666a4277680f` | `192b227ae3d8` | 1/1887 | 12 files changed, 2439 insertions(+) | UNIQUE_VALUABLE | — | `RESEARCH_EXECUTIVE_SUMMARY.md` |
| `arena/01a0ccab-nexus-ai-agent` | `68f777f7585a` | `a997aab5c026` | 1/1879 | 1 file changed, 5 insertions(+), 5 deletions(-) | NOISE | — | `.agents/board.json` |
| `arena/01a0cf27-nexus-ai-agent` | `3aee275e648f` | `a997aab5c026` | 1/1879 | 1 file changed, 36 insertions(+), 1 deletion(-) | NOISE | — | `.agents/board.json` |
| `arena/01a0cf29-nexus-ai-agent` | `37d70149f8de` | `a997aab5c026` | 3/1879 | 18 files changed, 3475 insertions(+), 5 deletions(-) | UNIQUE_VALUABLE | — | `.agents/board.json` |
| `arena/01a0cf30-nexus-ai-agent` | `2f591618e13b` | `a997aab5c026` | 2/1879 | 14 files changed, 2375 insertions(+), 9 deletions(-) | UNIQUE_VALUABLE | — | `4c7980cf59287a5168fd2cbe28f74be875b9f058:src/nexus_ai_agent/adapters/in_process_job_queue.py` |
| `arena/01a0cf4c-nexus-ai-agent` | `bb06da1cb304` | `a997aab5c026` | 2/1879 | 12 files changed, 331 insertions(+), 27 deletions(-) | UNIQUE_VALUABLE | — | `4c7980cf59287a5168fd2cbe28f74be875b9f058:src/nexus_ai_agent/bot/access_guard.py` |
| `arena/01a0cf50-nexus-ai-agent` | `efea9bae3ebd` | `a997aab5c026` | 6/1879 | 29 files changed, 5837 insertions(+), 19 deletions(-) | UNIQUE_VALUABLE | — | `.agents/board.json` |
| `arena/01a0cf98-nexus-ai-agent` | `3e376bea067f` | `a997aab5c026` | 1/1879 | 35 files changed, 3710 insertions(+), 40 deletions(-) | UNIQUE_VALUABLE | — | `4c7980cf59287a5168fd2cbe28f74be875b9f058:src/nexus_ai_agent/config/settings.py` |
| `arena/01a0d244-nexus-ai-agent` | `cb2bad553e76` | `2cf221373284` | 9/1870 | 27 files changed, 5595 insertions(+), 142 deletions(-) | UNIQUE_VALUABLE | — | `4c7980cf59287a5168fd2cbe28f74be875b9f058:docs/NAGAR_70_OPERATIONS_TDD.md` |
| `arena/01a0d2a2-nexus-ai-agent` | `ab564d7cc717` | `85c502edf2e7` | 24/1323 | 38 files changed, 8329 insertions(+), 209 deletions(-) | UNIQUE_VALUABLE | — | `4c7980cf59287a5168fd2cbe28f74be875b9f058:docs/NAGAR_70_OPERATIONS_TDD.md` |
| `arena/01a0d2d6-nexus-ai-agent` | `db18cf66f32f` | `2cf221373284` | 3/1870 | 37 files changed, 4342 insertions(+), 286 deletions(-) | UNIQUE_VALUABLE | — | `4c7980cf59287a5168fd2cbe28f74be875b9f058:src/nexus_ai_agent/worker.py` |
| `arena/01a0d2e0-nexus-ai-agent` | `9c3a34f107b4` | `035a896dd2ed` | 11/1861 | 71 files changed, 22675 insertions(+), 2692 deletions(-) | UNIQUE_VALUABLE | — | `4c7980cf59287a5168fd2cbe28f74be875b9f058:docs/NAGAR_70_OPERATIONS_TDD.md` |
| `arena/01a0d317-nexus-ai-agent` | `fa43fa16651b` | `035a896dd2ed` | 1/1861 | 1 file changed, 114 insertions(+), 36 deletions(-) | NOISE | — | `.agents/board.json` |
| `arena/01a0d365-nexus-ai-agent` | `f5e54761a630` | `035a896dd2ed` | 2/1861 | 17 files changed, 928 insertions(+), 19 deletions(-) | UNIQUE_VALUABLE | — | `4c7980cf59287a5168fd2cbe28f74be875b9f058:src/nexus_ai_agent/creative/rendering/compiler.py` |
| `arena/01a0d37d-nexus-ai-agent` | `eef827641b06` | `035a896dd2ed` | 1/1861 | 34 files changed, 1961 insertions(+), 266 deletions(-) | UNIQUE_VALUABLE | — | `4c7980cf59287a5168fd2cbe28f74be875b9f058:src/nexus_ai_agent/adapters/in_process_job_queue.py` |
| `arena/01a0d3a8-nexus-ai-agent` | `0c49b5b23679` | `035a896dd2ed` | 3/1861 | 24 files changed, 7250 insertions(+), 4 deletions(-) | UNIQUE_VALUABLE | — | `4c7980cf59287a5168fd2cbe28f74be875b9f058:tests/unit/test_docs_integrity.py` |
| `arena/01a0d3af-nexus-ai-agent` | `749807486709` | `035a896dd2ed` | 18/1861 | 99 files changed, 24028 insertions(+), 503 deletions(-) | UNIQUE_VALUABLE | — | `4c7980cf59287a5168fd2cbe28f74be875b9f058:docs/NAGAR_70_OPERATIONS_TDD.md` |
| `arena/01a0d458-nexus-ai-agent` | `38e605f157cc` | `035a896dd2ed` | 21/1861 | 122 files changed, 26606 insertions(+), 595 deletions(-) | UNIQUE_VALUABLE | — | `4c7980cf59287a5168fd2cbe28f74be875b9f058:docs/NAGAR_70_OPERATIONS_TDD.md` |
| `arena/01a0d467-nexus-ai-agent` | `1a35ec069745` | `035a896dd2ed` | 5/1861 | 20 files changed, 7755 insertions(+), 2 deletions(-) | UNIQUE_VALUABLE | — | `.agents/board.json` |
| `arena/01a0d547-nexus-ai-agent` | `8233aa398206` | `566207c6c4fa` | 1/1852 | 1 file changed, 224 insertions(+) | UNIQUE_VALUABLE | — | `AUDIT-TASK-183-PR77.md` |
| `arena/01a0d567-nexus-ai-agent` | `4f1da989e58e` | `16daebcede5f` | 5/1843 | 41 files changed, 9753 insertions(+), 141 deletions(-) | UNIQUE_VALUABLE | — | `4c7980cf59287a5168fd2cbe28f74be875b9f058:docs/audits/CROSS_PR_TRUTH_2026-09-24.md` |
| `arena/01a0d5a8-nexus-ai-agent` | `b2fdba20411f` | `16daebcede5f` | 1/1850 | 1 file changed, 22 insertions(+), 7 deletions(-) | NOISE | — | `.agents/board.json` |
| `arena/01a0d6df-nexus-ai-agent` | `ebba68da6cf8` | `52ab7e8fcf00` | 1/1829 | 2 files changed, 10 insertions(+), 50 deletions(-) | UNIQUE_VALUABLE | — | `.agents/board.json` |
| `arena/01a0d703-nexus-ai-agent` | `ddb37f20aa9c` | `16daebcede5f` | 1/1850 | 1 file changed, 44 insertions(+), 1 deletion(-) | NOISE | — | `.agents/board.json` |
| `arena/01a0d7e3-nexus-ai-agent` | `603c0aa05e3e` | `cf8b7f665d8d` | 8/1554 | 6 files changed, 1557 insertions(+), 1 deletion(-) | UNIQUE_VALUABLE | — | `NAGAR_AGENT_03_FINAL_2026-09-25.md` |
| `arena/01a0d8d1-nexus-ai-agent` | `6335125c9888` | `cf8b7f665d8d` | 9/1554 | 43 files changed, 3472 insertions(+), 2 deletions(-) | UNIQUE_VALUABLE | — | `4c7980cf59287a5168fd2cbe28f74be875b9f058:tests/unit/test_version_lockstep.py` |
| `arena/01a0d9ef-nexus-ai-agent` | `824f00ced7ed` | `2351f099e2f7` | 1/1821 | 1 file changed, 10 insertions(+), 4 deletions(-) | NOISE | — | `.agents/board.json` |
| `arena/01a0d9f4-nexus-ai-agent` | `60fe9688d88a` | `2351f099e2f7` | 5/1821 | 10 files changed, 1425 insertions(+), 79 deletions(-) | UNIQUE_VALUABLE | — | `.agents/board.json` |
| `arena/01a0da12-nexus-ai-agent` | `0199e58fce93` | `2351f099e2f7` | 2/1821 | 4 files changed, 1066 insertions(+), 78 deletions(-) | UNIQUE_VALUABLE | — | `4c7980cf59287a5168fd2cbe28f74be875b9f058:src/nexus_ai_agent/bot/handlers.py` |
| `arena/01a0da13-nexus-ai-agent` | `40c116331436` | `d52a2434150d` | 11/1093 | 4 files changed, 143 insertions(+), 2 deletions(-) | UNIQUE_VALUABLE | — | `.dockerignore` |
| `arena/01a0da15-nexus-ai-agent` | `89e04c6a2411` | `2351f099e2f7` | 9/1821 | 15 files changed, 2422 insertions(+), 8 deletions(-) | UNIQUE_VALUABLE | — | `.agents/board.json` |
| `arena/01a0da2c-nexus-ai-agent` | `4ec86a79e218` | `2351f099e2f7` | 2/1821 | 10 files changed, 3121 insertions(+), 17 deletions(-) | UNIQUE_VALUABLE | — | `.agents/board.json` |
| `arena/01a0da2d-nexus-ai-agent` | `2683d6d8f4da` | `2351f099e2f7` | 2/1821 | 4 files changed, 135 insertions(+), 1 deletion(-) | UNIQUE_VALUABLE | — | `4c7980cf59287a5168fd2cbe28f74be875b9f058:src/nexus_ai_agent/creative/packs/registry.py` |
| `arena/01a0da56-nexus-ai-agent` | `e2d9ab853d57` | `2ed4495e657e` | 6/1814 | 23 files changed, 11036 insertions(+), 9 deletions(-) | UNIQUE_VALUABLE | — | `4c7980cf59287a5168fd2cbe28f74be875b9f058:OPERATION_TRUTH_AUDIT_2026-09-25.md` |
| `arena/01a0da5a-nexus-ai-agent` | `5e5a0fd7b7eb` | `2351f099e2f7` | 7/1821 | 10 files changed, 1714 insertions(+), 11 deletions(-) | UNIQUE_VALUABLE | — | `4c7980cf59287a5168fd2cbe28f74be875b9f058:src/nexus_ai_agent/creative/packs/registry.py` |
| `arena/01a0da61-nexus-ai-agent` | `e405e07d57c8` | `2351f099e2f7` | 1/1821 | 1 file changed, 470 insertions(+) | UNIQUE_VALUABLE | — | `FORENSIC_REPORT_task122.md` |
| `arena/01a0da85-nexus-ai-agent` | `2f0df4f11ead` | `2351f099e2f7` | 4/1821 | 7 files changed, 1677 insertions(+), 80 deletions(-) | UNIQUE_VALUABLE | — | `4c7980cf59287a5168fd2cbe28f74be875b9f058:src/nexus_ai_agent/bot/handlers.py` |
| `arena/01a0dc0c-nexus-ai-agent` | `07106c29f8ff` | `2351f099e2f7` | 3/1821 | 4 files changed, 1269 insertions(+), 10 deletions(-) | UNIQUE_VALUABLE | — | `.agents/board.json` |
| `arena/01a0df78-nexus-ai-agent` | `9a862e26adea` | `6122c9bfa99d` | 1/1707 | 34 files changed, 3191 insertions(+), 212 deletions(-) | UNIQUE_VALUABLE | — | `4c7980cf59287a5168fd2cbe28f74be875b9f058:src/nexus_ai_agent/agents/store/agent_manager.py` |
| `arena/01a0df86-nexus-ai-agent` | `3307d3978f5c` | `9145c5f287e1` | 4/1237 | 17 files changed, 997 insertions(+), 1 deletion(-) | UNIQUE_VALUABLE | — | `4c7980cf59287a5168fd2cbe28f74be875b9f058:src/nexus_ai_agent/creative/packs/runtime.py` |
| `arena/01a0e1cb-nexus-ai-agent` | `5e9f640bbfac` | `6624a133329a` | 6/1817 | 33 files changed, 2619 insertions(+), 95 deletions(-) | UNIQUE_VALUABLE | — | `4c7980cf59287a5168fd2cbe28f74be875b9f058:src/nexus_ai_agent/creative/packs/delivery/operations.py` |
| `arena/01a0e28b-nexus-ai-agent` | `80013e3225c3` | `e6b06e04d1e5` | 2/1813 | 23 files changed, 2690 insertions(+), 74 deletions(-) | UNIQUE_VALUABLE | — | `4c7980cf59287a5168fd2cbe28f74be875b9f058:docs/architecture/OVERVIEW.md` |
| `arena/01a0e356-nexus-ai-agent` | `326f72f5bb3c` | `cd79bfe3b8e4` | 3/1773 | 16 files changed, 1524 insertions(+), 74 deletions(-) | UNIQUE_VALUABLE | — | `4c7980cf59287a5168fd2cbe28f74be875b9f058:scripts/llm_queue_mutations.py` |
| `arena/01a0e432-nexus-ai-agent` | `adc86cdf20fb` | `e5b326b2eaf6` | 3/1771 | 14 files changed, 1737 insertions(+), 76 deletions(-) | UNIQUE_VALUABLE | — | `4c7980cf59287a5168fd2cbe28f74be875b9f058:src/nexus_ai_agent/agents/store/agent_manager.py` |
| `arena/01a0e442-nexus-ai-agent` | `6a867a77ca7e` | `e5b326b2eaf6` | 8/1771 | 14 files changed, 2003 insertions(+), 78 deletions(-) | UNIQUE_VALUABLE | — | `4c7980cf59287a5168fd2cbe28f74be875b9f058:src/nexus_ai_agent/agents/store/agent_manager.py` |
| `arena/01a0e490-nexus-ai-agent` | `57bde58e86af` | `e5b326b2eaf6` | 3/1771 | 3 files changed, 1259 insertions(+), 59 deletions(-) | UNIQUE_VALUABLE | — | `.agents/board.json` |
| `arena/01a0e4f5-nexus-ai-agent` | `f198734859e3` | `6122c9bfa99d` | 5/1707 | 14 files changed, 1320 insertions(+), 121 deletions(-) | UNIQUE_VALUABLE | — | `4c7980cf59287a5168fd2cbe28f74be875b9f058:src/nexus_ai_agent/agents/store/agent_manager.py` |
| `arena/01a0e4f6-nexus-ai-agent` | `9e795318fa76` | `e5b326b2eaf6` | 6/1771 | 43 files changed, 20609 insertions(+), 281 deletions(-) | UNIQUE_VALUABLE | — | `4c7980cf59287a5168fd2cbe28f74be875b9f058:docs/architecture/LLM_PROVIDERS.md` |
| `arena/01a0e500-nexus-ai-agent` | `f10c8c5edb43` | `e5b326b2eaf6` | 10/1771 | 1 file changed, 148 insertions(+), 23 deletions(-) | NOISE | — | `.agents/board.json` |
| `arena/01a0e6ca-nexus-ai-agent` | `406c6a045307` | `e5b326b2eaf6` | 1/1771 | 19 files changed, 2550 insertions(+), 207 deletions(-) | UNIQUE_VALUABLE | — | `4c7980cf59287a5168fd2cbe28f74be875b9f058:src/nexus_ai_agent/bot/feature_handlers.py` |
| `arena/01a0e742-nexus-ai-agent` | `4a4b30c2d1c4` | `e5b326b2eaf6` | 30/1771 | 41 files changed, 5245 insertions(+), 193 deletions(-) | UNIQUE_VALUABLE | — | `4c7980cf59287a5168fd2cbe28f74be875b9f058:src/nexus_ai_agent/bot/handlers.py` |
| `arena/01a0e907-nexus-ai-agent` | `e78e8c41fe4a` | `e5b326b2eaf6` | 5/1771 | 20 files changed, 4314 insertions(+), 73 deletions(-) | UNIQUE_VALUABLE | — | `4c7980cf59287a5168fd2cbe28f74be875b9f058:scripts/shell_sandbox_mutations.py` |
| `arena/01a0e9a1-nexus-ai-agent` | `b4a5965320b2` | `e5b326b2eaf6` | 2/1771 | 20 files changed, 4658 insertions(+), 733 deletions(-) | UNIQUE_VALUABLE | — | `4c7980cf59287a5168fd2cbe28f74be875b9f058:src/nexus_ai_agent/agents/base.py` |
| `arena/01a0eade-nexus-ai-agent` | `8b8ba31d44aa` | `cf8b7f665d8d` | 17/1554 | 11 files changed, 3464 insertions(+), 5 deletions(-) | UNIQUE_VALUABLE | — | `4c7980cf59287a5168fd2cbe28f74be875b9f058:src/nexus_ai_agent/orchestration/graph.py` |
| `arena/01a0eeac-nexus-ai-agent` | `b5447b3e1674` | `e5b326b2eaf6` | 1/1771 | 1 file changed, 70 insertions(+), 10 deletions(-) | NOISE | — | `.agents/board.json` |
| `arena/01a0f902-nexus-ai-agent` | `44cadfaaf554` | `e5b326b2eaf6` | 5/1771 | 5 files changed, 226 insertions(+), 54 deletions(-) | MERGED_CONTENT_EQUIVALENT | — | `4c7980cf59287a5168fd2cbe28f74be875b9f058:docs/architecture/DATA_LIFECYCLE.md` |
| `arena/01a0fc3b-nexus-ai-agent` | `1b992acc318d` | `e5b326b2eaf6` | 3/1771 | 16 files changed, 2168 insertions(+), 17 deletions(-) | UNIQUE_VALUABLE | — | `4c7980cf59287a5168fd2cbe28f74be875b9f058:scripts/temporal_mutations.py` |
| `arena/01a0fe18-nexus-ai-agent` | `5dbe96e111c8` | `e5b326b2eaf6` | 10/1771 | 51 files changed, 2322 insertions(+), 467 deletions(-) | UNIQUE_VALUABLE | — | `4c7980cf59287a5168fd2cbe28f74be875b9f058:docs/architecture/adr/0005-canonical-command-capability-contract.md` |
| `arena/01a0mission-repair` | `4737b33197a3` | `cf8b7f665d8d` | 5/1554 | 4 files changed, 184 insertions(+), 20 deletions(-) | UNIQUE_VALUABLE | — | `4c7980cf59287a5168fd2cbe28f74be875b9f058:src/nexus_ai_agent/creative/packs/delivery/signing.py` |
| `arena/01a10329-nexus-ai-agent` | `79b00414b95f` | `e5b326b2eaf6` | 15/1771 | 100 files changed, 5153 insertions(+), 470 deletions(-) | UNIQUE_VALUABLE | — | `4c7980cf59287a5168fd2cbe28f74be875b9f058:docs/architecture/adr/0005-canonical-command-capability-contract.md` |
| `arena/01a103a6-nexus-ai-agent` | `63605790eb67` | `e5b326b2eaf6` | 19/1771 | 164 files changed, 33640 insertions(+), 619 deletions(-) | UNIQUE_VALUABLE | — | `4c7980cf59287a5168fd2cbe28f74be875b9f058:docs/architecture/CREATIVE_DIRECTION.md` |
| `arena/01a10528-nexus-ai-agent` | `5f84be4dd22f` | `e5b326b2eaf6` | 2/1771 | 29 files changed, 6807 insertions(+), 76 deletions(-) | UNIQUE_VALUABLE | — | `4c7980cf59287a5168fd2cbe28f74be875b9f058:src/nexus_ai_agent/cli.py` |
| `arena/01a1052c-nexus-ai-agent` | `fdbadf519c6c` | `e5b326b2eaf6` | 4/1771 | 15 files changed, 8086 insertions(+), 10 deletions(-) | UNIQUE_VALUABLE | — | `.agents/board.json` |
| `arena/01a1087f-nexus-ai-agent` | `55514b630d68` | `e5b326b2eaf6` | 1/1771 | 17 files changed, 4789 insertions(+), 143 deletions(-) | UNIQUE_VALUABLE | — | `.agents/board.json` |
| `arena/01a10ba1-nexus-ai-agent` | `00ccf903263b` | `5a228ea9a114` | 16/1738 | 24 files changed, 2977 insertions(+), 106 deletions(-) | UNIQUE_VALUABLE | — | `4c7980cf59287a5168fd2cbe28f74be875b9f058:src/nexus_ai_agent/features/gamification.py` |
| `arena/01a10ccd-nexus-ai-agent` | `db0c72e356be` | `5a228ea9a114` | 3/1738 | 2 files changed, 245 insertions(+), 25 deletions(-) | UNIQUE_VALUABLE | — | `.agents/board.json` |
| `arena/01a10ce4-nexus-ai-agent` | `a870126b404d` | `5a228ea9a114` | 7/1738 | 3 files changed, 376 insertions(+), 9 deletions(-) | UNIQUE_VALUABLE | — | `4c7980cf59287a5168fd2cbe28f74be875b9f058:tests/unit/test_maintenance_workflow_contract.py` |
| `arena/01a10d52-nexus-ai-agent` | `c90450bf5ac5` | `5a228ea9a114` | 4/1738 | 5 files changed, 660 insertions(+), 1 deletion(-) | UNIQUE_VALUABLE | — | `4c7980cf59287a5168fd2cbe28f74be875b9f058:tests/architecture/test_canonical_identity_contract.py` |
| `arena/0592bb47-nexus-ai-agent` | `0a30834d0c1a` | `847444ca6733` | 17/613 | 22 files changed, 8966 insertions(+), 113 deletions(-) | UNIQUE_VALUABLE | — | `4c7980cf59287a5168fd2cbe28f74be875b9f058:src/nexus_ai_agent/adapters/in_process_job_queue.py` |
| `arena/13300da1-nexus-ai-agent` | `e8f9fcb7a3f8` | `920d4972df40` | 1/1709 | 1 file changed, 71 insertions(+), 1 deletion(-) | NOISE | — | `.agents/board.json` |
| `arena/20261104-agent-b-register-media-preservation` | `ca7f9ea88689` | `cf427874e5c6` | 1/1012 | 1 file changed, 59 insertions(+), 1 deletion(-) | NOISE | — | `.agents/board.json` |
| `arena/26f7d958-nexus-ai-agent` | `2b956ca5eebb` | `da78666c8112` | 25/1646 | 305 files changed, 67823 insertions(+), 1893 deletions(-) | UNIQUE_VALUABLE | — | `4c7980cf59287a5168fd2cbe28f74be875b9f058:COORDINATION_2026-09-21.md (absent both)` |
| `arena/2ea9b40b-nexus-ai-agent` | `e85543611692` | `847444ca6733` | 12/613 | 17 files changed, 1405 insertions(+), 82 deletions(-) | UNIQUE_VALUABLE | — | `4c7980cf59287a5168fd2cbe28f74be875b9f058:src/nexus_ai_agent/creative/materializer.py` |
| `arena/337c3bc1-nexus-ai-agent` | `c38a811f6f66` | `5ed6d4e10be5` | 10/930 | 64 files changed, 16454 insertions(+), 3 deletions(-) | UNIQUE_VALUABLE | — | `4c7980cf59287a5168fd2cbe28f74be875b9f058:.agents/board.json` |
| `arena/461a9521-nexus-ai-agent` | `1a11bc083dd2` | `da78666c8112` | 34/1652 | 3 files changed, 77 insertions(+), 3 deletions(-) | UNIQUE_VALUABLE | — | `.agents/board.json` |
| `arena/513b1ebe-nexus-ai-agent` | `f6e148407eea` | `b65e57af9334` | 23/39 | 25 files changed, 3274 insertions(+), 43 deletions(-) | UNIQUE_VALUABLE | — | `4c7980cf59287a5168fd2cbe28f74be875b9f058:OPERATION_TRUTH.json` |
| `arena/51c1a4a5-nexus-ai-agent` | `781a93611ae5` | `403cf8346005` | 16/476 | 29 files changed, 12703 insertions(+), 30 deletions(-) | UNIQUE_VALUABLE | — | `4c7980cf59287a5168fd2cbe28f74be875b9f058:src/nexus_ai_agent/nagar/ibpc/session.py` |
| `arena/5a54ea23-nexus-ai-agent` | `55cb759e9767` | `deab2b3ea024` | 1/871 | 15 files changed, 5066 insertions(+) | UNIQUE_VALUABLE | — | `src/nexus_ai_agent/creative/world_backlot/README.md` |
| `arena/5a8952b7-nexus-ai-agent` | `b3edd385c393` | `a24a1bc6e3c5` | 5/875 | 39 files changed, 7137 insertions(+), 225 deletions(-) | UNIQUE_VALUABLE | — | `4c7980cf59287a5168fd2cbe28f74be875b9f058:scripts/mutate_omega_audio.py` |
| `arena/5e264428-nexus-ai-agent` | `4ce3f237869e` | `deab2b3ea024` | 1/871 | 11 files changed, 4328 insertions(+) | UNIQUE_VALUABLE | — | `src/nexus_ai_agent/creative/biophysical_avatar/__init__.py` |
| `arena/5faf8704-nexus-ai-agent` | `faffb7db2378` | `df3c9d16635d` | 2/1659 | 1 file changed, 131 insertions(+), 1 deletion(-) | NOISE | — | `.agents/board.json` |
| `arena/79164857-nexus-ai-agent` | `c2ab90d62ed4` | `48f280c5a1f1` | 29/1702 | 25 files changed, 12014 insertions(+), 15 deletions(-) | UNIQUE_VALUABLE | — | `4c7980cf59287a5168fd2cbe28f74be875b9f058:src/nexus_ai_agent/diagnostics/truth.py` |
| `arena/795e6ca2-nexus-ai-agent` | `45621e54eca4` | `cf234567d6c9` | 3/1582 | 44 files changed, 6998 insertions(+), 19 deletions(-) | UNIQUE_VALUABLE | — | `4c7980cf59287a5168fd2cbe28f74be875b9f058:CHANGELOG.md` |
| `arena/9dbc6f1e-nexus-ai-agent` | `752dcb18731e` | `c14456f8d21b` | 1/864 | 4 files changed, 79 insertions(+), 10 deletions(-) | MERGED_CONTENT_EQUIVALENT | — | `4c7980cf59287a5168fd2cbe28f74be875b9f058:src/nexus_ai_agent/creative/photoreal_intrinsic/log_chromophore_tomography_baker.py` |
| `arena/a74ff8ec-nexus-ai-agent` | `c20c8381a540` | `deab2b3ea024` | 3/871 | 17 files changed, 6273 insertions(+) | UNIQUE_VALUABLE | — | `4c7980cf59287a5168fd2cbe28f74be875b9f058:src/nexus_ai_agent/storage/resource_packs/__init__.py` |
| `arena/a7525e89-nexus-ai-agent` | `87162df7a53b` | `cf427874e5c6` | 1/1012 | 1 file changed, 66 insertions(+), 1 deletion(-) | NOISE | — | `.agents/board.json` |
| `arena/aa451c49-nexus-ai-agent` | `9f572aae41b4` | `cf8b7f665d8d` | 8/1554 | 52 files changed, 5860 insertions(+), 39 deletions(-) | UNIQUE_VALUABLE | — | `4c7980cf59287a5168fd2cbe28f74be875b9f058:scripts/board_referee_mutations.py` |
| `arena/ad22cc3c-nexus-ai-agent` | `4bd4034cb45a` | `c174523f7b89` | 27/886 | 148 files changed, 15896 insertions(+), 2570 deletions(-) | UNIQUE_VALUABLE | — | `4c7980cf59287a5168fd2cbe28f74be875b9f058:.env.example` |
| `arena/adr-0008-successor-main` | `2fe807e4115a` | `8de0edd7d6bd` | 2/1737 | 3 files changed, 363 insertions(+), 28 deletions(-) | UNIQUE_VALUABLE | — | `4c7980cf59287a5168fd2cbe28f74be875b9f058:docs/architecture/adr/0008-canonical-identity-arbitration.md` |
| `arena/aram-conversationstore-contract-lock-20261011` | `746790fa147e` | `eb654fb2afff` | 1/1655 | 1 file changed, 93 insertions(+), 96 deletions(-) | UNIQUE_VALUABLE | — | `tests/unit/test_conversation_store_contract.py` |
| `arena/c5efc6a3-nexus-ai-agent` | `25c4965b7bfb` | `6b94f3d244a4` | 23/1678 | 30 files changed, 2493 insertions(+), 57 deletions(-) | UNIQUE_VALUABLE | — | `4c7980cf59287a5168fd2cbe28f74be875b9f058:src/nexus_ai_agent/agents/gemma_agent.py` |
| `arena/c888ae0d-nexus-ai-agent` | `2bbf13183cde` | `cf8b7f665d8d` | 8/1554 | 7 files changed, 4788 insertions(+) | UNIQUE_VALUABLE | — | `4c7980cf59287a5168fd2cbe28f74be875b9f058:.agents/evidence/MERGE_111_2026-10-25.json` |
| `arena/claude-5-5-closure-20261012` | `40393a16123a` | `cf8b7f665d8d` | 4/1554 | 0 files | UNIQUE_VALUABLE | — | `no changed files` |
| `arena/claude-5-5-sqlite-init-serialize-20261012` | `4b860686b343` | `6b398565cc1c` | 31/1653 | 43 files changed, 5593 insertions(+), 62 deletions(-) | UNIQUE_VALUABLE | 210 | `4c7980cf59287a5168fd2cbe28f74be875b9f058:migrations/versions/e575469d90b9_nagar_asset_library_v1.py` |
| `arena/cognition-boundary-gate-b` | `d62784f28d3e` | `e5b326b2eaf6` | 4/1771 | 9 files changed, 433 insertions(+), 1935 deletions(-) | UNIQUE_VALUABLE | — | `4c7980cf59287a5168fd2cbe28f74be875b9f058:src/nexus_ai_agent/bot/app.py` |
| `arena/cognition-boundary-gate-b-r1` | `ee14778a04e8` | `e5b326b2eaf6` | 7/1771 | 12 files changed, 735 insertions(+), 398 deletions(-) | UNIQUE_VALUABLE | — | `src/nexus_ai_agent/bot/app.py` |
| `arena/d35f5df7-nexus-ai-agent` | `b22ea11896c7` | `5ed6d4e10be5` | 2/930 | 3 files changed, 411 insertions(+) | UNIQUE_VALUABLE | — | `film_studio/.gitignore` |
| `arena/da6837a6-nexus-ai-agent` | `d5d5ead38db2` | `5ed6d4e10be5` | 25/930 | 73 files changed, 14869 insertions(+), 58 deletions(-) | UNIQUE_VALUABLE | — | `4c7980cf59287a5168fd2cbe28f74be875b9f058:docs/architecture/adr/README.md` |
| `arena/execution-core-v1-nexus-ai-agent` | `f5d47f59fe0f` | `08060d5f6c1d` | 13/1695 | 9 files changed, 386 insertions(+), 12 deletions(-) | UNIQUE_VALUABLE | 241 | `4c7980cf59287a5168fd2cbe28f74be875b9f058:src/nexus_ai_agent/adapters/in_process_job_queue.py` |
| `arena/execution-truth-nexus-ai-agent` | `370fad02a0dc` | `cf8b7f665d8d` | 5/1554 | 4 files changed, 158 insertions(+), 2 deletions(-) | MERGED_CONTENT_EQUIVALENT | — | `4c7980cf59287a5168fd2cbe28f74be875b9f058:src/nexus_ai_agent/agents/executor_agent.py` |
| `arena/f3f2c5f9-nexus-ai-agent` | `d0b58ea99ebd` | `3ee52c4f4a49` | 35/479 | 26 files changed, 12249 insertions(+), 27 deletions(-) | MERGED_VIA_OLD_PR | 355 | `4c7980cf59287a5168fd2cbe28f74be875b9f058:.agents/board.json` |
| `arena/f6713d82-nexus-ai-agent` | `84be7c159945` | `04469ed0f46f` | 2/1618 | 4 files changed, 1624 insertions(+) | UNIQUE_VALUABLE | — | `docs/README.md` |
| `arena/forensic-lockstep-post162` | `f703f261d9e2` | `8de0edd7d6bd` | 4/1737 | 2 files changed, 72 insertions(+), 534 deletions(-) | UNIQUE_VALUABLE | — | `README.md` |
| `arena/forensic-mainline-20261006` | `4e9a170cb221` | `5a228ea9a114` | 5/1738 | 7 files changed, 201 insertions(+), 26 deletions(-) | UNIQUE_VALUABLE | — | `4c7980cf59287a5168fd2cbe28f74be875b9f058:.nexus/continuum.json` |
| `arena/foundation-census-l1-20261205` | `75141aa22c79` | `b65e57af9334` | 13/39 | 37 files changed, 20755 insertions(+), 308 deletions(-) | UNIQUE_VALUABLE | — | `4c7980cf59287a5168fd2cbe28f74be875b9f058:OPERATION_CONTRACT_MATRIX.md` |
| `arena/linux-python-foundation-20261008` | `d505d80a4e02` | `48f280c5a1f1` | 6/1702 | 15 files changed, 8626 insertions(+), 52 deletions(-) | UNIQUE_VALUABLE | — | `4c7980cf59287a5168fd2cbe28f74be875b9f058:scripts/extras_matrix.py` |
| `arena/local-cache-p0-remote-key` | `aaf7409c590a` | `8de0edd7d6bd` | 1/1737 | 2 files changed, 293 insertions(+), 17 deletions(-) | MERGED_CONTENT_EQUIVALENT | — | `4c7980cf59287a5168fd2cbe28f74be875b9f058:src/nexus_ai_agent/storage/providers/local_cache.py` |
| `arena/m14-pr-convergence-defects` | `f152d6838b6b` | `a3a6355b5c60` | 11/1126 | 5 files changed, 9066 insertions(+), 13 deletions(-) | MERGED_VIA_OLD_PR | 291 | `4c7980cf59287a5168fd2cbe28f74be875b9f058:.agents/evidence/PR_CONVERGENCE_2026-10-30.json` |
| `arena/m14-truth041-lease-expiry` | `9825354549db` | `8d1e716764f7` | 4/1127 | 3 files changed, 186 insertions(+), 14 deletions(-) | MERGED_VIA_OLD_PR | 292 | `4c7980cf59287a5168fd2cbe28f74be875b9f058:src/nexus_ai_agent/diagnostics/truth.py` |
| `arena/m16-board-reconciliation` | `1e17a571397f` | `a28479adf2fd` | 1/1124 | 2 files changed, 133 insertions(+), 8 deletions(-) | UNIQUE_VALUABLE | — | `.agents/board.json` |
| `arena/m16-closeout-evidence` | `f142f2e923b1` | `87744dda90c7` | 3/1113 | 5 files changed, 8375 insertions(+), 4 deletions(-) | MERGED_CONTENT_EQUIVALENT | — | `4c7980cf59287a5168fd2cbe28f74be875b9f058:.agents/evidence/M16_CONVERGENCE_PLAN_2026-10-31.md` |
| `arena/m16-pr189-repair` | `9b60307a14d0` | `87744dda90c7` | 4/1113 | 9 files changed, 3093 insertions(+), 9 deletions(-) | UNIQUE_VALUABLE | — | `4c7980cf59287a5168fd2cbe28f74be875b9f058:docs/architecture/MODULE_MAP.md` |
| `arena/m16-pr218-extract` | `c641154d19ab` | `87744dda90c7` | 3/1113 | 2 files changed, 843 insertions(+) | UNIQUE_VALUABLE | — | `src/nexus_ai_agent/execution/asset_library.py` |
| `arena/m17-open-pr-repair` | `cf7f683d5601` | `87744dda90c7` | 7/1113 | 3 files changed, 926 insertions(+), 2 deletions(-) | UNIQUE_VALUABLE | — | `.agents/board.json` |
| `arena/m7-board-gov` | `4881719239e3` | `bcdb3a44c83b` | 2/1294 | 1 file changed, 10 insertions(+), 10 deletions(-) | NOISE | — | `.agents/board.json` |
| `arena/manus-task-181-service-grants-20261009` | `5c34686bbe09` | `c01cbdc1b2ed` | 1/1672 | 1 file changed, 3 insertions(+), 1 deletion(-) | UNIQUE_VALUABLE | — | `tests/architecture/test_runtime_service_grants.py` |
| `arena/morpheus-3dgs-cranial-rig` | `d92fe261a485` | `c3aa7c85e4b6` | 4/902 | 3 files changed, 77 insertions(+) | UNIQUE_VALUABLE | — | `src/nexus_ai_agent/creative/morpheus/MORPHEUS_3DGS_CRANIAL_DOCTRINE.md` |
| `arena/nagar-asset-library-v1` | `ff2792b7ad85` | `df3c9d16635d` | 15/1659 | 43 files changed, 12330 insertions(+), 29 deletions(-) | UNIQUE_VALUABLE | — | `4c7980cf59287a5168fd2cbe28f74be875b9f058:migrations/versions/e575469d90b9_nagar_asset_library_v1.py` |
| `arena/nagar-causal-memory-director-board-sync-20261030-0042` | `ce1ede4e8d7c` | `b3e20f9329d1` | 2/1197 | 1 file changed, 14 insertions(+), 6 deletions(-) | NOISE | — | `.agents/board.json` |
| `arena/nagar-causal-memory-director-impl-20261029-2208` | `82d9be0182c4` | `ecb073129a4f` | 5/1200 | 13 files changed, 2733 insertions(+), 5 deletions(-) | UNIQUE_VALUABLE | — | `.agents/board.json` |
| `arena/nagar-delta-dialogue-vs1` | `5a281ffbde47` | `5fe9451228ad` | 15/925 | 20 files changed, 5994 insertions(+), 15 deletions(-) | UNIQUE_VALUABLE | — | `4c7980cf59287a5168fd2cbe28f74be875b9f058:CHANGELOG.md` |
| `arena/nagar-phase1-hyper-compiler` | `7e9bf7364457` | `deab2b3ea024` | 1/871 | 12 files changed, 3935 insertions(+) | UNIQUE_VALUABLE | — | `src/nexus_ai_agent/creative/hyper_compiler/__init__.py` |
| `arena/nagar-triad-closure-governance` | `56f340941694` | `5fe9451228ad` | 2/925 | 1 file changed, 196 insertions(+), 1 deletion(-) | NOISE | — | `4c7980cf59287a5168fd2cbe28f74be875b9f058:.agents/board.json` |
| `arena/nexus-durable-project-state-board-20261030-1028` | `d6437217e984` | `87744dda90c7` | 3/1113 | 1 file changed, 63 insertions(+), 1 deletion(-) | NOISE | — | `.agents/board.json` |
| `arena/nexus-night-task261-request-queue-doc` | `03234642a7f4` | `cf8b7f665d8d` | 14/1554 | 4 files changed, 337 insertions(+) | UNIQUE_VALUABLE | 263 | `4c7980cf59287a5168fd2cbe28f74be875b9f058:docs/architecture/REQUEST_QUEUE.md` |
| `arena/nexus-superagent-asset-recovery-20261013` | `60106c7968ea` | `df3c9d16635d` | 17/1659 | 35 files changed, 3883 insertions(+), 61 deletions(-) | UNIQUE_VALUABLE | — | `4c7980cf59287a5168fd2cbe28f74be875b9f058:migrations/versions/e575469d90b9_nagar_asset_library_v1.py` |
| `arena/omni-live-closeout-20261104` | `c745ebbdf96c` | `b63a22a86dd3` | 7/1014 | 6 files changed, 533 insertions(+), 26 deletions(-) | UNIQUE_VALUABLE | 311 | `4c7980cf59287a5168fd2cbe28f74be875b9f058:docs/architecture/SEC4_EGRESS_GATE_DESIGN.md` |
| `arena/omni-live-closeout-release` | `2a526be142cb` | `6e6f7e11116f` | 2/1013 | 2 files changed, 7 insertions(+), 6 deletions(-) | UNIQUE_VALUABLE | — | `.agents/board.json` |
| `arena/shell-p0-failclosed` | `56e53f3c1c5d` | `8de0edd7d6bd` | 1/1737 | 2 files changed, 224 insertions(+), 38 deletions(-) | UNIQUE_VALUABLE | 165 | `src/nexus_ai_agent/tools/system_shell.py` |
| `arena/skills-suite` | `12c55904478f` | `5a228ea9a114` | 10/1738 | 24 files changed, 1979 insertions(+), 2 deletions(-) | UNIQUE_VALUABLE | — | `.agents/board.json` |
| `arena/stabilization-20261031` | `a0c4e18861e8` | `d52a2434150d` | 2/1093 | 1 file changed, 115 insertions(+), 6 deletions(-) | NOISE | — | `.agents/board.json` |
| `arena/stop-b-video-edit-410` | `ebe5ededa563` | `8de0edd7d6bd` | 3/1737 | 2 files changed, 84 insertions(+), 239 deletions(-) | UNIQUE_VALUABLE | — | `src/nexus_ai_agent/api/app.py` |
| `arena/superagent-asset-hardening-20261013` | `29ca3d669126` | `df3c9d16635d` | 26/1659 | 42 files changed, 5342 insertions(+), 62 deletions(-) | UNIQUE_VALUABLE | — | `4c7980cf59287a5168fd2cbe28f74be875b9f058:migrations/versions/e575469d90b9_nagar_asset_library_v1.py` |
| `arena/task-274-langsmith-tracing` | `061b736be62e` | `71448c37a596` | 9/1534 | 15 files changed, 1218 insertions(+), 6 deletions(-) | UNIQUE_VALUABLE | 251 | `4c7980cf59287a5168fd2cbe28f74be875b9f058:.github/workflows/langsmith-smoke.yml` |
| `audit/pr-162-7d7b225e-10329053839958200777` | `2c0b5ec58c49` | `5a228ea9a114` | 4/1738 | 48 files changed, 9538 insertions(+), 10 deletions(-) | UNIQUE_VALUABLE | — | `4c7980cf59287a5168fd2cbe28f74be875b9f058:docs/overnight/COGNITION_CONVERGENCE.md` |
| `automation/debt-watchdog` | `9cef96a79ff3` | `d52a2434150d` | 14/1093 | 11 files changed, 3983 insertions(+) | UNIQUE_VALUABLE | 296 | `.agents/evidence/AGENT_DEBT_WATCHDOG_2026-11-01.md` |
| `base44/rescue/base44-setup-64859e65-03267b9` | `3c793740b55b` | `acdbcb7c0d02` | 1/2043 | 4 files changed, 159 insertions(+) | UNIQUE_VALUABLE | — | `.base44/environment.json` |
| `board/register-pr249-convergence` | `8cd8fa4d58b3` | `cf8b7f665d8d` | 1/1554 | 1 file changed, 41 insertions(+) | NOISE | — | `.agents/board.json` |
| `circleci-project-setup` | `fb6c2d4bcc2e` | `48aae28a4ef4` | 1/1095 | 1 file changed, 31 insertions(+) | UNIQUE_VALUABLE | — | `.circleci/config.yml` |
| `feat/analysis-perception-pack` | `d9176f9bcb6a` | `9145c5f287e1` | 18/1237 | 33 files changed, 3817 insertions(+), 49 deletions(-) | UNIQUE_VALUABLE | — | `4c7980cf59287a5168fd2cbe28f74be875b9f058:src/nexus_ai_agent/cli.py` |
| `feat/app-core-principal` | `af9c48bee133` | `cf8b7f665d8d` | 5/1554 | 5 files changed, 382 insertions(+) | MERGED_CONTENT_EQUIVALENT | — | `4c7980cf59287a5168fd2cbe28f74be875b9f058:src/nexus_ai_agent/application/ports/channel.py` |
| `feat/nagar-p0-nel-semantic-time-causal-memory` | `9d29722e6e70` | `cd7e2e65e366` | 12/1230 | 19 files changed, 1898 insertions(+), 1 deletion(-) | UNIQUE_VALUABLE | — | `4c7980cf59287a5168fd2cbe28f74be875b9f058:docs/architecture/MODULE_MAP.md` |
| `fix/remediate-utcnow-deprecations-4176170507876428553` | `0daf640f213a` | `6e41123b40f1` | 7/1753 | 15 files changed, 386 insertions(+), 98 deletions(-) | UNIQUE_VALUABLE | — | `4c7980cf59287a5168fd2cbe28f74be875b9f058:src/nexus_ai_agent/agent/updater.py` |
| `integrations/hatchet-execution-fabric` | `284ac7b68cfe` | `48f280c5a1f1` | 3/1702 | 18 files changed, 1776 insertions(+), 1 deletion(-) | UNIQUE_VALUABLE | — | `.agents/board.json` |
| `jules-10569602312876481380-6fb646e8` | `779202d491de` | `e5b326b2eaf6` | 1/1771 | 51 files changed, 2411 insertions(+), 477 deletions(-) | UNIQUE_VALUABLE | — | `4c7980cf59287a5168fd2cbe28f74be875b9f058:docs/architecture/adr/0005-canonical-command-capability-contract.md` |
| `jules-17280586122182824375-a980d7f3` | `e865c146508d` | `e5b326b2eaf6` | 1/1771 | 51 files changed, 2322 insertions(+), 467 deletions(-) | UNIQUE_VALUABLE | — | `4c7980cf59287a5168fd2cbe28f74be875b9f058:docs/architecture/adr/0005-canonical-command-capability-contract.md` |
| `jules-9365954277398354280-a037ccfb` | `13078d792619` | `d52a2434150d` | 9/1093 | 4 files changed, 486 insertions(+), 54 deletions(-) | UNIQUE_VALUABLE | — | `pyproject.toml` |
| `nagar-jcs-rfc8785-foundation-01` | `ec64519f3af8` | `5fe9451228ad` | 5/925 | 10 files changed, 834 insertions(+), 36 deletions(-) | UNIQUE_VALUABLE | — | `4c7980cf59287a5168fd2cbe28f74be875b9f058:.agents/board.json` |
| `nagar/connect-foundation-20261111` | `99bd2f6bcc7d` | `c3aa7c85e4b6` | 6/902 | 19 files changed, 1862 insertions(+), 7 deletions(-) | UNIQUE_VALUABLE | — | `4c7980cf59287a5168fd2cbe28f74be875b9f058:.agents/board.json` |
| `openhands/nagar-one-process-artifacts-20261107` | `0e7c4f4d160c` | `6838c54378d2` | 1/954 | 3 files changed, 325 insertions(+) | UNIQUE_VALUABLE | — | `4c7980cf59287a5168fd2cbe28f74be875b9f058:.agents/skills/nexus-nagar-one-engineering/SKILL.md` |
| `openhands/omni-recovery-integration-20261105` | `932c070db699` | `fa30f72caefc` | 1/959 | 1 file changed, 19 insertions(+) | UNIQUE_VALUABLE | 316 | `.openhands/memory/2026-11-06.md` |
| `openhands/pr-backlog-convergence-2026-11-27` | `9d8c676035cd` | `54073d1f4fde` | 3/446 | 23 files changed, 35454 insertions(+), 12 deletions(-) | UNIQUE_VALUABLE | 369 | `4c7980cf59287a5168fd2cbe28f74be875b9f058:.agents/board.json` |
| `openhands/w11x-phase2-forensic-triage-gum-harvest` | `d9e24103014b` | `b8dee44c5f43` | 17/448 | 44 files changed, 6591 insertions(+), 45 deletions(-) | UNIQUE_VALUABLE | 363 | `4c7980cf59287a5168fd2cbe28f74be875b9f058:.agents/board.json` |
| `overnight/nagar-20261004` | `3f09aba7deda` | `6e41123b40f1` | 36/1753 | 45 files changed, 7582 insertions(+), 9 deletions(-) | UNIQUE_VALUABLE | — | `4c7980cf59287a5168fd2cbe28f74be875b9f058:docs/overnight/COGNITION_CONVERGENCE.md` |
| `palette-ux-language-agent-callbacks-3810091352756636228` | `b057ef5fdad2` | `cf16beaac811` | 2/1504 | 4 files changed, 109 insertions(+), 7 deletions(-) | UNIQUE_VALUABLE | — | `4c7980cf59287a5168fd2cbe28f74be875b9f058:src/nexus_ai_agent/bot/agent_handlers.py` |
| `safe-campaign-worktree` | `8c070021e52e` | `4c4590c8ad75` | 1/1525 | 3 files changed, 25081 insertions(+) | UNIQUE_VALUABLE | — | `inventory.py` |
| `sync/nagar-gatec-20261005` | `3f09aba7deda` | `6e41123b40f1` | 36/1753 | 45 files changed, 7582 insertions(+), 9 deletions(-) | DUPLICATE_OF | — | `4c7980cf59287a5168fd2cbe28f74be875b9f058:docs/overnight/COGNITION_CONVERGENCE.md` |
| `task221-canonical-substrate-5549960537942764936` | `f83b12835cd9` | `e5b326b2eaf6` | 7/1771 | 8 files changed, 1207 insertions(+), 11 deletions(-) | UNIQUE_VALUABLE | — | `4c7980cf59287a5168fd2cbe28f74be875b9f058:src/nexus_ai_agent/creative/packs/delivery/operations.py` |
| `trae/agent-CCO4Fr` | `b7dd454e6f46` | `cf8b7f665d8d` | 7/1554 | 17 files changed, 3745 insertions(+), 8 deletions(-) | UNIQUE_VALUABLE | — | `.agents/board.json` |
| `trae/agent-Ig0p0A` | `75f9d633d12b` | `cf8b7f665d8d` | 6/1554 | 4 files changed, 237 insertions(+), 8 deletions(-) | UNIQUE_VALUABLE | — | `.agents/board.json` |

## Caveats

- Content equivalence is not a claim that behavior, security, or performance is identical; it is the requested content-level screen.
- `UNKNOWN` rows require owner/component review before any archival or port decision.
- `DUPLICATE_OF` uses the lexicographically first branch as canonical; the owner may choose another canonical ref.
- Conflict counts are `git merge-tree --write-tree --name-only` estimates against the cited main SHA, not merge authorization.
- Local artifact/log download in this sandbox fails at GitHub's blob/result store with `EOF`; the verification evidence is from the independent Actions verify job, not from a local copy.

## Owner decision sheet

- [ ] Accept the content-level classifications? yes/no
- [ ] Keep all UNKNOWN branches pending review? yes/no
- [ ] Approve the proposed feature order for a later authorized phase? yes/no
- [ ] Authorize ports after fresh current-main CI and security/evidence review? yes/no
- [ ] Authorize archival of NOISE/DUPLICATE_OF branches? yes/no
