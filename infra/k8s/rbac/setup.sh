#!/usr/bin/env bash
# Create Twyn's scoped accounts and write a kubeconfig for each to ~/.kube/twyn (or $OUT).
#
#   agent.yaml        production workload observations and logs only
#   reader.yaml       both clusters, read-only
#   dry-runner.yaml   the twin only
#   applier.yaml      production only
#
# infra/kind/up.sh runs this. The files hold tokens that last 30 days: run it again to renew
# them, and never commit them.
set -euo pipefail

HERE=$(cd "$(dirname "$0")" && pwd)
PROD=${PROD_CONTEXT:-kind-twyn-prod}
TWIN=${TWIN_CONTEXT:-kind-twyn-twin}
OUT=${OUT:-$HOME/.kube/twyn}
HOURS=${TOKEN_HOURS:-720}

for ctx in "$PROD" "$TWIN"; do kubectl --context "$ctx" apply -f "$HERE/reader.yaml"; done
kubectl --context "$TWIN" apply -f "$HERE/dry-runner.yaml"
kubectl --context "$PROD" apply -f "$HERE/probe.yaml"
sed 's/name: twyn-reader,/name: twyn-dry-runner,/' "$HERE/probe.yaml" | kubectl --context "$TWIN" apply -f -
kubectl --context "$PROD" apply -f "$HERE/applier.yaml"

kubectl --context "$PROD" apply -f "$HERE/agent.yaml"

umask 077
mkdir -p "$OUT"

field() { kubectl config view --raw --minify --context "$1" -o "jsonpath={.clusters[0].cluster.$2}"; }

write() {  # write <account> <context>...: a kubeconfig that reaches those clusters as the account
  local account=$1 clusters="" users="" contexts="" ctx server ca token
  shift
  for ctx in "$@"; do
    server=$(field "$ctx" server)
    ca=$(field "$ctx" certificate-authority-data)
    token=$(kubectl --context "$ctx" -n twyn-system create token "twyn-$account" --duration "${HOURS}h")
    [[ -n "$server" && -n "$ca" && -n "$token" ]] || { echo "could not get access to $ctx" >&2; exit 1; }
    clusters+="  - { name: $ctx, cluster: { server: \"$server\", certificate-authority-data: \"$ca\" } }"$'\n'
    users+="  - { name: $ctx, user: { token: \"$token\" } }"$'\n'
    contexts+="  - { name: $ctx, context: { cluster: $ctx, user: $ctx } }"$'\n'
  done
  # A new file each time, so an old one's looser permissions can't stick.
  rm -f "$OUT/$account.yaml"
  printf 'apiVersion: v1\nkind: Config\nclusters:\n%susers:\n%scontexts:\n%s' \
    "$clusters" "$users" "$contexts" >"$OUT/$account.yaml"
  echo "wrote $OUT/$account.yaml"
}

write reader "$PROD" "$TWIN"
write dry-runner "$TWIN"
for identity in applier scale restart config; do write "$identity" "$PROD"; done
write agent "$PROD"
