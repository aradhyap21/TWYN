#!/usr/bin/env bash
# Ask both clusters what each of Twyn's accounts may do, and fail if it is more or less than it
# should be. Run infra/k8s/rbac/setup.sh first.
set -euo pipefail

PROD=${PROD_CONTEXT:-kind-twyn-prod}
TWIN=${TWIN_CONTEXT:-kind-twyn-twin}
OUT=${OUT:-$HOME/.kube/twyn}
fail=0

report() {  # report <ok?> <text>
  if [[ $1 == 1 ]]; then echo "ok    $2"; else echo "FAIL  $2"; fail=1; fi
}

can() {  # can <yes|no> <account> <context> <verb> <resource> [namespace]
  local want=$1 account=$2 ctx=$3 verb=$4 what=$5 ns=${6:-production} got
  # A slash in the positional argument means a named resource, not a subresource.
  local resource=("${what%%/*}")
  if [[ $what == */* ]]; then resource+=("--subresource=${what#*/}"); fi
  # can-i exits 1 for "no"; anything that isn't a plain yes or no is a failure.
  got=$(kubectl --kubeconfig "$OUT/$account.yaml" --context "$ctx" -n "$ns" \
    auth can-i "$verb" "${resource[@]}" 2>/dev/null | tail -n1) || true
  report "$([[ $got == "$want" ]] && echo 1 || echo 0)" \
    "$account on $ctx: $verb $what in $ns: ${got:-no answer} (want $want)"
}

for c in "$PROD" "$TWIN"; do
  can yes reader "$c" list pods kube-system
  can yes reader "$c" get configmaps
  can no reader "$c" patch deployments.apps
  can no reader "$c" patch configmaps
  can no reader "$c" get secrets
  can no reader "$c" get configmaps kube-system
done

can yes agent "$PROD" get deployments.apps
can yes agent "$PROD" list pods
can yes agent "$PROD" list events
can yes agent "$PROD" get pods/log
can no agent "$PROD" get pods/log kube-system
can no agent "$PROD" patch deployments.apps
can no agent "$PROD" get secrets

can yes dry-runner "$TWIN" patch deployments.apps
can yes dry-runner "$TWIN" update configmaps
can no dry-runner "$TWIN" patch deployments.apps kube-system
can no dry-runner "$TWIN" delete deployments.apps
can no dry-runner "$TWIN" get secrets
can no dry-runner "$TWIN" delete networkpolicies.networking.k8s.io

can yes applier "$PROD" patch deployments.apps
can no applier "$PROD" patch deployments.apps/scale
can no applier "$PROD" patch configmaps
can yes scale "$PROD" patch deployments.apps/scale
can no scale "$PROD" patch configmaps
can yes config "$PROD" patch configmaps
can no config "$PROD" patch deployments.apps/scale
can yes restart "$PROD" patch deployments.apps
can no restart "$PROD" patch configmaps
can no restart "$PROD" patch deployments.apps/scale
can no applier "$PROD" patch deployments.apps kube-system
can no applier "$PROD" patch configmaps kube-system
can no applier "$PROD" create deployments.apps
can no applier "$PROD" delete deployments.apps
can no applier "$PROD" delete pods
can no applier "$PROD" create pods/exec
can no applier "$PROD" get secrets
can no applier "$PROD" create rolebindings.rbac.authorization.k8s.io

rejected() {  # rejected <account> <its cluster> <other cluster>: the other one doesn't know it
  local token said
  token=$(kubectl --kubeconfig "$OUT/$1.yaml" config view --raw --minify --context "$2" \
    -o 'jsonpath={.users[0].user.token}')
  said=$(kubectl --kubeconfig "$OUT/reader.yaml" --context "$3" --token "$token" \
    -n production get deployments 2>&1) || true
  report "$([[ -n $token && $said == *"must be logged in"* ]] && echo 1 || echo 0)" \
    "$1's token is refused by $3"
}
rejected dry-runner "$TWIN" "$PROD"
rejected applier "$PROD" "$TWIN"
rejected agent "$PROD" "$TWIN"

exit $fail
