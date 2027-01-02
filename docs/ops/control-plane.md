# Control plane: how it runs and what it guarantees

This is the Person 3 track of the [work split](../team/work-split.md): the API's storage,
event bus, sign-in, the Promotion Service and the PRD edge cases.

## Running it

| Setting | Unset (default) | Set |
|---|---|---|
| `TWYN_DATABASE_URL` | In-memory store, nothing persists | Postgres (`postgresql://user:pass@host:5432/db`). Alembic migrations run at startup unless `TWYN_DB_AUTO_MIGRATE=false` |
| `TWYN_REDIS_URL` | In-process event bus: one API replica only | Redis pub/sub: any number of replicas share the live feed |
| `TWYN_PAGER_WEBHOOK_URL` | Overdue escalations are logged, audited and sent to the live feed | Also POSTed to this URL (a Slack incoming webhook, or anything that accepts JSON) |
| `TWYN_ATTESTATION_KEY_FILE` | Agent-BOMs are signed with a key that is lost when the API stops | Signed with this Ed25519 key, so they can be verified later |
| `TWYN_ANCHOR_FILE` | Anchor points are kept in memory | Appended to this file. Keep it away from the database |
| `TWYN_AGENT_TOKEN` | The agent must sign in as an approver or admin | The agent sends it as `X-Twyn-Agent-Token` |

`docker-compose up` sets the first two. To run migrations by hand:
`cd apps/api && TWYN_DATABASE_URL=... alembic upgrade head`.

In production (`TWYN_ENV=production`) the API refuses to start with the development
secret key, with demo seeding on, or without the two attestation files, and refuses to reset the store.

`python -m app.cli new-signing-key --out <folder>` makes the key pair and prints both attestation
settings. Every replica needs the same key and the same anchor file. Never commit
`attestation.key`; give `attestation.pub` to whoever checks the log.

## Guarantees

**The audit log is append-only.** The store has no update or delete for audit entries,
and in Postgres a trigger refuses `UPDATE` and `DELETE` on `audit_entries`. For defence in
depth, run the API as a database role that has only `INSERT` and `SELECT` on that table.

**Tampering with it shows.** Every audit entry holds the SHA-256 hash of the one before it, and
every promotion leaves a signed Agent-BOM. See [Checking the log](#checking-the-log).

**Nothing reaches production without a valid decision.** Every change goes through
`app/services/promotion.py`: automatic promotion after a dry-run, human approval, admin
override and rollback. Before it changes anything it:

1. Re-checks the decision. A system decision must point at the proposal's latest dry-run,
   that dry-run must have confirmed the fix, and the decision gate must still pass on that
   evidence. A human decision (approval or override) is the human gate, but an override to
   production still needs a dry-run of the same fix. A decision can only be promoted once.
2. Takes the deployment lock (`cluster/namespace/deployment`). A dry-run takes it when it
   starts and keeps it until the gate's promotion has finished, so two fixes can't change
   the same deployment at once. A busy deployment answers `409` and names the holder.
   Locks expire after `TWYN_DEPLOYMENT_LOCK_SECONDS` (600) if a replica dies holding one.
3. Writes the `promotion.started` audit entry. If that write fails, the promotion is
   refused with `503` and production is not touched.
4. For a promotion, signs an Agent-BOM, stores it and anchors it. If any of that fails, the
   promotion is refused with `503` and production is not touched.
4. Hands the change to the `ProductionApplier`. By default `RecordOnlyApplier` records the
   promotion without changing a cluster. With `TWYN_TWIN_BACKEND=kube`, the API installs
   `KubeProductionApplier` at startup, which changes the production cluster (its rules are in
   [infra/README.md](../../infra/README.md#how-a-fix-reaches-production)). It is the only part
   of Twyn whose cluster account can change production. If it fails or
   refuses, the promotion is stored as `failed`.

If an approval's promotion is refused, the decision goes back to `escalated`.

With real clusters, production is watched after each fix. If it doesn't recover, the fix is
rolled back through the Promotion Service, the incident becomes `failed` and on-call is paged;
if it does, the incident becomes `resolved`. See
[infra/README.md](../../infra/README.md#watching-production-after-a-fix).

**The gate fails closed.** A twin whose fidelity was never measured scores 0 and escalates.
The policy's blocked action types are read when the gate decides, so they also cover proposals
already waiting. Weights must add up to 1. Cancelling an incident stops its dry-run from
promoting, and rejects a fix that is waiting for approval.

**Escalations past their SLA page on-call once.** The SLA worker checks every
`TWYN_SLA_CHECK_SECONDS` (30) for escalated decisions older than the policy's
`escalationSlaMinutes`. Each is paged exactly once, even with several replicas.

## Sign-in

- Passwords are hashed with scrypt. Demo users get `TWYN_DEMO_PASSWORD` (`demo-password`).
- Every token has an id. `POST /auth/logout` revokes it on every replica and closes that
  session's live-feed sockets; `POST /auth/refresh` retires the old token.
- The WebSocket feed needs a token, sent as the subprotocol pair
  `new WebSocket(url, ["twyn.bearer", token])` (or `?token=` for simple clients). Without
  one it closes with code `4401`.
- Users only see incidents, proposals, decisions, promotions, clusters and live events
  for their own clusters (`User.clusters`; `"*"` means all). Others answer `404`.
- Twin resync and dry-runs need the approver or admin role.
- Opening an incident (`POST /incidents`) needs the `X-Twyn-Agent-Token` header (alert
  webhooks and the agent) or a signed-in approver or admin, on one of their clusters.
- A deactivated user is refused at once, on every token they hold. Resetting a password,
  changing your own, or deactivating someone ends all of that user's sessions.

## Users and the first admin

Production seeds no users. Create the first admin from a shell that can reach the database
(the same `TWYN_DATABASE_URL` as the API), then add everyone else on the **Users** page:

```bash
cd apps/api
python -m app.cli create-user --username ops@example.com --display-name "Ops" \
    --role admin --clusters '*' --generate-password    # prints the password once
python -m app.cli set-password --username ops@example.com --password-stdin < pw.txt
python -m app.cli list-users
```

`--sso-only` creates an account with no password, for someone who signs in through SSO.
On the Users page an admin adds users (with a generated password shown once), changes
roles and clusters, resets passwords and deactivates accounts. Every change is in the audit
log under `user`. An admin cannot remove their own admin role, and the last active admin
cannot be deactivated or demoted. Anyone can change their own password (the key button
beside their name). Passwords need at least 12 characters.

## Single sign-on (OpenID Connect)

Any OpenID Connect provider works (Okta, Entra ID, Google Workspace, Keycloak, Auth0...).
Register Twyn as a web application with the redirect URI
`https://<api-host>/api/v1/auth/sso/callback`, then set:

| Variable | Meaning |
|---|---|
| `TWYN_OIDC_ISSUER` | The provider's issuer URL. Its `/.well-known/openid-configuration` must name the same issuer. |
| `TWYN_OIDC_CLIENT_ID`, `TWYN_OIDC_CLIENT_SECRET` | From the provider (the secret may be empty for a public client). |
| `TWYN_OIDC_REDIRECT_URI` | The callback above (default `http://localhost:8000/api/v1/auth/sso/callback`). |
| `TWYN_WEB_URL` | Where the dashboard is served; the callback sends the browser back there (default: the first CORS origin). |
| `TWYN_OIDC_PROVIDER_NAME` | Shown on the button, as "Continue with ...". |
| `TWYN_OIDC_ROLE_CLAIM` | The claim that lists the person's groups (default `groups`). |
| `TWYN_OIDC_ADMIN_GROUPS`, `TWYN_OIDC_APPROVER_GROUPS` | Comma-separated groups that map to admin or approver. Anyone else is a viewer. |
| `TWYN_OIDC_DEFAULT_CLUSTERS` | Clusters a new SSO user sees (comma-separated, or `*`). |
| `TWYN_OIDC_ALLOWED_DOMAINS` | Only these email domains may sign in (comma-separated). The email must be verified. |
| `TWYN_OIDC_AUTO_CREATE` | `true` (default) adds people on first sign-in; `false` admits only accounts an admin made. |
| `TWYN_OIDC_SYNC_ROLES` | `true` (default) updates role and clusters from the groups at every sign-in. |

How it works: the API runs the authorization-code flow with PKCE. State, nonce and the PKCE
verifier travel in a signed, HttpOnly cookie scoped to `/api/v1/auth/sso` for ten minutes.
The ID token is checked against the provider's published keys (RS/ES/PS algorithms only),
for issuer, audience, expiry, nonce and `at_hash`. The browser then comes back to
`/login#sso_code=...`, and the dashboard trades that one-time code (valid 60 seconds, usable
once) for a normal Twyn session token. Accounts are linked by `issuer|sub`; an existing
account with the same username (the email) is linked on first sign-in, but only when
`TWYN_OIDC_ALLOWED_DOMAINS` is set. Without it that sign-in is refused, because anyone who can
choose their name at the provider could take the account over. A deactivated
account cannot sign in through SSO either.

## Metrics

- Bad-promotion rate and human interruptions come from live decisions and promotions.
- MTTR is measured from live incidents: from the incident opening to its fix being
  applied, split into fixes the gate promoted on its own and fixes a person approved.
- The no-gate MTTR and the attack catch rate can only come from the benchmark harness
  (Person 1). The API reads its results file, `benchmarks/results/latest.json` (or
  `TWYN_BENCHMARK_RESULTS`); its format is documented in `app/services/benchmarks.py`.
  Until that file exists the Metrics page says "not measured" instead of showing numbers.

## Dry-runs are background jobs

`POST /api/v1/proposals/{id}/dry-run` answers `202` with
`{proposalId, incidentId, status: "running", startedAt}`. The result arrives as
`dry_run.completed` and `decision.made` events and from
`GET /proposals/{id}/dry-run-result`. `?wait=true` runs it inline and returns the result.

## The agent interface (Person 1)

Both need `X-Twyn-Agent-Token` (or an approver or admin token), and the incident must be
`diagnosing`.

```http
POST /api/v1/incidents/{id}/diagnosis/steps
{"action": "Read pod logs", "observation": "OOMKilled x3", "reasoning": "Memory limit too low"}

POST /api/v1/incidents/{id}/proposals
{"rootCause": "...", "confidence": 0.86, "actionType": "rollback_deployment",
 "actionPayload": {"deployment": "payment-service"}, "twinnable": true}
```

Each step is broadcast as `diagnosis.step` and appears live on the incident page. The
proposal moves the incident to `proposal_ready`. Policy can only make a proposal less
twinnable: an action type in `nonTwinnableActionTypes` is never twinnable.

## Running several replicas

Any number of API replicas can share one Postgres and one Redis. The two-replica test
(`apps/api/tests/test_replicas.py`, run in CI on Postgres and Redis) starts two real API
processes together on an empty database and checks what must hold across them:

- **Startup.** Migrations take a Postgres advisory lock, and demo seeding takes the `seed`
  lock (`store.exclusive`), so replicas starting together migrate and seed once.
- **Sessions and the live feed.** A token from one replica works on all of them, logout on one
  ends it on all of them, and a WebSocket on one receives events caused through another.
- **Failed sign-ins** are counted in the database (`login_failures`), so the limit of 10 in
  15 minutes holds however many replicas the guesses are spread over.
- **Work that must happen once.** Dry-runs, diagnoses, post-promotion watches and SLA pages each
  take an expiring claim in the store, so whichever replica gets there first does it. The
  periodic TFS sampler and the demo simulator run on one replica only: the leader, which holds
  the `leader:simulator` lease and renews it on every tick (`app/core/replica.py`). If it stops,
  another replica takes over within 45 seconds; a clean shutdown hands the lease over at once.

Each reply carries `X-Twyn-Replica` (the pod name on Kubernetes, or `TWYN_REPLICA_ID`), and
`/readyz` names the replica and its blue/green slot.

`infra/tests/e2e_control_plane.py` follows one alert through two replicas (agent, dry-run in the
simulated twin, decision, promotion, the live feed on the other replica, and `twyn-verify` on the
result). CI runs it on every pull request.

To try it locally, three replicas behind nginx:
`docker compose -f docker-compose.yml -f docker-compose.replicas.yml up --build`.

## Load testing

`benchmarks/load/loadtest.py` puts dashboard users, alert traffic and live-feed clients on the
API at once, and checks the result against `benchmarks/load/slo.json`:

```bash
python benchmarks/load/loadtest.py --profile smoke       # 5 users, 15 s: a quick trial
python benchmarks/load/loadtest.py --profile standard --out benchmarks/results/load.json
python benchmarks/load/loadtest.py --base-url http://a:8000,http://b:8000 --users 100 --duration 300
```

| Profile | Users | Live-feed clients | Alerts/s | Seconds |
|---|---|---|---|---|
| `smoke` | 5 | 2 | 0.5 | 15 |
| `standard` | 50 | 20 | 2 | 120 |
| `stress` | 200 | 100 | 10 | 300 |

Each user signs in once and then loops over the dashboard's reads (incidents, approvals,
audit log, twin status, metrics) with about a second between requests. Alerts open incidents
with the agent token (`--agent-token`, or an admin session without one), which exercises the
write path: intake locks, audit entries and events. Each live-feed client connects to a
different replica from the one an alert went to, and times how long the new incident takes to
reach it through Redis.

The report gives p50, p95 and p99 per endpoint, reads and writes, the error rate, requests per
second, live-feed delivery and how requests were spread over replicas. It exits 1 if a target is
missed and 2 if it could not run. The targets in `slo.json` are Twyn's own (the PRD only asks for
"bounded latency"): reads p95 under 300 ms and p99 under 1 s, opening an incident p95 under
800 ms, fewer than 1% errors, and live-feed delivery p95 under 1 s with under 1% missed.

CI runs the `smoke` profile against two replicas on every pull request. The `standard` and
`stress` profiles are for a deployed environment.

## Autoscaling (KEDA)

On Kubernetes the live slot of the API scales with KEDA between 2 and 10 replicas
(`infra/k8s/control-plane/keda.yaml`), on whichever of two signals asks for more:

- **Backlog:** one replica per 4 incidents being diagnosed, dry-run or watched after a fix,
  read from Postgres with a read-only role (`twyn_keda`, `SELECT` on `incidents` only).
- **CPU** above 70%, for dashboard and live-feed traffic.

It scales up by at most 2 pods every 30 seconds, and down by 1 pod every 2 minutes after 5 quiet
minutes, because a replica that goes away mid dry-run leaves that job to expire and be run again.

## Blue/green releases

The API runs as two Deployments, `twyn-api-blue` and `twyn-api-green`. The `twyn-api` Service
points at the live one and `twyn-api-preview` at the other. `infra/release/bluegreen.sh`
releases a new image to the idle slot, runs the migrations once, checks the slot answers as
itself, then moves the KEDA ScaledObject and the Service to it. The old slot keeps running for
`TWYN_RELEASE_BAKE_SECONDS` (120) in case the new one has to be abandoned, then goes to zero.
`bluegreen.sh <context> --switch-back` returns to it later. Setup and the failure rules are in
[infra/k8s/control-plane/README.md](../../infra/k8s/control-plane/README.md).

Both slots share the database during the switch, so a migration must work with the release
before it: add tables and columns in one release, and drop what the old one used in the next.

## The audit log is partitioned by tenant

A tenant is a cluster. Each audit entry is in one tenant's hash chain (`tenant` in the entry),
or in the global chain if it is about users or policy. The store works out the tenant when it
writes the entry: from `after.cluster`, or from the incident, proposal, dry-run, decision or
promotion the entry is about or points at. Each chain starts from the all-zero hash.

- **Writes don't queue behind each other.** Appending takes a lock per tenant, not one for the
  whole log, so replicas writing for different clusters never wait on each other.
- **On Postgres the table is hash-partitioned by tenant** into 8 partitions (migration 0006).
  A cluster's entries are all in one partition. Every partition refuses `UPDATE`, `DELETE` and
  `TRUNCATE`, like the parent.
- **Nothing already written changed.** Entries from before 0006 became the start of the global
  chain with the same hashes, so Agent-BOMs and anchors that point at them still check out. A
  global entry is hashed exactly as before: it has no `tenant` field at all.
- **`twyn-verify` checks each chain on its own.** Every anchor written since 0006 also records
  the head of every tenant's chain (`auditHeads`), so cutting the end off any one of them shows,
  not only the chain of the promotion that wrote the anchor.

Going back past 0006 (`alembic downgrade 0005`) joins the chains into one again, which gives the
entries written since then new hashes: take a backup first.

## Known limits

- The SQL store uses synchronous SQLAlchemy calls inside async handlers. That is fine at
  this scale; move to the async engine if request latency shows it.
- A dry-run job lives in the replica that started it. If that replica restarts mid-run,
  the incident goes back to `proposal_ready` once the deployment lock expires
  (`TWYN_DEPLOYMENT_LOCK_SECONDS`): the API checks at startup and on every SLA-worker
  tick, and writes `dry_run.abandoned` to the audit log. Someone then runs it again.
- The anchor file must be on a volume every replica can append to (ReadWriteMany on
  Kubernetes). Appends from two replicas at the same instant are separate lines but can land in
  either order; `twyn-verify` does not depend on the order of anchor lines.

## Checking the log

An **Agent-BOM** records one promotion: what proposed the fix, the exact change, the dry-run
behind it (or none), the fidelity score, and who decided. It is signed with Ed25519 and holds the
hash of the record before it and of the promotion's audit entry. An **anchor** remembers, outside
the database, how far both logs had got. Today that is a file; a blockchain can take its place
behind `attestation.Anchor`.

```bash
cp anchor.jsonl anchor-copy.jsonl     # before the download, so it can't be ahead of it
curl -H "Authorization: Bearer $TOKEN" $API/api/v1/audit-log/bundle -o bundle.json
twyn-verify bundle.json --public-key attestation.pub --anchor anchor-copy.jsonl
```

It exits with 0 if the bundle is valid, 1 if it was tampered with and 2 if it can't be read. It
needs no network, database or running API.

What it does not cover:

- **Entries after the newest anchor.** Removing audit entries from the very end, written since the
  last promotion, leaves nothing to compare with until the next promotion anchors them.
- **Someone with the signing key and the anchor file.** They could write a new history.
- **Rollbacks and rejected fixes** are in the audit log but get no Agent-BOM of their own.
- **Entries from before the upgrade** are chained as they were at that moment.
- **Who proposed the fix is what the API saw.** With `TWYN_AGENT_MODE=ollama` the record names
  `twyn-agent`, its model and its tools. The rule-based `fixture` agent and the demo simulator are
  marked `simulated: true` and name no model. A fix typed in by a person names the operator. An agent
  that runs elsewhere with the agent token is recorded as `external-agent`, not identified.
