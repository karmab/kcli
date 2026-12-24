#!/usr/bin/env bash
set -euo pipefail

if command -v apt-get >/dev/null 2>&1; then
  export DEBIAN_FRONTEND=noninteractive
  apt-get update
  apt-get -y install keepalived
elif command -v dnf >/dev/null 2>&1; then
  dnf -y install keepalived
fi

NETMASK=$(ip -o -f inet addr show | awk '/scope global/ && !/secondary/ {split($4, a, "/"); print a[2]; exit}')
sed -i "s/NETMASK/${NETMASK}/" /root/keepalived.conf
NIC=$(find /sys/class/net -type l -not -lname '*virtual*' -printf '%f\n' | sort | awk 'NR==1 {print; exit}')
sed -i "s/NIC/${NIC}/" /root/keepalived.conf
mkdir -p /etc/keepalived
cp /root/keepalived.conf /etc/keepalived/keepalived.conf
systemctl enable --now keepalived
