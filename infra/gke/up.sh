#!/usr/bin/env bash
# Deploy the Twyn demo onto the two GKE clusters made by infra/terraform/gke: the same
# workloads, Prometheus, traffic, twin isolation and scoped accounts as infra/kind/up.sh.
#
#   cd infra/terraform/gke && terraform apply ...      # the clusters (see README.md there)
#   infra/gke/up.sh                                     # everything on them
#   infra/gke/port-forward.sh &                         # Prometheus on localhost:9091 / :9092
#
# Reads the cluster names, location and the twin's control-plane range from Terraform's
# outputs unless PROD_CONTEXT, TWIN_CONTEXT and TWIN_CONTROL_PLANE_CIDR are set.
set -euo pipefail

HERE=$(cd "$(dirname "$0")" && pwd)
K8S="$HERE/../k8s"
TF="$HERE/../terraform/gke"

out() { terraform -chdir="$TF" output -raw "$1"; }

if [[ -z "${PROD_CONTEXT:-}" || -z "${TWIN_CONTEXT:-}" ]]; then
  project=$(gcloud config get-value project 2>/dev/null)
  location=$(out location)
  [[ -n "$project" && -n "$location" ]] || { echo "set PROD_CONTEXT and TWIN_CONTEXT" >&2; exit 1; }
  for c in twyn-prod twyn-twin; do
    gcloud container clusters get-credentials "$c" --location "$location" --project "$project"
  done
  PROD_CONTEXT="gke_${project}_${location}_twyn-prod"
  TWIN_CONTEXT="gke_${project}_${location}_twyn-twin"
fi
CIDR=${TWIN_CONTROL_PLANE_CIDR:-$(out twin_control_plane_cidr)}

for ctx in "$PROD_CONTEXT" "$TWIN_CONTEXT"; do
  kubectl --context "$ctx" apply -f "$K8S/workloads/namespace.yaml"
  kubectl --context "$ctx" apply -f "$K8S/workloads/" -f "$K8S/monitoring/" -f "$K8S/traffic/"
done

# Only the twin is fenced in. The API server proxy reaches pods from the control-plane range.
kubectl --context "$TWIN_CONTEXT" apply -f "$K8S/twin-isolation/network-policies.yaml"
"$K8S/twin-isolation/allow-service-probes.sh" "$TWIN_CONTEXT" "$CIDR"

PROD_CONTEXT="$PROD_CONTEXT" TWIN_CONTEXT="$TWIN_CONTEXT" "$K8S/rbac/setup.sh"

for ctx in "$PROD_CONTEXT" "$TWIN_CONTEXT"; do
  for ns in production monitoring traffic; do
    kubectl --context "$ctx" -n "$ns" rollout status deploy --timeout=300s
  done
done

kubectl --context "$TWIN_CONTEXT" annotate namespace production --overwrite \
  "twyn.dev/synced-at=$(date -u +%Y-%m-%dT%H:%M:%S+00:00)"

cat <<MSG

Both GKE clusters are up. Next:

  infra/gke/port-forward.sh &
  infra/k8s/twin-isolation/check.sh "$TWIN_CONTEXT" "$PROD_CONTEXT"
  PROD_CONTEXT="$PROD_CONTEXT" TWIN_CONTEXT="$TWIN_CONTEXT" infra/k8s/rbac/check.sh
  cd apps/api && set -a && source ../../infra/kind/twin.env && source ../../infra/gke/twin.env && set +a
MSG
