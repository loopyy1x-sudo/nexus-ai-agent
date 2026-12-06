# Wave 8 — L4 Canary/Replay & Allen Interval Algebra N=3 Latency Benchmark

- `source_revision`: `9430d1bafd8dbfaf34c60918b1c75f047b4fa6c0` (`arena/cd6f2811-nexus-ai-agent`, dirty=`False`)
- Head-bound: numbers measured on exactly this revision, no local change
- Truth: production=`False`, L4=`False` — single-host deterministic canary replay; no production or multi-region claim
- Execution tier: `DETERMINISTIC_CANARY_REPLAY` (`live_multi_region_cluster_verified=False`)
- Trials: **3** (iterations per trial: **1**)
- Measured at: `2026-12-05T22:49:16+00:00` on CPython `3.11.2`
- Limit: N=3 deterministic single-host replay — **not a production tail estimate**
  and not L4 evidence; the p95 shown is the observed 3-sample upper bound.

| # | Workload | Samples | Median (ms) | p95 (ms) | Stddev (ms) | Min (ms) | Max (ms) |
|---|---|---:|---:|---:|---:|---:|---:|
| W1 | `deterministic_replay_oracle_k5` | 3 | 30.507 | 33.348 | 1.652 | 30.467 | 33.348 |
| W2 | `wald_sprt_w1_ks_slo_canary_gate` | 3 | 0.911 | 0.911 | 0.037 | 0.847 | 0.911 |
| W3 | `universal_surface_contracts_94_ops` | 3 | 1.777 | 2.004 | 0.135 | 1.763 | 2.004 |
| W4 | `l4_certification_orchestrator_wal_e2e` | 3 | 147.985 | 149.935 | 2.886 | 144.255 | 149.935 |
| W5 | `allen_interval_algebra_16node_closure` | 3 | 11.602 | 11.603 | 0.187 | 11.279 | 11.603 |
| W6 | `nonlinear_trim_calculus_6ops_exact_q` | 3 | 3.056 | 4.897 | 1.085 | 2.982 | 4.897 |

## Methodological & Statistical Notes

- Each of the **N=3** trials creates a fresh temporary directory
  (fresh SQLite WAL database, fresh evidence ledger, fresh replay workspaces).
- At **N=3**, nearest-rank `p95` equals `max` by construction and represents the
  observed 3-trial sample upper bound rather than an extrapolated tail quantile.
- All measurements execute in deterministic single-host sandbox geometry
  (`execution_tier = DETERMINISTIC_CANARY_REPLAY`,
  `live_multi_region_cluster_verified = false`).

## Per-Trial Samples (ms)

- `deterministic_replay_oracle_k5` — trial_1: 33.348, trial_2: 30.507, trial_3: 30.467
- `wald_sprt_w1_ks_slo_canary_gate` — trial_1: 0.911, trial_2: 0.847, trial_3: 0.911
- `universal_surface_contracts_94_ops` — trial_1: 2.004, trial_2: 1.777, trial_3: 1.763
- `l4_certification_orchestrator_wal_e2e` — trial_1: 144.255, trial_2: 147.985, trial_3: 149.935
- `allen_interval_algebra_16node_closure` — trial_1: 11.602, trial_2: 11.279, trial_3: 11.603
- `nonlinear_trim_calculus_6ops_exact_q` — trial_1: 4.897, trial_2: 3.056, trial_3: 2.982

**Overall: PASS**
