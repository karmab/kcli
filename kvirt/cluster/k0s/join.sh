#!/usr/bin/env bash
set -euo pipefail

{% set is_ctlplane = '%s-ctlplane' % cluster in name %}
{% if '%s-worker' % cluster in name and extra_worker_args %}
{% set extra_args = extra_worker_args %}
{% elif is_ctlplane and extra_ctlplane_args %}
{% set extra_args = extra_ctlplane_args %}
{% endif %}

{# with a cloud loadbalancer, nodes reach the ctlplanes directly through k0s node-local load balancing #}
{% set nllb = config_type in ['aws', 'azure', 'gcp', 'ibm', 'hcloud'] and cloud_lb|default(False) %}
{% set join_target = first_ip %}
{% if nllb %}
{% set join_target = None %}
{% elif scale|default(False) and '%s-ctlplane-0' % cluster in name %}
{% set join_target = '{0}-ctlplane-1'.format(cluster)|kcli_info('ip', client) %}
{% elif api_ip != None and not api_ip.startswith('api.') %}
{% set join_target = api_ip %}
{% endif %}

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

{% if join_target %}
echo "{{ join_target }} api.{{ cluster }}.{{ domain }}" >> /etc/hosts
{% endif %}

{% if sdn is not none and sdn|lower == 'cilium' %}
if ! mountpoint -q /sys/fs/bpf; then
  echo "bpffs /sys/fs/bpf bpf defaults 0 0" >> /etc/fstab
  mount /sys/fs/bpf
fi
{% endif %}

{% if version %}
curl --proto '=https' --tlsv1.2 -sSf https://get.k0s.sh | K0S_VERSION={{ version }} sh
{% else %}
curl --proto '=https' --tlsv1.2 -sSf https://get.k0s.sh | sh
{% endif %}

chmod 600 /root/token

{% if is_ctlplane %}
NODE_IP=$(ip -o -4 addr show scope global | awk '!/secondary/ {split($4, a, "/"); print a[1]; exit}')
if [ -z "${NODE_IP}" ]; then
  NODE_IP=$(hostname -I | awk '{print $1}')
fi

{% if cloud_api_internal|default(False) and ctlplanes|int > 1 %}
API_IP={{ api_ip }}
{% elif config_type in ['aws', 'azure', 'gcp', 'ibm', 'hcloud'] and cloud_lb|default(False) %}
API_IP={{ "api.%s.%s" % (cluster, domain) }}
{% elif sslip|default(False) and api_ip != None %}
API_IP={{ "api.%s.sslip.io" % api_ip.replace('.', '-').replace(':', '-') }}
{% elif api_ip != None %}
API_IP={{ api_ip }}
{% else %}
API_IP=${NODE_IP}
{% endif %}

{% set k0s_provider = 'custom' if (sdn is none or sdn|lower in ['none', 'custom', 'cilium']) else sdn|lower %}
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

{% set run_as_worker = enable_worker|default(False) or workers|int == 0 %}
{% set apply_no_taints = no_taints|default(False) or workers|int == 0 %}
k0s install controller -c /etc/k0s/k0s.yaml --token-file /root/token{{ ' --enable-worker' if run_as_worker else '' }}{{ ' --no-taints' if run_as_worker and apply_no_taints else '' }}{{ ' ' + extra_args|join(' ') if extra_args else '' }}
{% else %}
k0s install worker --token-file /root/token{{ ' ' + extra_args|join(' ') if extra_args else '' }}
{% endif %}

k0s start
