#!/usr/bin/env bash
# Reach each cluster's Prometheus from this machine, at the addresses twin.env uses:
# production on localhost:9091, the twin on localhost:9092. Stops both on Ctrl-C.
set -euo pipefail
: "${PROD_CONTEXT:?set PROD_CONTEXT}" "${TWIN_CONTEXT:?set TWIN_CONTEXT}"
kubectl --context "$PROD_CONTEXT" -n monitoring port-forward svc/prometheus 9091:9090 &
kubectl --context "$TWIN_CONTEXT" -n monitoring port-forward svc/prometheus 9092:9090 &
trap 'kill $(jobs -p) 2>/dev/null || true' EXIT INT TERM
wait
