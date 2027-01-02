#!/usr/bin/env bash
# Allow the Kubernetes API service proxy into the twin's reviewed demo services.
set -euo pipefail
context=${1:?Supply the twin context}
source_cidr=${2:?Supply the observed API server source IPv4 CIDR}
[[ "$source_cidr" =~ ^[0-9]{1,3}(\.[0-9]{1,3}){3}/(2[4-9]|3[0-2])$ ]] || {
  echo "Supply an IPv4 CIDR between /24 and /32." >&2
  exit 1
}
kubectl --context "$context" apply -f - <<YAML
apiVersion: networking.k8s.io/v1
kind: NetworkPolicy
metadata:
  name: allow-reviewed-service-probes
  namespace: production
spec:
  podSelector:
    matchExpressions:
      - key: app
        operator: In
        values: [user-auth-service, order-gateway, payment-service]
  policyTypes: [Ingress]
  ingress:
    - from:
        - ipBlock:
            cidr: $source_cidr
      ports:
        - {protocol: TCP, port: 9898}
YAML
