# Twyn infrastructure: production, the digital twin and chaos

Owned by the platform track (Person 2 in [`docs/team/work-split.md`](../docs/team/work-split.md)).

```
infra/
├── kind/                     # Local clusters: twyn-prod and twyn-twin
│   ├── prod.yaml, twin.yaml  #   kind configs (Prometheus on localhost:9091 / :9092)
│   ├── up.sh, down.sh        #   create/delete both clusters and deploy everything
│   └── twin.env              #   env vars to run the API against them
├── k8s/
│   ├── workloads/            # Demo services in the `production` namespace (podinfo)
│   ├── monitoring/           # One Prometheus per cluster
│   ├── traffic/              # Synthetic traffic (users in prod, replay in the twin)
│   ├── rbac/                 # Twyn's seven accounts, setup.sh to create them, check.sh to prove them
│   └── twin-isolation/       # NetworkPolicies fencing in the twin + check.sh to prove it
├── chaos/inject.sh           # crashloop | oom | cpu | latency | heal
├── gke/                      # up.sh, port-forward.sh and twin.env for the GKE pair
├── terraform/gke/            # Production and twin as two GKE clusters; README has cost and access
└── tests/
    ├── test_infra.py         # Manifests, isolation rules and scripts; needs no cluster
    ├── test_chaos_and_cloud.py  # Chaos modes, the CI chaos step and the cloud setup; no cluster
    ├── e2e_dry_run.py        # Real dry-run against both clusters (runs in CI)
    ├── e2e_promotion.py      # Fixes reach production, are watched, and a bad one is rolled back (runs in CI)
    └── e2e_chaos.py          # Out of memory and CPU saturation, fixed through the twin (runs in CI)
```

## Run it locally

Needs Docker, [kind](https://kind.sigs.k8s.io/) v0.24 or later (its kindnet CNI enforces
NetworkPolicy) and kubectl.

```bash
infra/kind/up.sh                                # both clusters, workloads, Prometheus, isolation
infra/k8s/twin-isolation/check.sh               # prove the twin can't reach anything outside
infra/k8s/rbac/check.sh                         # prove each Twyn account can do its job and no more
infra/chaos/inject.sh crashloop user-auth-service   # break production

cd apps/api && pip install -e ".[twin]"
set -a && source ../../infra/kind/twin.env && set +a
python ../../infra/tests/e2e_dry_run.py        # or: uvicorn app.main:app --port 8000
python ../../infra/tests/e2e_promotion.py      # after it: repairs production, then undoes it
python ../../infra/tests/e2e_chaos.py          # breaks order-gateway (OOM, then CPU) and fixes it
```

**With `TWYN_TWIN_BACKEND=kube`, approved fixes change the production cluster.** With `fake`
they are only recorded.

`infra/kind/down.sh` deletes both clusters.

Without Docker you can still check the manifests, the isolation rules and the scripts:
`pip install -e "apps/api[dev]" && pytest infra/tests`.

## How the twin plugs into the API

The API talks to the twin only through three contracts in
[`apps/api/app/twin/contracts.py`](../apps/api/app/twin/contracts.py). `TWYN_TWIN_BACKEND`
chooses the implementation: `fake` (default, no cluster needed, the old simulated behaviour)
or `kube` (the real clusters).

| Contract | Used by | Real version (`kube`) |
|---|---|---|
| `DryRunner.run_dry_run(proposal, tfs) → DryRunResult` | `POST /api/v1/proposals/{id}/dry-run` | Copies the deployment and the ConfigMaps it uses from production to the twin so the twin shows the incident, watches it, applies the fix (restart, rollback, scale or patch config), waits for the rollout, watches again and classifies the result (`app/twin/outcome.py`) |
| `FidelitySource.sample() → FidelityInputs`, `resync()` | TFS loop, `POST /api/v1/twin/resync` | Traffic similarity from both Prometheus servers, config parity by comparing deployment specs and the ConfigMaps they use, data freshness from a lag metric or the last resync, stability from twin nodes and system pods |
| `ClusterReader` | `GET /api/v1/clusters/...` (read-only) | Nodes, deployments, pods and events of either cluster |

Rules the real twin follows:

- **Anything unmeasurable counts against trust.** No traffic data gives similarity 0, and no lag metric and no resync gives an hour of staleness, so a blind twin escalates instead of auto-promoting.
- **An unreachable twin never raises.** The dry-run returns `twin_unavailable` and the gate escalates.
- **A twin that never showed the incident can't vouch for a fix.** That's `inconclusive`, not `confirmed_fix`.
- **One dry-run per deployment at a time.**
- **A dry-run only reads production.** It rolls back to *production's* previous release, not the twin's, so both clusters get the same one.

## How a fix reaches production

After the gate passes (or a human approves), the control plane's Promotion Service takes the
deployment lock, writes the audit entry and calls `KubeProductionApplier`
([`app/twin/applier.py`](../apps/api/app/twin/applier.py)). It runs the same four actions as the
twin, with these rules:

- **Only what it manages.** The incident must be on `TWYN_PROD_CLUSTER` and the deployment in `TWYN_WORKLOAD_NAMESPACE`.
- **Only what was tested.** If the pod template, its ConfigMaps or the release to roll back to changed since the dry-run, the fix is refused. Restarts and scaling don't count. The dry-run leaves a fingerprint in the twin's `twyn-dry-runs` ConfigMap for this.
- **Undo first.** How to undo the fix is written to the Deployment (`twyn.dev/undo`) before anything changes, so a rollback works after an API restart and from any replica.
- **All or nothing.** A fix that fails halfway is undone.
- **A rollback never overwrites newer work.** If the deployment or the config changed since the fix, it is refused. Only the latest fix on a deployment can be undone.

A promotion counts as applied once Kubernetes accepts it. Then production is watched.

### Watching production after a fix

[`app/services/promotion_watch.py`](../apps/api/app/services/promotion_watch.py) measures the
deployment in production every 5 seconds for `TWYN_PROMOTION_WATCH_SECONDS` (120; 0 turns it
off), by the same definition of healthy as a dry-run:

| Production, at the end of the window | What happens |
|---|---|
| Steadily healthy | The incident becomes `resolved` (`promotion.verified`) |
| Unhealthy, unreachable or still changing | The fix is rolled back, the incident becomes `failed` and on-call is paged (`promotion.not_recovered`) |

- **Steady** means the last 30 seconds agree. The window is stretched by up to a minute to find out.
- **Set it longer than your slowest rollout.** A fix still rolling out at the end is undone.
- **The deployment stays locked meanwhile**, so another fix on it answers `409`. A person can still roll back.
- **It never overwrites newer work.** If someone deployed since the fix, the rollback is refused and the page says so.
- **It survives restarts.** Any replica picks up a watch that was cut off, for fixes under an hour old.
- **Missing error-rate data** prevents verification on the configured Kubernetes backend.

### Dry-run outcomes

| Before the fix | After the fix | Outcome |
|---|---|---|
| unhealthy | healthy | `confirmed_fix` |
| unhealthy | unhealthy, fewer ready pods or more errors | `made_worse` |
| unhealthy | unhealthy, no better | `no_effect` (`timed_out` if the rollout never finished) |
| healthy | healthy | `inconclusive` |
| healthy | unhealthy | `made_worse` |

Healthy means all replicas ready, no crashes or restarts, errors at or below 2%, and, when
`TWYN_POD_CPU_QUERY` is set and every container has a CPU limit, the busiest live pod below
90% of its CPU limit. The query returns one series per pod, and pods that have already gone
are ignored, so the last hot samples of a replaced release can't hide a working fix. Pods
younger than `TWYN_CPU_WARMUP_SECONDS` (50) don't count either, because their rate isn't
readable yet, and a dry-run waits that long after its rollout before measuring. A CPU-saturated service is throttled but keeps passing its probes, so without this
the twin would call it healthy and could never confirm its fix.
Kubernetes requires a completed rollout, the configured HTTP 200 JSON message and
a probe time of at most 1,000 ms. When configured, p99 latency must also meet that
limit. A failed sample during observation blocks automatic promotion.

## Twin isolation

[`k8s/twin-isolation/network-policies.yaml`](k8s/twin-isolation/network-policies.yaml) is
applied to the twin only: default deny in and out, then allow cluster DNS, traffic between twin
workloads, and scraping and replay traffic in. `check.sh` confirms that in-twin calls work and
that the internet (by IP and by name), the production API server and NodePorts, and the cloud metadata address
are all unreachable.

## Who may do what

Use a separate account for each job. `up.sh` runs [`k8s/rbac/setup.sh`](k8s/rbac/setup.sh), which
creates seven accounts and writes a kubeconfig for each to `~/.kube/twyn/`. `twin.env` points the
API at them.

| Account | Exists in | Can change | Used for |
|---|---|---|---|
| `twyn-agent` | production | nothing | Deployment, pod, pod log and event diagnostics limited to the workload namespace |
| `twyn-reader` | both | nothing | Cluster page, reading production for a dry-run, watching production after a fix |
| `twyn-dry-runner` | the twin | deployments, scale and ConfigMaps in `production`, and that namespace's annotations | dry-runs and resync |
| `twyn-applier` | production | deployment patch | release rollback |
| `twyn-restart` | production | deployment patch | restart |
| `twyn-scale` | production | scale and deployment patches | capacity changes and undo annotations |
| `twyn-config` | production | ConfigMap and deployment updates | reviewed configuration and restart |

- **None can read Secrets, delete anything, or change another namespace.**
- **The dry-runner can't touch production.** Production doesn't know the account.
- **Tokens last 30 days.** Run `setup.sh` again to renew them. They are secrets: never commit them.
- **A missing file stops the API**, instead of quietly falling back to your own access. Unset credentials also stop the operation.
- **What this can't stop:** Kubernetes can't limit *which part* of a deployment an account changes. Whoever holds the applier's token could run any image in `production`, so guard it like a production password.

## Automatic intake

Use only with an isolated pair that you intend to change. Run the RBAC setup again after
upgrading. Load `infra/kind/twin.env` with shell auto-export and configure the API with
PostgreSQL, Redis, a random agent token and an Ollama model. Use a fresh database to
avoid mixing old demo users with the live pairing. In the API environment set

```sh
export TWYN_AGENT_MODE=ollama TWYN_RUN_SIMULATOR=false TWYN_RUN_TFS=true
export TWYN_MONITOR_SERVICES=user-auth-service,payment-service
export TWYN_AGENT_TWINNABLE_SERVICES=user-auth-service
export TWYN_AUTO_EVALUATE=true
```

Both monitoring and automatic evaluation are opt-in. Automatic evaluation authorizes
**real changes** when the policy and evidence permit them. Start the API and web app,
sign in and resync once as an approver. In the isolated kind source run
`CONTEXT=kind-twyn-prod infra/chaos/inject.sh crashloop user-auth-service`.
Follow the incident in the dashboard through the verified recovery event.

Polling samples crash state, CPU and errors. The default 0.18 core threshold targets
the demo's 200m CPU limit. One signal per deployment generation and service creates
one incident. For recurring events on an unchanged revision, submit a distinct
`alertId` to the authenticated incidents endpoint. Retry concurrent deliveries on 409.
PostgreSQL stores accepted incidents. Short-lived faults between polls can be missed.
Review CPU evidence under Approvals and supply a reviewed proposal via the API or
cancel remediation once triaged. Sensitive actions always require human review.

Configure `TWYN_RESPONSE_CONTRACTS` as a JSON map from service to expected message
and scope the service proxy Role to the same targets. Extend checks before using
other protocols or business invariants. With no `TWYN_DATA_LAG_QUERY`, freshness
is time since the last sync. Configure actual replica lag for workloads with data.
The API uses private MCP tools bound to preselected operations and per-action credentials.
Kubernetes RBAC still permits deployment changes beyond individual fields. Use admission
controls and separate execution services where process isolation is required.

## Cloud preparation

The [GKE module](terraform/gke/main.tf) defines production and the twin as two GKE clusters
on separate VPCs with private nodes, Cloud NAT for image pulls and Dataplane V2 for
NetworkPolicy. By default they are zonal with two e2-standard-2 nodes each, about $0.30 to
$0.40 an hour. [`infra/gke/up.sh`](gke/up.sh) deploys the same workloads, monitoring,
isolation and accounts as the kind setup, and the same e2e scripts run against it. The
[module's README](terraform/gke/README.md) has the access needed, the cost breakdown and the
bring-up and teardown steps. Validate actual isolation with `check.sh` before connecting a source.

The manual [release workflow](../.github/workflows/release.yml) requires main, successful
CI and the production GitHub environment. Configure required reviewers, `API_URL`
(HTTPS origin), `RELEASE_CONTEXT` and the environment secret `RELEASE_KUBECONFIG_BASE64`
for a reachable control-plane cluster. Grant release access only to the existing
`twyn-system/twyn-api` and `twyn-system/twyn-web` Deployments with containers named
`api` and `web`, ports 8000 and 8080, readiness probes, CORS and GHCR pull access.
It builds SHA-tagged images and attempts to restore previous images after a rollout
failure. Test this in staging with migrations and restore procedures before production.

## Production bootstrap

Provision PostgreSQL and Redis with backups, a verified restore procedure and restricted
network access. Use TLS for both connections and for browser and identity-provider endpoints.
Configure `TWYN_ENV=production`, `TWYN_SEED_DEMO=false`, `TWYN_DB_AUTO_MIGRATE=false`,
`TWYN_DATABASE_URL`, `TWYN_REDIS_URL`, `TWYN_SECRET_KEY`, `TWYN_TWIN_BACKEND=kube`
and the scoped kubeconfigs. Set `TWYN_ATTESTATION_KEY_FILE` and `TWYN_ANCHOR_FILE`
as described in the [control-plane operations guide](../docs/ops/control-plane.md).
The API requires an initialized policy and a positive post-promotion watch duration.

Run the candidate's `python -m app.cli migrate` as a separate release step. PostgreSQL
serializes concurrent migration invocations. Review schema compatibility with the prior
image before rolling out because restoring containers leaves the migrated schema in place.
On an empty database, provide a reviewed policy JSON to
`python -m app.cli initialize-policy POLICY.json`. The file uses the same fields as GET
`/api/v1/policies`. Initialize only once, and use the policy API for later changes.

The release script checks rollout readiness and verifies restoration of the prior image
references when a release fails. Publish immutable image references if you need an exact
rollback. Exit code 1 means the deployment failed and restoration passed. Exit code 2
means restoration also failed and requires operator intervention.

### Stateful and application checks

The object form of `TWYN_RESPONSE_CONTRACTS` sets a relative GET path, a dot-separated JSON
field, an expected string, integer or boolean, and a latency budget in milliseconds. The
legacy string remains shorthand for the root endpoint with a matching `message` field.

```json
{"orders":{"path":"health/business","field":"checks.canRead","equals":true,"max_latency_ms":350}}
```

The twin and recovery watcher require HTTP 200. Both check response time and also check
p99 when a p99 query is configured. The endpoint must be read-only and scoped by the
service proxy Role.

For a data-bearing pairing, set `TWYN_MAX_DATA_LAG_SECONDS` below 3600 with
`TWYN_DATA_LAG_QUERY`. The decision and application checks require measured lag below
the configured budget regardless of the weighted score. Use a continuously emitted
heartbeat that travels with the sanitized data. The PromQL expression should return one
value in seconds and exclude stale export samples. Verify that paused replay, exporter
loss and invalid metrics block automated changes in the intended environment.

Configure `TWYN_PAGER_WEBHOOK_URL` to the approved receiver. An overdue escalation is
recorded as delivered after HTTP acknowledgement. Multiple workers share a database
claim that expires after 60 seconds. Receivers should deduplicate the stable
`Idempotency-Key` when a worker exits or a response times out after delivery.

On multi-node kind, the bootstrap also allows the twin control-plane IP to reach only
the three reviewed demo services on TCP 9898 so Kubernetes service proxy checks can
reach pods on another node. Run the isolation probes again after changing these rules.
For GKE, confirm the observed source address and network policy enforcement in staging
before admitting probe traffic.
