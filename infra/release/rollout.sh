#!/usr/bin/env bash
# Roll out the API and web to existing Twyn deployments in the selected environment.
set -euo pipefail

context=${1:?Supply a Kubernetes context}
api_image=${2:?Supply the API image reference}
web_image=${3:?Supply the web image reference}
namespace=${TWYN_RELEASE_NAMESPACE:-twyn-system}
timeout=${TWYN_RELEASE_TIMEOUT:-5m}
rollout_started=()

kube() { kubectl --context="$context" -n "$namespace" "$@"; }

image_of() {
  local app=$1
  kube get "deployment/twyn-$app" -o "jsonpath={.spec.template.spec.containers[?(@.name=='$app')].image}"
}

prior_api=$(image_of api)
prior_web=$(image_of web)
if [[ -z "$prior_api" || -z "$prior_web" ]]; then
  echo "Both existing workload images are required." >&2
  exit 1
fi

restore() {
  local app prior failed=0
  for app in "${rollout_started[@]}"; do
    prior=$prior_api
    if [[ "$app" == web ]]; then prior=$prior_web; fi
    kube set image "deployment/twyn-$app" "$app=$prior" || failed=1
  done
  for app in "${rollout_started[@]}"; do
    prior=$prior_api
    if [[ "$app" == web ]]; then prior=$prior_web; fi
    kube rollout status "deployment/twyn-$app" --timeout="$timeout" || failed=1
    [[ "$(image_of "$app")" == "$prior" ]] || failed=1
  done
  if [[ $failed == 0 ]]; then
    echo "Previous images restored and rollouts verified." >&2
  else
    echo "Rollback verification failed. Inspect both deployments." >&2
  fi
  return "$failed"
}

deploy() {
  local app=$1 image=$2
  rollout_started+=("$app")
  kube set image "deployment/twyn-$app" "$app=$image" &&
    kube rollout status "deployment/twyn-$app" --timeout="$timeout" &&
    [[ "$(image_of "$app")" == "$image" ]]
}

if deploy api "$api_image" && deploy web "$web_image"; then
  echo "API and web rollouts verified."
else
  restore || exit 2
  exit 1
fi
