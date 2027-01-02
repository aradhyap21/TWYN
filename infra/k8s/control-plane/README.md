# Twyn's own control plane on Kubernetes

The Twyn API, highly available, autoscaled with KEDA and released blue/green. Owned by the
control plane track (Person 3 in [`docs/team/work-split.md`](../../../docs/team/work-split.md)).
How the API behaves with several replicas is in
[docs/ops/control-plane.md](../../../docs/ops/control-plane.md#running-several-replicas).

| File | What it holds |
|---|---|
| `config.yaml` | `twyn-api-config` (settings every replica shares) and the `twyn-anchor` volume |
| `api-blue.yaml`, `api-green.yaml` | The two slots. Identical apart from their name, `TWYN_SLOT` and size |
| `service.yaml` | `twyn-api` (the live slot), `twyn-api-preview` (the other), the service account, a disruption budget per slot |
| `keda.yaml` | The ScaledObject (2 to 10 replicas, on incident backlog and CPU) and its database credentials |

`infra/tests/test_control_plane.py` checks these files and runs the release script against a
stub `kubectl`: `pytest infra/tests/test_control_plane.py`.

## First install

Needs [KEDA](https://keda.sh/docs/latest/deploy/) 2.12 or later in the cluster, a Postgres and
a Redis the cluster can reach, and a storage class with `ReadWriteMany` for the anchor file.
The `twyn-system` namespace comes from `infra/k8s/rbac/reader.yaml`.

```bash
kubectl apply -f infra/k8s/rbac/reader.yaml          # the twyn-system namespace

# Secrets: never commit them.
kubectl -n twyn-system create secret generic twyn-api-secrets \
  --from-literal=TWYN_SECRET_KEY="$(openssl rand -hex 32)" \
  --from-literal=TWYN_DATABASE_URL='postgresql://twyn:...@db:5432/twyn?sslmode=require' \
  --from-literal=TWYN_REDIS_URL='rediss://...@redis:6379/0' \
  --from-literal=TWYN_AGENT_TOKEN="$(openssl rand -hex 32)" \
  --from-literal=TWYN_CORS_ORIGINS='https://twyn.example.com'
kubectl -n twyn-system create secret generic twyn-kubeconfigs --from-file="$HOME/.kube/twyn/"
python -m app.cli new-signing-key --out ./keys      # from apps/api
kubectl -n twyn-system create secret generic twyn-attestation --from-file=attestation.key=./keys/attestation.key
kubectl -n twyn-system create secret generic twyn-keda-db \
  --from-literal=connection='postgresql://twyn_keda:...@db:5432/twyn?sslmode=require'

kubectl apply -f infra/k8s/control-plane/
kubectl -n twyn-system exec deploy/twyn-api-blue -- python -m app.cli migrate
kubectl -n twyn-system exec deploy/twyn-api-blue -- python -m app.cli initialize-policy
```

The KEDA role needs only `GRANT SELECT ON incidents TO twyn_keda`. The kubeconfigs come from
`infra/k8s/rbac/setup.sh`; their tokens last 30 days, so renew the secret with them. Put an
Ingress (or a cloud load balancer) in front of `twyn-api`, and keep WebSocket idle timeouts
above a few minutes, since the live feed stays open.

## Releasing

```bash
infra/release/bluegreen.sh <context> <api-image@sha256:...> <web-image@sha256:...>
```

| Step | If it fails |
|---|---|
| New image on the idle slot, scaled to the live slot's size, rolled out | Idle slot back to zero and its old image; production untouched; exit 1 |
| `python -m app.cli migrate` from the idle slot (`TWYN_RELEASE_MIGRATE=false` skips) | The same |
| The idle slot answers `/readyz` as itself through `twyn-api-preview`, `TWYN_RELEASE_CHECKS` (5) times | The same |
| ScaledObject, then `twyn-api`, then `twyn-api-preview` switched; every endpoint must be a new pod and answer as the new slot | Switch back to the old slot; exit 1 |
| The web's image updated and rolled out | Web's old image back, switch back; exit 1 |
| `TWYN_RELEASE_BAKE_SECONDS` (120) watching the new slot | Switch back; exit 1 |
| The old slot scaled to zero | Released; exit 0 |

Exit 2 means switching back failed as well: look at both slots at once. To return to the
previous release later, `bluegreen.sh <context> --switch-back` scales the other slot up (it
still has the previous image) and switches to it.

The release workflow uses this script when the `RELEASE_STRATEGY` repository variable is
`bluegreen`; otherwise it keeps the rolling update of `infra/release/rollout.sh`.

## What both slots share

Both slots use one database, one Redis, one signing key and one anchor file, and while both
run, both do background work (each job is claimed in the database, so it runs once). Leader-only
loops run on whichever replica holds the lease, in either slot. So a release must not change the
meaning of anything the previous release reads: migrations add first and remove a release later.
