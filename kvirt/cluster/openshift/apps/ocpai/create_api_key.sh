#!/bin/bash

set -euo pipefail

KEY_NAME="${1:?Usage: KUBECONFIG=<path> $0 <key-name> <ocp-user> <ocp-password>}"
OCP_USER="${2:?Usage: KUBECONFIG=<path> $0 <key-name> <ocp-user> <ocp-password>}"
OCP_PASS="${3:?Usage: KUBECONFIG=<path> $0 <key-name> <ocp-user> <ocp-password>}"

KUBECONFIG_PATH="${KUBECONFIG:-}"
if [[ -z "$KUBECONFIG_PATH" ]]; then
  echo "KUBECONFIG must be set" >&2
  exit 1
fi

DOMAIN=$(oc --kubeconfig="$KUBECONFIG_PATH" get ingress.config.openshift.io cluster -o jsonpath='{.spec.domain}' 2>/dev/null)
if [[ -z "$DOMAIN" ]]; then
  echo "Failed to get apps domain from cluster" >&2
  exit 1
fi

OAUTH_URL="https://oauth-openshift.${DOMAIN}"
MAAS_URL="https://maas.${DOMAIN}/maas-api/v1/api-keys"

echo "Cluster domain: ${DOMAIN}"
echo "Getting OAuth token for ${OCP_USER}..."
LOCATION=$(curl -sk -u "${OCP_USER}:${OCP_PASS}" \
  "${OAUTH_URL}/oauth/authorize?response_type=token&client_id=openshift-challenging-client" \
  -H "X-CSRF-Token: xxx" \
  -w "\n%{redirect_url}" -o /dev/null)

TOKEN=$(echo "$LOCATION" | grep -o 'access_token=[^&]*' | cut -d= -f2)

if [[ -z "$TOKEN" ]]; then
  echo "Failed to get OAuth token. Check credentials." >&2
  exit 1
fi
echo "Got OAuth token: ${TOKEN:0:15}..."

echo "Creating API key '${KEY_NAME}'..."
RESPONSE=$(curl -sk "$MAAS_URL" \
  -X POST \
  -H "Content-Type: application/json" \
  -H "Authorization: Bearer ${TOKEN}" \
  -d "{\"name\": \"${KEY_NAME}\"}")

echo "$RESPONSE" | python3 -m json.tool 2>/dev/null || echo "$RESPONSE"
