#!/usr/bin/env bash
# Break a production deployment the way real incidents do, so the whole Twyn loop can be
# tested end to end (diagnose, dry-run in the twin, TFS, gate, promote or escalate).
#
#   infra/chaos/inject.sh crashloop <deployment>   bad release: the new version exits at start
#   infra/chaos/inject.sh oom       <deployment>   new version leaks memory past its limit
#   infra/chaos/inject.sh cpu       <deployment>   new version saturates its CPU limit
#   infra/chaos/inject.sh latency   <deployment>   new version answers every request in 400-900 ms
#   infra/chaos/inject.sh heal      <deployment>   roll back (what a confirmed fix should do)
#
# Each fault ships as a new revision, so ``rollback_deployment`` is the fix the twin should
# confirm. Targets production unless CONTEXT is set (default kind-twyn-prod).
set -euo pipefail

MODE=${1:?usage: inject.sh crashloop|oom|cpu|latency|heal <deployment>}
DEP=${2:?deployment name}
CTX=${CONTEXT:-kind-twyn-prod}
NS=${NAMESPACE:-production}
k() { kubectl --context "$CTX" -n "$NS" "$@"; }

cmd() {  # replace the container command with a JSON array
  k patch deployment "$DEP" --type=json \
    -p "[{\"op\":\"replace\",\"path\":\"/spec/template/spec/containers/0/command\",\"value\":$1}]"
  k annotate deployment "$DEP" --overwrite "kubernetes.io/change-cause=chaos: $MODE"
}

case "$MODE" in
  crashloop)
    cmd '["sh","-c","echo \"fatal: config key DATABASE_URL missing\" >&2; exit 1"]' ;;
  oom)
    cmd '["./podinfo","--port=9898","--level=info","--stress-memory=512"]' ;;
  cpu)
    cmd '["./podinfo","--port=9898","--level=info","--stress-cpu=4"]' ;;
  latency)
    # Probes are delayed too. Staying under their 1 s timeout keeps the pods up and ready,
    # so this is a slow service rather than a crash loop.
    cmd '["./podinfo","--port=9898","--level=info","--random-delay=true","--random-delay-min=400","--random-delay-max=900","--random-delay-unit=ms"]' ;;
  heal)
    k rollout undo deployment "$DEP" ;;
  *)
    echo "unknown mode $MODE" >&2; exit 2 ;;
esac
echo "$MODE -> $CTX/$NS/deployment/$DEP"
