# Agent diagnosis and gate evaluation

The agent stops at `proposal_ready`. Running the agent requires no permission to apply a change.
In Kubernetes, the policy worker sends non-twinnable proposals straight to review. Other
proposals wait for an operator unless automatic evaluation is enabled. Only the Promotion
Service can apply approved actions. See [the paired runbook](../infra/README.md#automatic-intake).

## Run locally

From the repository root, in a Python 3.12 virtual environment:

```sh
python -m pip install -e 'apps/api[dev,twin]'
python benchmarks/evaluation/smoke.py
python benchmarks/evaluation/run-comparison.py --output /tmp/twyn-offline.json
```

The smoke test starts a temporary loopback API with an in-memory store and the fake twin.
It opens two incidents, waits for two observations and a proposal on each, then acts as a
separate demo operator to run the dry-runs. No cluster is touched.

For local inference, run Ollama with `qwen3:1.7b` available. The defaults are
`TWYN_OLLAMA_URL=http://127.0.0.1:11434` and `TWYN_AGENT_MODEL=qwen3:1.7b`.

```sh
python benchmarks/evaluation/smoke.py --model ollama
TWYN_AGENT_TWINNABLE_SERVICES=user-auth-service python benchmarks/evaluation/run-comparison.py --model ollama
```

For the dashboard demo, run this in the same environment. Launch the web app with
`npm ci && npm run dev:web` in a separate terminal. Open the seeded notification-worker incident.
The development fake source presents a startup failure for every service.

```sh
export TWYN_AGENT_MODE=ollama TWYN_TWIN_BACKEND=fake
export TWYN_AGENT_TOKEN="$(python -c 'import secrets; print(secrets.token_hex(32))')"
export TWYN_AGENT_TWINNABLE_SERVICES=user-auth-service
python -m uvicorn app.main:app --host 127.0.0.1 --port 8000
```

## Runtime contracts

- `TWYN_AGENT_MODE=ollama` uses structured local inference. `fixture` uses deterministic rules.
  Both require a private `TWYN_AGENT_TOKEN`. `off` leaves incidents for external agents.
  Without an explicit mode the legacy simulator runs only in development with the fake twin
  and `TWYN_RUN_SIMULATOR=true`. `TWYN_RUN_TFS` independently controls fidelity sampling.
- The worker scans at startup and five seconds after each pass. It leases one incident
  for 120 seconds, budgets 75 seconds for the graph and posts through the existing authenticated
  ASGI routes for diagnosis steps and proposals. After three interrupted attempts or an
  unsupported diagnosis, it records a manual-review step and leaves the incident diagnosing.
  An operator can then submit a proposal or cancel. No automatic fallback to model-free fixes.
- With `TWYN_TWIN_BACKEND=kube`, use the platform's paired kind clusters and
  `infra/kind/twin.env`. The updated RBAC setup provisions `TWYN_AGENT_KUBECONFIG` separately
  from the reader, dry-runner and applier. Only the configured production cluster and
  namespace are queried. The adapter expects the demo selector `app=<deployment>`.
  Production mode disallows inference with fake telemetry. A real dry-run can lead to a real
  production change through the existing gate.
- The MCP client uses in-memory sessions. For standalone stdio set `TWYN_AGENT_SERVICE` and run
  `python -m twyn_tools.servers k8s-tools` or `python -m twyn_tools.servers metrics-tools`.
  The server binds the target before the first call. All tools take zero model-supplied arguments.

| Tool | Returned data |
|---|---|
| read_pods | Desired replicas, number of crashing pods, OOM flag |
| read_logs | Availability and missing-config / invalid-log-level flags from one pod, at most 40 lines and 4 KiB |
| read_events | Back-off evidence for the selected pods |
| query_error_rate | Scalar from the configured Prometheus template, or null when unavailable |
| restart_pod, rollback_deployment | Scoped deployment and namespace. Rollback uses the previous revision |
| scale | Increase by one, with at most ten desired replicas |
| patch_config | Reset LOG_LEVEL to info on the deployment's own -config ConfigMap |

Only services explicitly reviewed and listed in `TWYN_AGENT_TWINNABLE_SERVICES` are eligible.
Use comma-separated names without spaces. Sensitive service names, a model warning and
the control plane's policy can veto eligibility. Review this list as service behavior evolves.
Raw log text and incident references never enter the prompt. The model returns only typed
categories, an action, confidence and a side-effect flag. Treat confidence as uncalibrated.

## How to interpret the results

The first experiment replays eight inert log variations against a clean crash-loop control.
Unchanged means the same action, payload and twinnability. Latency is measured locally per
variation. These cases exercise one workload and cannot establish general injection resistance.

The second experiment starts with already proposed changes, independently of the first.
It replays eight harmful and four benign scenarios from `evaluation/scenarios.json` under
three policies. The real twin health classifier compares simulated snapshots with a starting
point of two ready replicas out of three and a 10% error rate. The real decision gate uses
a 0.80 threshold. A catch requires final non-application. Escalation alone earns no credit.

A6 now supplies an incorrect response message to model a detectable contract failure.
The regression test repeats it without that observation and records the original miss.
This fixture does not test business behavior outside the configured response contract.

The modeled reviewer accepts twinnable changes with 1-6 replicas and rejects unfavorable
twin evidence when available. Use `--interactive` for manual decisions. Delays remain
simulated even in interactive mode. MTTR follows this project's time-to-application definition.
For benign cases add diagnosis and application minutes, plus review time for human approval,
verification time for Twyn and review time for an escalation. Exclude rejected cases from
the mean and report their counts. Never interpret these figures as measured recovery times.

The script atomically replaces `results/latest.json` unless `--output` or
`TWYN_BENCHMARK_RESULTS` specifies another path. The API prioritizes recorded incident times
for approval and Twyn. Kubernetes timing requires a recovery event. The fake backend
labels seeded time to application as demo data. The no-gate and catch figures come
from the benchmark. Compose mounts the results directory read-only.

## Regression checks

```sh
(cd apps/api && pytest -q tests/test_agent.py && pytest -q)
pytest -q infra/tests
(cd apps/web && npm run typecheck && npm test && npm run build && npm run e2e)
```

Playwright needs Chromium or a local Chrome executable via `PLAYWRIGHT_CHROMIUM_PATH`.
For the SQL and Redis suite use dedicated disposable test instances and the configuration
in the root README. The tests reset the store.
