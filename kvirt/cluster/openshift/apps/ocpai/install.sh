#!/usr/bin/env bash
set -euo pipefail

SCRIPT_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
CR_DIR="${SCRIPT_DIR}/CR"
DEPLOY_MODEL="${DEPLOY_MODEL:-true}"
MODEL="${MODEL:-qwen3-0-6b}"
TOTAL_STEPS=13
START_TIME=$SECONDS

# --- Colors & symbols ---
RED='\033[0;31m'
GREEN='\033[0;32m'
YELLOW='\033[1;33m'
BLUE='\033[0;34m'
CYAN='\033[0;36m'
BOLD='\033[1m'
DIM='\033[2m'
RESET='\033[0m'

# --- Helpers ---
step() {
  local num="$1" title="$2"
  echo ""
  echo -e "${BLUE}━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━${RESET}"
  echo -e "  🔧 ${BOLD}[${num}/${TOTAL_STEPS}] ${title}${RESET}"
  echo -e "${BLUE}━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━${RESET}"
}

ok()   { echo -e "  ${GREEN}✅ $1${RESET}"; }
fail() { echo -e "  ${RED}❌ $1${RESET}" >&2; }
warn() { echo -e "  ${YELLOW}⚠️  $1${RESET}"; }
wait_msg() { echo -e "  ${DIM}⏳ $1${RESET}"; }
skip() { echo -e "  ${CYAN}⏭️  $1${RESET}"; }

elapsed() {
  local t=$(( SECONDS - START_TIME ))
  printf '%dm%02ds' $((t/60)) $((t%60))
}

banner() {
  echo ""
  echo -e "${CYAN}"
  echo '  ╔══════════════════════════════════════════════════════════╗'
  echo '  ║                                                          ║'
  echo '  ║   🚀  RHOAI MaaS Platform Deployer                      ║'
  echo '  ║                                                          ║'
  echo '  ╚══════════════════════════════════════════════════════════╝'
  echo -e "${RESET}"
}

wait_for() {
  local resource="$1" jsonpath="$2" expected="$3" timeout="${4:-300}"
  local ns_flag=""
  [[ ${5:-} ]] && ns_flag="-n $5"
  wait_msg "Waiting for ${resource} ${DIM}(${jsonpath}=${expected}, timeout ${timeout}s)${RESET}"
  local end=$((SECONDS + timeout)) api_errors=0
  while (( SECONDS < end )); do
    local val
    val=$(oc get ${resource} ${ns_flag} -o jsonpath="${jsonpath}" 2>/tmp/wait_for.err || true)
    [[ "${val}" == "${expected}" ]] && ok "Ready" && return 0
    # A dead API must not read as a slow reconcile: fail fast instead of
    # silently burning the whole timeout against an unreachable cluster.
    if grep -qE "connection refused|no route to host|Unable to connect|context deadline exceeded|EOF" /tmp/wait_for.err 2>/dev/null; then
      (( api_errors++ ))
      if (( api_errors >= 3 )); then
        fail "API server unreachable while waiting for ${resource} — cluster may be down"
        return 1
      fi
    else
      api_errors=0
    fi
    sleep 10
  done
  fail "TIMEOUT waiting for ${resource}"; return 1
}

wait_for_pods() {
  local ns="$1" label="$2" timeout="${3:-600}"
  wait_msg "Waiting for pods ${DIM}(${label})${RESET} in ${BOLD}${ns}${RESET} ${DIM}(timeout ${timeout}s)${RESET}"
  local end=$((SECONDS + timeout))
  while (( SECONDS < end )); do
    local total ready
    total=$(oc get pods -n "${ns}" -l "${label}" --no-headers 2>/dev/null | wc -l | tr -d ' ')
    ready=$(oc get pods -n "${ns}" -l "${label}" --no-headers 2>/dev/null | grep -c 'Running' || true)
    if (( total > 0 && ready == total )); then
      ok "All ${total} pod(s) running"; return 0
    fi
    sleep 10
  done
  fail "TIMEOUT waiting for pods"; return 1
}

wait_for_rollout() {
  local ns="$1" deploy="$2" timeout="${3:-300}"
  wait_msg "Rolling out ${BOLD}${deploy}${RESET} in ${BOLD}${ns}${RESET}"
  oc rollout status deploy/"${deploy}" -n "${ns}" --timeout="${timeout}s"
  ok "Rollout complete"
}

# =====================================================================
banner

# --- Auto-detect cluster domain or accept as $1 ---
if [[ ${1:-} ]]; then
  CLUSTER_DOMAIN="$1"
else
  APPS_DOMAIN=$(oc get ingress.config cluster -o jsonpath='{.spec.domain}')
  CLUSTER_DOMAIN="${APPS_DOMAIN#apps.}"
fi
echo -e "  📍 ${BOLD}Cluster domain:${RESET} ${CYAN}${CLUSTER_DOMAIN}${RESET}"
echo -e "  📦 ${BOLD}Deploy model:${RESET}   ${DEPLOY_MODEL}"
echo -e "  🤖 ${BOLD}Model:${RESET}         ${MODEL}"

# =====================================================================
step 0 "Operator prerequisite checks"

REQUIRED_CSVS=(
  "RHCL|openshift-operators|rhcl-operator"
  "Authorino|openshift-operators|authorino-operator"
  "Limitador|openshift-operators|limitador-operator"
  "DNS|openshift-operators|dns-operator"
  "RHOAI|redhat-ods-operator|rhods-operator"
  "Cluster Observability|openshift-cluster-observability-operator|cluster-observability-operator"
)

wait_msg "Waiting for all operators to be installed (timeout 600s)..."
DEADLINE=$((SECONDS + 600))
while (( SECONDS < DEADLINE )); do
  ALL_FOUND=true
  for entry in "${REQUIRED_CSVS[@]}"; do
    IFS='|' read -r label ns pattern <<< "$entry"
    csv=$(oc get csv -n "${ns}" --no-headers 2>/dev/null | awk '{print $1}' | grep "^${pattern}" || true)
    if [[ -z "${csv}" ]]; then
      ALL_FOUND=false
      break
    fi
  done
  if $ALL_FOUND; then break; fi
  sleep 15
done

PREREQ_FAIL=0
for entry in "${REQUIRED_CSVS[@]}"; do
  IFS='|' read -r label ns pattern <<< "$entry"
  csv=$(oc get csv -n "${ns}" --no-headers 2>/dev/null | awk '{print $1}' | grep "^${pattern}" || true)
  if [[ -n "${csv}" ]]; then
    ok "${label} = ${csv}"
  else
    fail "${label} not found in ${ns}"
    PREREQ_FAIL=1
  fi
done

if (( PREREQ_FAIL )); then
  echo ""
  fail "Operator prerequisite check failed"
  fail "Ensure all required operators are installed before running the script"
  exit 1
fi

# =====================================================================
oc create namespace redhat-ods-applications 2>/dev/null || true

GPU_COUNT=$(oc get nodes -o jsonpath='{.items[*].status.capacity.nvidia\.com/gpu}' 2>/dev/null | tr ' ' '\n' | awk '{s+=$1} END{print s+0}')

step 1 "GPU stack"
if (( GPU_COUNT > 0 )); then
  echo -e "  🎮 ${GREEN}${GPU_COUNT} GPU(s) detected${RESET}"
  oc apply -f "${CR_DIR}/nodefeaturediscovery-nfd-instance.yaml"
  oc apply -f "${CR_DIR}/gpu-cluster-policy.yaml"
  oc apply -f "${CR_DIR}/hardware_profile_small.yaml"
  oc apply -f "${CR_DIR}/hardware_profile_medium.yaml"
  oc apply -f "${CR_DIR}/hardware_profile_large.yaml"
  ok "GPU operator + hardware profiles applied"
else
  echo -e "  🖥️  ${DIM}No GPUs detected — CPU-only mode${RESET}"
  skip "GPU stack not needed"
fi

# =====================================================================
step 2 "User Workload Monitoring"
oc apply -f - <<'EOF'
apiVersion: v1
kind: ConfigMap
metadata:
  name: cluster-monitoring-config
  namespace: openshift-monitoring
data:
  config.yaml: |
    enableUserWorkload: true
EOF
ok "User workload monitoring enabled"

# =====================================================================
step 3 "MaaS Gateway"
oc apply -f "${CR_DIR}/gateway_class.yaml"
oc apply -f "${CR_DIR}/maas-gateway.yaml"

wait_msg "Waiting for gateway service..."
until oc get svc maas-default-gateway-maas-gateway-class -n openshift-ingress &>/dev/null; do sleep 5; done

CA=$(oc get configmap signing-cabundle -n openshift-service-ca -o jsonpath='{.data.ca-bundle\.crt}')
oc apply -f - <<EOF
apiVersion: route.openshift.io/v1
kind: Route
metadata:
  name: maas-gateway-route
  namespace: openshift-ingress
  annotations:
    haproxy.router.openshift.io/timeout: 120s
spec:
  host: maas.apps.${CLUSTER_DOMAIN}
  to:
    kind: Service
    name: maas-default-gateway-maas-gateway-class
    weight: 100
  port:
    targetPort: 443
  tls:
    termination: reencrypt
    insecureEdgeTerminationPolicy: Redirect
    destinationCACertificate: |
$(echo "$CA" | sed 's/^/      /')
EOF
ok "Route created: ${CYAN}maas.apps.${CLUSTER_DOMAIN}${RESET}"

# =====================================================================
step 4 "Kuadrant"
oc create namespace kuadrant-system 2>/dev/null || true
oc apply -f "${CR_DIR}/kuadrant.yaml"

wait_msg "Waiting for Authorino pods..."
until oc get pods -n kuadrant-system -l authorino-resource 2>/dev/null | grep -q Running; do sleep 10; done
ok "Authorino running"

wait_msg "Checking Kuadrant CR readiness..."
for (( k=1; k<=6; k++ )); do
  KUADRANT_REASON=$(oc get kuadrant kuadrant -n kuadrant-system -o jsonpath='{.status.conditions[?(@.type=="Ready")].reason}' 2>/dev/null || true)
  KUADRANT_STATUS=$(oc get kuadrant kuadrant -n kuadrant-system -o jsonpath='{.status.conditions[?(@.type=="Ready")].status}' 2>/dev/null || true)
  if [[ "$KUADRANT_STATUS" == "True" ]]; then
    ok "Kuadrant CR ready"
    break
  fi
  if [[ "$KUADRANT_REASON" == "MissingDependency" ]]; then
    warn "Kuadrant cached stale gateway state — restarting operator pod (attempt ${k}/6)..."
    KUADRANT_POD=$(oc get pods -n kuadrant-system --no-headers 2>/dev/null | awk '/kuadrant-operator-controller-manager/{print $1}')
    [[ -n "$KUADRANT_POD" ]] && oc delete pod "$KUADRANT_POD" -n kuadrant-system --wait=false &>/dev/null
    sleep 20
  elif (( k < 6 )); then
    sleep 15
  else
    warn "Kuadrant CR not ready (${KUADRANT_REASON}) — continuing anyway"
  fi
done

# =====================================================================
step 5 "Authorino TLS"
oc annotate svc authorino-authorino-authorization -n kuadrant-system \
  service.beta.openshift.io/serving-cert-secret-name=authorino-server-cert --overwrite
oc apply -f "${CR_DIR}/authorino-tls.yaml"

CURRENT_SSL=$(oc get deploy authorino -n kuadrant-system -o jsonpath='{.spec.template.spec.containers[0].env[?(@.name=="SSL_CERT_FILE")].value}' 2>/dev/null || true)
if [[ "$CURRENT_SSL" != "/etc/ssl/certs/openshift-service-ca/service-ca-bundle.crt" ]]; then
  oc patch deploy authorino -n kuadrant-system --type json -p '[
    {"op": "add", "path": "/spec/template/spec/containers/0/env", "value": [
      {"name": "SSL_CERT_FILE", "value": "/etc/ssl/certs/openshift-service-ca/service-ca-bundle.crt"},
      {"name": "REQUESTS_CA_BUNDLE", "value": "/etc/ssl/certs/openshift-service-ca/service-ca-bundle.crt"}
    ]}
  ]'
  wait_for_rollout kuadrant-system authorino
else
  ok "Authorino TLS env already configured"
fi

# =====================================================================
step 6 "PostgreSQL + DB secret"
oc apply -f "${CR_DIR}/postgresql.yaml"
oc apply -f "${CR_DIR}/maas-db-secret.yaml"
wait_for_pods redhat-ods-applications "app=postgresql-maas" 300

# =====================================================================
step 7 "DataScienceCluster (MaaS)"

# RHOAI 3.6: TrainingOperator v1 is obsolete. The DSC validator rejects
# requests while a TrainingOperator CR exists — clean up leftovers from
# earlier runs before applying the v3 DSC.
for TO in $(oc get trainingoperators.components.platform.opendatahub.io -A -o jsonpath='{range .items[*]}{.metadata.namespace}/{.metadata.name}{" "}{end}' 2>/dev/null); do
  warn "Deleting obsolete TrainingOperator CR: ${TO}"
  oc delete trainingoperators.components.platform.opendatahub.io "${TO#*/}" -n "${TO%%/*}" 2>/dev/null || true
done

oc apply -f "${CR_DIR}/datascience.yaml"

# v3 module framework: the per-component conditions of v2 are gone. Gate on
# the DSC's Ready phase, then on the MaaS operator actually having deployed
# its CRDs — those are what step 12 needs.
wait_for "dsc default-dsc" '{.status.phase}' "Ready" 1800
wait_msg "Waiting for the MaaS operator CRDs..."
until oc get crd maassubscriptions.maas.opendatahub.io &>/dev/null; do sleep 10; done
ok "MaaS CRDs established"

# =====================================================================
step 8 "Dashboard config"
# Surface apply errors: the old capture-and-grep swallowed fatal validation
# errors and let set -e kill the script with no message.
if ! DASH_CHANGED=$(oc apply -f "${CR_DIR}/odh-dashboard-config.yaml" 2>&1); then
  echo "$DASH_CHANGED" >&2
  fail "odh-dashboard-config apply failed"
  exit 1
fi
if echo "$DASH_CHANGED" | grep -q "configured"; then
  wait_msg "Config changed — restarting dashboard pods..."
  oc delete pods -n redhat-ods-applications -l app=rhods-dashboard --wait=false 2>/dev/null || true
  ok "Dashboard pods restarted"
else
  ok "Dashboard config unchanged — no restart needed"
fi

# =====================================================================
step 9 "LLMInferenceService webhook"
wait_msg "Waiting for webhook endpoint..."
until oc get endpoints llmisvc-webhook-server-service -n redhat-ods-applications -o jsonpath='{.subsets[0].addresses[0].ip}' &>/dev/null; do sleep 10; done
wait_msg "Giving webhook a moment to start serving..."
sleep 15
ok "Webhook ready"

# =====================================================================
if [[ "${DEPLOY_MODEL}" == "true" ]]; then

apply_with_retry() {
  local file="$1" retries=6 delay=15
  for (( i=1; i<=retries; i++ )); do
    if oc apply -f "$file" 2>/tmp/apply-err.log; then
      return 0
    fi
    if grep -q "no endpoints available" /tmp/apply-err.log; then
      warn "Webhook not ready yet, retry ${i}/${retries} in ${delay}s..."
      sleep "$delay"
    else
      cat /tmp/apply-err.log >&2
      return 1
    fi
  done
  fail "Webhook still unavailable after ${retries} retries"
  return 1
}

if (( GPU_COUNT > 0 )); then
  MODEL_CR="${CR_DIR}/llminferenceservice-${MODEL}.yaml"
  step 10 "Model deployment 🎮 GPU mode — ${MODEL} (${GPU_COUNT} GPUs)"
else
  MODEL_CR="${CR_DIR}/llminferenceservice-${MODEL}-cpu.yaml"
  step 10 "Model deployment 🖥️  CPU mode — ${MODEL} (no GPUs)"
fi
if [[ ! -f "${MODEL_CR}" ]]; then
  fail "Model CR not found: ${MODEL_CR}"
  exit 1
fi

MODEL_NS=$(awk '/kind: LLMInferenceService/{found=1} found && /namespace:/{print $2; exit}' "${MODEL_CR}")
MODEL_NAME=$(awk '/kind: LLMInferenceService/{found=1} found && /^  name:/{print $2; exit}' "${MODEL_CR}")
MODEL_ID=$(grep 'uri: hf://' "${MODEL_CR}" | awk '{print $2}' | sed 's|hf://||')

oc create namespace "${MODEL_NS}" 2>/dev/null || true
if [[ "${MODEL}" == "qwen3-0-6b" ]]; then
  oc apply -f "${CR_DIR}/qwen3-chat-template-cm.yaml"
fi
apply_with_retry "${MODEL_CR}"
ok "LLMInferenceService applied (${MODEL})"

wait_msg "Waiting for vLLM pods (model download may take several minutes)..."
wait_for_pods "${MODEL_NS}" "app.kubernetes.io/name=${MODEL_NAME}" 900

# =====================================================================
step 11 "OGX (GenAI Studio playground)"
if oc get crd ogxdistributions.ogx.opendatahub.io &>/dev/null; then
  if [[ -f "${CR_DIR}/llamastack-config-${MODEL}-cm.yaml" ]]; then
    oc apply -f "${CR_DIR}/llamastack-config-${MODEL}-cm.yaml"
  else
    warn "No OGX config for ${MODEL} — skipping"
  fi
  if [[ -f "${CR_DIR}/llamastackdistribution.yaml" ]]; then
    oc apply -f "${CR_DIR}/llamastackdistribution.yaml"
    wait_for_pods "${MODEL_NS}" "app=llama-stack" 300
  fi
elif oc get crd llamastackdistributions.llamastack.io &>/dev/null; then
  if [[ -f "${CR_DIR}/llamastack-config-${MODEL}-cm.yaml" ]]; then
    oc apply -f "${CR_DIR}/llamastack-config-${MODEL}-cm.yaml"
    oc apply -f "${CR_DIR}/llamastackdistribution.yaml"
    wait_for_pods "${MODEL_NS}" "app=llama-stack" 300
  else
    warn "No LlamaStack config for ${MODEL} — skipping"
  fi
else
  warn "OGX/LlamaStack CRD not found — skipping"
fi

# =====================================================================
step 12 "MaaS subscription + auth policy"
oc create namespace models-as-a-service 2>/dev/null || true
oc apply -f - <<EOF
apiVersion: maas.opendatahub.io/v1alpha1
kind: MaaSModelRef
metadata:
  name: ${MODEL_NAME}
  namespace: ${MODEL_NS}
spec:
  modelRef:
    kind: LLMInferenceService
    name: ${MODEL_NAME}
---
apiVersion: maas.opendatahub.io/v1alpha1
kind: MaaSSubscription
metadata:
  name: default-subscription
  namespace: models-as-a-service
  annotations:
    openshift.io/display-name: default-subscription
spec:
  owner:
    groups:
      - name: system:cluster-admins
  modelRefs:
    - name: ${MODEL_NAME}
      namespace: ${MODEL_NS}
      tokenRateLimits:
        - limit: 1000000
          window: "24h"
---
apiVersion: maas.opendatahub.io/v1alpha1
kind: MaaSAuthPolicy
metadata:
  name: default-auth-policy
  namespace: models-as-a-service
spec:
  modelRefs:
    - name: ${MODEL_NAME}
      namespace: ${MODEL_NS}
  subjects:
    groups:
      - name: system:cluster-admins
EOF
ok "Subscription and auth policy created"

else
  step 10 "Model deployment"
  skip "DEPLOY_MODEL=false — skipping model deployment"
  step 11 "OGX"
  skip "DEPLOY_MODEL=false — skipping OGX"
  step 12 "MaaS subscription + auth policy"
  skip "DEPLOY_MODEL=false — skipping MaaS resources"
fi

# =====================================================================
step 13 "Observability"
oc patch dsci default-dsci --type=merge -p '{
  "spec": {
    "monitoring": {
      "managementState": "Managed",
      "namespace": "redhat-ods-monitoring",
      "metrics": {
        "replicas": 1,
        "storage": { "size": "5Gi", "retention": "90d" }
      },
      "traces": {
        "sampleRatio": "0.1",
        "storage": { "backend": "pv", "retention": "2160h" }
      }
    },
    "trustedCABundle": {
      "customCABundle": "",
      "managementState": "Managed"
    }
  }
}'

wait_msg "Waiting for openshift-service-ca.crt ConfigMap..."
until oc get configmap openshift-service-ca.crt -n redhat-ods-monitoring &>/dev/null; do sleep 10; done

oc get configmap openshift-service-ca.crt -n redhat-ods-monitoring \
  -o jsonpath='{.data.service-ca\.crt}' > /tmp/service-ca.crt
oc create secret generic prometheus-web-tls-ca \
  -n redhat-ods-monitoring --from-file=service-ca.crt=/tmp/service-ca.crt \
  --dry-run=client -o yaml | oc apply -f -

oc apply -f "${CR_DIR}/perses-networkpolicy-fix.yaml"
oc apply -f "${CR_DIR}/observability.yaml"
ok "Observability stack deployed"

# =====================================================================
DURATION=$(elapsed)

echo ""
echo -e "${GREEN}"
echo '  ╔══════════════════════════════════════════════════════════╗'
echo '  ║                                                          ║'
echo -e "  ║   🎉  ${BOLD}Deployment complete!${RESET}${GREEN}                              ║"
echo -e "  ║   ⏱️   Duration: ${DURATION}                                   ║"
echo '  ║                                                          ║'
echo '  ╚══════════════════════════════════════════════════════════╝'
echo -e "${RESET}"

if [[ "${DEPLOY_MODEL}" == "true" ]]; then
  MAAS_URL="https://maas.apps.${CLUSTER_DOMAIN}"
  echo -e "  ${BOLD}Next steps:${RESET}"
  echo -e "  ${CYAN}1.${RESET} Open the RHOAI dashboard and create an API key under Gen AI Studio > Subscriptions"
  echo -e "  ${CYAN}2.${RESET} Test inference:"
  echo -e "     ${DIM}curl -sk ${MAAS_URL}/${MODEL_NS}/${MODEL_NAME}/v1/chat/completions \\${RESET}"
  echo -e "     ${DIM}  -H 'Content-Type: application/json' \\${RESET}"
  echo -e "     ${DIM}  -H 'Authorization: Bearer <your-api-key>' \\${RESET}"
  echo -e "     ${DIM}  -d '{\"model\":\"${MODEL_ID}\",\"messages\":[{\"role\":\"user\",\"content\":\"Say hello\"}],\"max_tokens\":50}'${RESET}"
  echo -e "  ${CYAN}3.${RESET} Try the GenAI Studio playground in the RHOAI dashboard"
else
  echo -e "  ${DIM}Platform deployed (no model). Set DEPLOY_MODEL=true to deploy one.${RESET}"
fi
echo ""
