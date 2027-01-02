# Measured results

Every number here was produced by a command in this repo. Run them from `apps/api`.

| File | What it measures | Command |
|---|---|---|
| `tamper-trials.json` | How often `twyn-verify` notices 8 kinds of tampering | `TWYN_TRIAL_RESULTS=../../docs/evidence/tamper-trials.json pytest tests/trials` |
| `gate-bypass-trials.json` | How often the gate stops 10 ways of reaching production without passing it | `TWYN_GATE_TRIAL_RESULTS=../../docs/evidence/gate-bypass-trials.json pytest tests/trials/test_gate_bypass_trials.py` |
| `promotion-latency.json` | Time a promotion takes with and without the audit log and the signed Agent-BOM | `python -m tests.trials.promotion_latency --out ../../docs/evidence/promotion-latency.json` |
| `promotion-latency-2jan.json` | The same, repeated on 2 January on a slower cloud machine. Milliseconds differ by machine; the audit log and signature added about 80% to a promotion in both runs | as above |
| `carbon.csv` | Energy and CO2e of one backend test run | `python -m tests.trials.carbon --out ../../docs/evidence/carbon.csv` |

- **Latency and carbon depend on the machine.** The recorded runs are from a 2-core cloud machine.
  Run them again on the machine you report on.
- **Latency leaves out the cluster rollout**, which takes seconds and is the same either way.
- **Carbon is an estimate.** That machine has no energy counters, so CodeCarbon worked from typical
  processor and memory power. It uses India's average grid, not the grid where the machine runs.
