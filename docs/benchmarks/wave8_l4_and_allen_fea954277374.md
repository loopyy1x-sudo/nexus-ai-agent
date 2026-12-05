# Wave 8 — L4 Canary/Replay & Allen Interval Algebra N=3 Latency Benchmark

- `source_revision`: `fea954277374dda8b55958cb36a036588da403d5` (`arena/cd6f2811-nexus-ai-agent`, dirty=`False`)
- Head-bound: numbers measured on exactly this revision, no local change
- Truth: production=`False`, L4=`False` — single-host deterministic canary replay; no production or multi-region claim
- Execution tier: `DETERMINISTIC_CANARY_REPLAY` (`live_multi_region_cluster_verified=False`)
- Trials: **3** (iterations per trial: **1**)
- Measured at: `2026-12-05T22:48:14+00:00` on CPython `3.11.2`
- Limit: N=3 deterministic single-host replay — **not a production tail estimate**
  and not L4 evidence; the p95 shown is the observed 3-sample upper bound.

| # | Workload | Samples | Median (ms) | p95 (ms) | Stddev (ms) | Min (ms) | Max (ms) |
|---|---|---:|---:|---:|---:|---:|---:|
| W1 | `deterministic_replay_oracle_k5` | 3 | 31.631 | 31.643 | 0.736 | 30.363 | 31.643 |
| W2 | `wald_sprt_w1_ks_slo_canary_gate` | 3 | 0.855 | 0.901 | 0.066 | 0.771 | 0.901 |
| W3 | `universal_surface_contracts_94_ops` | 3 | 1.769 | 2.057 | 0.169 | 1.760 | 2.057 |
| W4 | `l4_certification_orchestrator_wal_e2e` | 3 | 148.495 | 156.636 | 4.786 | 148.206 | 156.636 |
| W5 | `allen_interval_algebra_16node_closure` | 3 | 11.088 | 11.185 | 0.081 | 11.024 | 11.185 |
| W6 | `nonlinear_trim_calculus_6ops_exact_q` | 3 | 3.037 | 3.051 | 0.034 | 2.985 | 3.051 |

## Methodological & Statistical Notes

- Each of the **N=3** trials creates a fresh temporary directory
  (fresh SQLite WAL database, fresh evidence ledger, fresh replay workspaces).
- At **N=3**, nearest-rank `p95` equals `max` by construction and represents the
  observed 3-trial sample upper bound rather than an extrapolated tail quantile.
- All measurements execute in deterministic single-host sandbox geometry
  (`execution_tier = DETERMINISTIC_CANARY_REPLAY`,
  `live_multi_region_cluster_verified = false`).

## Per-Trial Samples (ms)

- `deterministic_replay_oracle_k5` — trial_1: 31.631, trial_2: 31.643, trial_3: 30.363
- `wald_sprt_w1_ks_slo_canary_gate` — trial_1: 0.901, trial_2: 0.855, trial_3: 0.771
- `universal_surface_contracts_94_ops` — trial_1: 2.057, trial_2: 1.760, trial_3: 1.769
- `l4_certification_orchestrator_wal_e2e` — trial_1: 156.636, trial_2: 148.495, trial_3: 148.206
- `allen_interval_algebra_16node_closure` — trial_1: 11.024, trial_2: 11.088, trial_3: 11.185
- `nonlinear_trim_calculus_6ops_exact_q` — trial_1: 3.051, trial_2: 3.037, trial_3: 2.985

**Overall: PASS**
