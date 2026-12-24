#!/usr/bin/env bash
set -euo pipefail

{% if extra_ctlplane_args %}
{% set extra_args = extra_ctlplane_args %}
{% endif %}

{# with a cloud loadbalancer, nodes reach the ctlplanes directly through k0s node-local load balancing #}
{% set nllb = config_type in ['aws', 'azure', 'gcp', 'ibm', 'hcloud'] and cloud_lb|default(False) %}

if ! command -v curl >/dev/null 2>&1; then
  if command -v apt-get >/dev/null 2>&1; then
    export DEBIAN_FRONTEND=noninteractive
    apt-get update
    apt-get -y install curl
  elif command -v dnf >/dev/null 2>&1; then
    dnf -y install curl
  fi
fi

if [ -f /etc/redhat-release ]; then
  setenforce 0 || true
  sed -i "s/SELINUX=enforcing/SELINUX=permissive/" /etc/selinux/config || true
fi

NODE_IP=$(ip -o -4 addr show scope global | awk '!/secondary/ {split($4, a, "/"); print a[1]; exit}')
if [ -z "${NODE_IP}" ]; then
  NODE_IP=$(hostname -I | awk '{print $1}')
fi

{% if cloud_api_internal|default(False) and ctlplanes|int > 1 %}
API_IP={{ api_ip }}
{% if api_ip != None and api_ip.startswith('api.') %}
echo "${NODE_IP} {{ api_ip }}" >> /etc/hosts
{% endif %}
{% elif config_type in ['aws', 'azure', 'gcp', 'ibm', 'hcloud'] %}
{% if cloud_lb|default(False) %}
API_IP={{ "api.%s.%s" % (cluster, domain) }}
echo "${NODE_IP} api.{{ cluster }}.{{ domain }}" >> /etc/hosts
{% else %}
API_IP=$(curl -4fsS --max-time 10 https://ifconfig.me/ip || echo "${NODE_IP}")
{% endif %}
{% elif sslip|default(False) and api_ip != None %}
API_IP={{ "api.%s.sslip.io" % api_ip.replace('.', '-') }}
{% elif api_ip != None %}
API_IP={{ api_ip }}
{% else %}
API_IP=${NODE_IP}
{% endif %}

DOMAIN={{ domain }}
{% set k0s_provider = 'custom' if (sdn is none or sdn|lower in ['none', 'custom', 'cilium']) else sdn|lower %}

{% if version %}
curl --proto '=https' --tlsv1.2 -sSf https://get.k0s.sh | K0S_VERSION={{ version }} sh
{% else %}
curl --proto '=https' --tlsv1.2 -sSf https://get.k0s.sh | sh
{% endif %}

mkdir -p /etc/k0s
cat <<EOF > /etc/k0s/k0s.yaml
apiVersion: k0s.k0sproject.io/v1beta1
kind: ClusterConfig
metadata:
  name: {{ cluster }}
spec:
  api:
    address: ${NODE_IP}
    port: 6443
    k0sApiPort: 9443
{% if api_ip != None and not nllb %}
    externalAddress: ${API_IP}
{% endif %}
    sans:
      - ${NODE_IP}
      - ${API_IP}
{% if sslip|default(False) and api_ip != None %}
      - {{ api_ip }}
{% endif %}
      - api.{{ cluster }}.{{ domain }}
      - 127.0.0.1
  storage:
    type: etcd
  network:
    provider: {{ k0s_provider }}
{% if nllb %}
    nodeLocalLoadBalancing:
      enabled: true
      type: EnvoyProxy
{% endif %}
EOF

if [ -d /root/manifests ]; then
  mkdir -p /var/lib/k0s/manifests/kcli
  cp -r /root/manifests/* /var/lib/k0s/manifests/kcli/
fi

{% if sdn is not none and sdn|lower == 'cilium' %}
if ! mountpoint -q /sys/fs/bpf; then
  echo "bpffs /sys/fs/bpf bpf defaults 0 0" >> /etc/fstab
  mount /sys/fs/bpf
fi
{% endif %}

{% set run_as_worker = enable_worker|default(False) or workers|int == 0 %}
{% set apply_no_taints = no_taints|default(False) or workers|int == 0 %}
k0s install controller -c /etc/k0s/k0s.yaml{{ ' --enable-worker' if run_as_worker else '' }}{{ ' --no-taints' if run_as_worker and apply_no_taints else '' }}{{ ' ' + extra_args|join(' ') if extra_args else '' }}
k0s start

for i in $(seq 1 60); do
  if k0s kubectl get --raw='/readyz' >/dev/null 2>&1; then
    break
  fi
  echo "Waiting for k0s API server (${i}/60)..."
  sleep 5
done

if ! k0s kubectl get --raw='/readyz' >/dev/null 2>&1; then
  echo "Timed out waiting for k0s API server" >&2
  exit 1
fi

k0s kubeconfig admin > /root/kubeconfig
chown root:root /root/kubeconfig
chmod 600 /root/kubeconfig
export KUBECONFIG=/root/kubeconfig
echo "export KUBECONFIG=/root/kubeconfig" >> /root/.bashrc

for i in $(seq 1 30); do
  if k0s token create --role=controller --expiry={{ token_expiry|default('0s') }} > /root/controller-token; then
    break
  fi
  sleep 2
done

for i in $(seq 1 30); do
  if k0s token create --role=worker --expiry={{ token_expiry|default('0s') }} > /root/worker-token; then
    break
  fi
  sleep 2
done

test -s /root/controller-token
test -s /root/worker-token
chmod 600 /root/controller-token /root/worker-token

{% if sdn is not none and sdn|lower == 'cilium' %}
ARCH=$(uname -m)
case "${ARCH}" in
  x86_64|amd64) CILIUM_ARCH="amd64" ;;
  aarch64|arm64) CILIUM_ARCH="arm64" ;;
  *) CILIUM_ARCH="amd64" ;;
esac
CILIUM_CLI_VERSION=$(curl -sSf https://raw.githubusercontent.com/cilium/cilium-cli/main/stable.txt)
curl -sSfLO "https://github.com/cilium/cilium-cli/releases/download/${CILIUM_CLI_VERSION}/cilium-linux-${CILIUM_ARCH}.tar.gz"
tar xzvfC "cilium-linux-${CILIUM_ARCH}.tar.gz" /usr/local/bin
rm -f "cilium-linux-${CILIUM_ARCH}.tar.gz"
KUBECONFIG=/root/kubeconfig cilium install
{% endif %}

# k0s sets the ip of this node there, which clients might not reach
sed -i "s#server: https://.*:6443#server: https://${API_IP}:6443#" /root/kubeconfig
