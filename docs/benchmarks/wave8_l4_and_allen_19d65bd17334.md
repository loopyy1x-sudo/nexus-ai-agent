# Wave 8 — L4 Canary/Replay & Allen Interval Algebra N=3 Latency Benchmark

- `source_revision`: `19d65bd1733420a332ee4d6afe876dd4571b9235` (`arena/cd6f2811-nexus-ai-agent`, dirty=`False`)
- Head-bound: numbers measured on exactly this revision, no local change
- Truth: production=`False`, L4=`False` — single-host deterministic canary replay; no production or multi-region claim
- Execution tier: `DETERMINISTIC_CANARY_REPLAY` (`live_multi_region_cluster_verified=False`)
- Trials: **3** (iterations per trial: **1**)
- Measured at: `2026-12-05T21:42:57+00:00` on CPython `3.11.2`
- Limit: N=3 deterministic single-host replay — **not a production tail estimate**
  and not L4 evidence; the p95 shown is the observed 3-sample upper bound.

| # | Workload | Samples | Median (ms) | p95 (ms) | Stddev (ms) | Min (ms) | Max (ms) |
|---|---|---:|---:|---:|---:|---:|---:|
| W1 | `deterministic_replay_oracle_k5` | 3 | 32.423 | 35.458 | 2.001 | 31.681 | 35.458 |
| W2 | `wald_sprt_w1_ks_slo_canary_gate` | 3 | 0.814 | 0.955 | 0.088 | 0.792 | 0.955 |
| W3 | `universal_surface_contracts_94_ops` | 3 | 1.782 | 2.224 | 0.257 | 1.776 | 2.224 |
| W4 | `l4_certification_orchestrator_wal_e2e` | 3 | 162.781 | 173.190 | 9.975 | 153.247 | 173.190 |
| W5 | `allen_interval_algebra_16node_closure` | 3 | 11.382 | 11.753 | 0.243 | 11.294 | 11.753 |
| W6 | `nonlinear_trim_calculus_6ops_exact_q` | 3 | 3.206 | 3.300 | 0.063 | 3.181 | 3.300 |

## Methodological & Statistical Notes

- Each of the **N=3** trials creates a fresh temporary directory
  (fresh SQLite WAL database, fresh evidence ledger, fresh replay workspaces).
- At **N=3**, nearest-rank `p95` equals `max` by construction and represents the
  observed 3-trial sample upper bound rather than an extrapolated tail quantile.
- All measurements execute in deterministic single-host sandbox geometry
  (`execution_tier = DETERMINISTIC_CANARY_REPLAY`,
  `live_multi_region_cluster_verified = false`).

## Per-Trial Samples (ms)

- `deterministic_replay_oracle_k5` — trial_1: 32.423, trial_2: 31.681, trial_3: 35.458
- `wald_sprt_w1_ks_slo_canary_gate` — trial_1: 0.955, trial_2: 0.792, trial_3: 0.814
- `universal_surface_contracts_94_ops` — trial_1: 1.782, trial_2: 1.776, trial_3: 2.224
- `l4_certification_orchestrator_wal_e2e` — trial_1: 153.247, trial_2: 162.781, trial_3: 173.190
- `allen_interval_algebra_16node_closure` — trial_1: 11.753, trial_2: 11.294, trial_3: 11.382
- `nonlinear_trim_calculus_6ops_exact_q` — trial_1: 3.206, trial_2: 3.181, trial_3: 3.300

**Overall: PASS**
