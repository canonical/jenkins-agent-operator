#!/usr/bin/env bash
# Copyright 2026 Canonical Ltd.
# See LICENSE file for licensing details.

# Bootstrap Canonical Kubernetes with the Cilium Gateway API and the native
# load balancer. The RFC 2544 benchmark range keeps test VIPs away from the
# runner, Docker, pod and service networks.
set -euo pipefail

K8S_CHANNEL="${K8S_CHANNEL:-1.36-classic/stable}"
VIP_INTERFACE="dummy0"
VIP_HOST_ADDRESS="198.18.0.1/24"
VIP_POOL="${VIP_POOL:-198.18.0.10-198.18.0.20}"

# Bind the VIP subnet locally. Traffic for the VIP pool is then routed on the
# runner instead of being sent to the cloud hypervisor switch and dropped.
sudo modprobe dummy || true
sudo ip link add "${VIP_INTERFACE}" type dummy 2>/dev/null || true
sudo ip addr add "${VIP_HOST_ADDRESS}" dev "${VIP_INTERFACE}" 2>/dev/null || true
sudo ip link set "${VIP_INTERFACE}" up
ip address show "${VIP_INTERFACE}"

sudo snap install k8s --classic --channel="${K8S_CHANNEL}"
sudo k8s bootstrap
sudo k8s enable network dns local-storage gateway load-balancer
sudo k8s set \
  load-balancer.enabled=true \
  load-balancer.l2-mode=true \
  load-balancer.cidrs="${VIP_POOL}"

sudo k8s status --wait-ready --timeout 10m
sudo k8s kubectl wait \
  --for=condition=Accepted gatewayclass/ck-gateway \
  --timeout=180s

mkdir -p "${HOME}/.kube"
sudo k8s config | sudo tee "${HOME}/.kube/config" >/dev/null
chmod 600 "${HOME}/.kube/config"
