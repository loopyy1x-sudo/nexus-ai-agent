# Wave 8 — L4 Canary/Replay & Allen Interval Algebra N=3 Latency Benchmark

- `source_revision`: `fff54dbc666d62435def3bb3dfdac72436713c3d` (`arena/cd6f2811-nexus-ai-agent`, dirty=`False`)
- Head-bound: numbers measured on exactly this revision, no local change
- Truth: production=`False`, L4=`False` — single-host deterministic canary replay; no production or multi-region claim
- Execution tier: `DETERMINISTIC_CANARY_REPLAY` (`live_multi_region_cluster_verified=False`)
- Trials: **3** (iterations per trial: **1**)
- Measured at: `2026-12-05T21:33:19+00:00` on CPython `3.11.2`
- Limit: N=3 deterministic single-host replay — **not a production tail estimate**
  and not L4 evidence; the p95 shown is the observed 3-sample upper bound.

| # | Workload | Samples | Median (ms) | p95 (ms) | Stddev (ms) | Min (ms) | Max (ms) |
|---|---|---:|---:|---:|---:|---:|---:|
| W1 | `deterministic_replay_oracle_k5` | 3 | 31.466 | 34.699 | 2.437 | 29.923 | 34.699 |
| W2 | `wald_sprt_w1_ks_slo_canary_gate` | 3 | 0.760 | 0.886 | 0.083 | 0.731 | 0.886 |
| W3 | `universal_surface_contracts_94_ops` | 3 | 1.806 | 1.849 | 0.040 | 1.768 | 1.849 |
| W4 | `l4_certification_orchestrator_wal_e2e` | 3 | 148.658 | 149.537 | 2.152 | 145.449 | 149.537 |
| W5 | `allen_interval_algebra_16node_closure` | 3 | 11.117 | 11.183 | 0.042 | 11.106 | 11.183 |
| W6 | `nonlinear_trim_calculus_6ops_exact_q` | 3 | 3.065 | 4.504 | 0.856 | 2.981 | 4.504 |

## Methodological & Statistical Notes

- Each of the **N=3** trials creates a fresh temporary directory
  (fresh SQLite WAL database, fresh evidence ledger, fresh replay workspaces).
- At **N=3**, nearest-rank `p95` equals `max` by construction and represents the
  observed 3-trial sample upper bound rather than an extrapolated tail quantile.
- All measurements execute in deterministic single-host sandbox geometry
  (`execution_tier = DETERMINISTIC_CANARY_REPLAY`,
  `live_multi_region_cluster_verified = false`).

## Per-Trial Samples (ms)

- `deterministic_replay_oracle_k5` — trial_1: 31.466, trial_2: 34.699, trial_3: 29.923
- `wald_sprt_w1_ks_slo_canary_gate` — trial_1: 0.886, trial_2: 0.760, trial_3: 0.731
- `universal_surface_contracts_94_ops` — trial_1: 1.849, trial_2: 1.806, trial_3: 1.768
- `l4_certification_orchestrator_wal_e2e` — trial_1: 148.658, trial_2: 149.537, trial_3: 145.449
- `allen_interval_algebra_16node_closure` — trial_1: 11.117, trial_2: 11.106, trial_3: 11.183
- `nonlinear_trim_calculus_6ops_exact_q` — trial_1: 4.504, trial_2: 2.981, trial_3: 3.065

**Overall: PASS**
