#!/usr/bin/env bash
# Blue/green release of the Twyn API, then a rolling update of the web dashboard.
#
#   infra/release/bluegreen.sh <context> <api-image> <web-image>
#   infra/release/bluegreen.sh <context> --switch-back      # return to the previous slot
#
# The API runs as two Deployments, twyn-api-blue and twyn-api-green (infra/k8s/control-plane).
# The twyn-api Service points at the live one. A release:
#   1. puts the new image on the idle slot and scales it to the live slot's size;
#   2. runs the database migrations once, from the idle slot (TWYN_RELEASE_MIGRATE=false skips);
#   3. checks the idle slot answers as itself through the twyn-api-preview Service;
#   4. switches twyn-api and the KEDA ScaledObject to it, and checks every endpoint moved;
#   5. updates the web and waits for it;
#   6. watches the new slot for TWYN_RELEASE_BAKE_SECONDS, then scales the old one to zero.
# A failure before the switch leaves production untouched. A failure after it switches back to
# the old slot, which is still running until step 6 ends.
#
# Migrations must work with both releases at once (add columns and tables; drop them a release
# later), because both slots share one database while the switch happens.
#
# Exit codes: 0 released, 1 failed and production is on the old release, 2 the switch back
# failed too: look at both slots now.
set -euo pipefail

context=${1:?Supply a Kubernetes context}
namespace=${TWYN_RELEASE_NAMESPACE:-twyn-system}
timeout=${TWYN_RELEASE_TIMEOUT:-5m}
bake=${TWYN_RELEASE_BAKE_SECONDS:-120}
migrate=${TWYN_RELEASE_MIGRATE:-true}
checks=${TWYN_RELEASE_CHECKS:-5}

kube() { kubectl --context="$context" -n "$namespace" "$@"; }

image_of() { # image_of <deployment> <container>
  kube get "deployment/$1" -o "jsonpath={.spec.template.spec.containers[?(@.name=='$2')].image}"
}

live=$(kube get service twyn-api -o 'jsonpath={.spec.selector.slot}')
case "$live" in
  blue) idle=green ;;
  green) idle=blue ;;
  *) echo "twyn-api does not point at a slot (blue or green): '$live'" >&2; exit 1 ;;
esac

point() { # point <service> <slot>
  kube patch service "$1" --type merge \
    -p "{\"spec\":{\"selector\":{\"app\":\"twyn-api\",\"slot\":\"$2\"}}}" >/dev/null
}

switch_to() { # switch_to <slot> <other>: send traffic and autoscaling to <slot>
  kube patch scaledobject twyn-api --type merge \
    -p "{\"spec\":{\"scaleTargetRef\":{\"name\":\"twyn-api-$1\"}}}" >/dev/null &&
    point twyn-api "$1" &&
    point twyn-api-preview "$2" &&
    kube annotate service twyn-api --overwrite "twyn.dev/live-slot=$1" >/dev/null
}

answers_as() { # answers_as <slot> <service>: every one of $checks requests answered by <slot>
  local i body
  for ((i = 0; i < checks; i++)); do
    body=$(kube exec "deployment/twyn-api-$1" -c api -- \
      curl -fsS --max-time 5 "http://$2.$namespace.svc/readyz") || return 1
    [[ "$body" == *"\"status\":\"ready\""* && "$body" == *"\"slot\":\"$1\""* ]] || return 1
  done
}

endpoints_on() { # endpoints_on <slot>: twyn-api has endpoints, all of them pods of <slot>
  local pods pod
  pods=$(kube get endpointslices -l kubernetes.io/service-name=twyn-api \
    -o 'jsonpath={.items[*].endpoints[*].targetRef.name}')
  [[ -n "$pods" ]] || return 1
  for pod in $pods; do [[ "$pod" == "twyn-api-$1-"* ]] || return 1; done
}

bring_up() { # bring_up <slot> <replicas>
  kube scale "deployment/twyn-api-$1" --replicas="$2" >/dev/null &&
    kube rollout status "deployment/twyn-api-$1" --timeout="$timeout"
}

size=$(kube get "deployment/twyn-api-$live" -o 'jsonpath={.spec.replicas}')
[[ "$size" =~ ^[0-9]+$ && "$size" -ge 2 ]] || size=2

switch_back() { # to the slot that was live when we started
  echo "Switching back to $live." >&2
  if bring_up "$live" "$size" && switch_to "$live" "$idle" && endpoints_on "$live"; then
    echo "Production is on the $live slot again." >&2
    return 0
  fi
  echo "Switching back to $live failed. Inspect twyn-api-blue and twyn-api-green now." >&2
  return 2
}

if [[ "${2:-}" == --switch-back ]]; then
  # Go back to the other slot, whatever image it still has. Its pods may be at zero.
  live_was=$live
  live=$idle idle=$live_was
  switch_back || exit 2
  kube scale "deployment/twyn-api-$idle" --replicas=0 >/dev/null
  exit 0
fi

api_image=${2:?Supply the API image reference}
web_image=${3:?Supply the web image reference}
prior_idle=$(image_of "twyn-api-$idle" api)
prior_web=$(image_of twyn-web web)
[[ -n "$prior_web" ]] || { echo "deployment/twyn-web has no web container" >&2; exit 1; }

abandon() { # before the switch: production never saw the new release
  echo "Release stopped before the switch; production stays on the $live slot." >&2
  kube scale "deployment/twyn-api-$idle" --replicas=0 >/dev/null || true
  [[ -z "$prior_idle" ]] || kube set image "deployment/twyn-api-$idle" "api=$prior_idle" >/dev/null || true
  exit 1
}

echo "Live slot: $live. Releasing $api_image to the $idle slot ($size replicas)."
kube set image "deployment/twyn-api-$idle" "api=$api_image" >/dev/null || abandon
bring_up "$idle" "$size" || abandon
[[ "$(image_of "twyn-api-$idle" api)" == "$api_image" ]] || abandon

if [[ "$migrate" == true ]]; then
  echo "Running database migrations from the $idle slot."
  kube exec "deployment/twyn-api-$idle" -c api -- python -m app.cli migrate || abandon
fi

answers_as "$idle" twyn-api-preview || { echo "The $idle slot is not ready." >&2; abandon; }

echo "Switching twyn-api to the $idle slot."
if ! switch_to "$idle" "$live" || ! endpoints_on "$idle" || ! answers_as "$idle" twyn-api; then
  switch_back || exit 2
  exit 1
fi

echo "Updating the web."
if ! { kube set image deployment/twyn-web "web=$web_image" >/dev/null &&
  kube rollout status deployment/twyn-web --timeout="$timeout" &&
  [[ "$(image_of twyn-web web)" == "$web_image" ]]; }; then
  kube set image deployment/twyn-web "web=$prior_web" >/dev/null || true
  kube rollout status deployment/twyn-web --timeout="$timeout" || true
  switch_back || exit 2
  exit 1
fi

echo "Watching the $idle slot for ${bake}s before retiring the $live slot."
sleep "$bake"
if ! endpoints_on "$idle" || ! answers_as "$idle" twyn-api; then
  kube set image deployment/twyn-web "web=$prior_web" >/dev/null || true
  switch_back || exit 2
  exit 1
fi

kube scale "deployment/twyn-api-$live" --replicas=0 >/dev/null
echo "Released: the $idle slot is live and the $live slot is at zero (--switch-back returns to it)."
