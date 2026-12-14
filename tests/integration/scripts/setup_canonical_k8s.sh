#!/usr/bin/env bash
# Copyright 2026 Canonical Ltd.
# See LICENSE file for licensing details.

# Bootstrap Canonical Kubernetes with the Cilium Gateway API and the native
# load balancer. The RFC 2544 benchmark range keeps test VIPs away from the
# runner, Docker, pod and service networks.
set -euo pipefail

K8S_CHANNEL="${K8S_CHANNEL:-1.36-classic/stable}"
# The self-hosted runner may already run another containerd (e.g. Docker) at
# the default paths, which makes "k8s bootstrap" fail its pre-init checks. A
# dedicated base directory lets the Canonical Kubernetes containerd coexist
# with it (supported since Canonical Kubernetes 1.36). It must live on a
# persistent filesystem: a tmpfs base directory would break the cluster on
# reboot.
CONTAINERD_BASE_DIR="${CONTAINERD_BASE_DIR:-/opt/ck8s-containerd}"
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
sudo k8s bootstrap --containerd-base-dir "${CONTAINERD_BASE_DIR}"
sudo k8s enable network dns local-storage gateway load-balancer
sudo k8s set \
  load-balancer.enabled=true \
  load-balancer.l2-mode=true \
  load-balancer.cidrs="${VIP_POOL}"

sudo k8s status --wait-ready --timeout 10m

# The load-balancer feature (MetalLB) converges after the node is Ready and
# "k8s status" reports it as disabled until the deployment is up. Gate on it
# before declaring the substrate ready.
lb_ready=false
for _ in $(seq 1 60); do
  if sudo k8s status | grep -q "load-balancer:.*enabled"; then
    lb_ready=true
    break
  fi
  sleep 5
done
if [ "${lb_ready}" != "true" ]; then
  echo "ERROR: load-balancer feature never became enabled" >&2
  sudo k8s status || true
  sudo k8s get load-balancer || true
  exit 1
fi

sudo k8s kubectl wait \
  --for=condition=Accepted gatewayclass/ck-gateway \
  --timeout=180s

# Hand the kubeconfig to the runner user: "sudo tee" creates it root-owned,
# and the user must be able to read it for "juju add-k8s" and the tests.
mkdir -p "${HOME}/.kube"
sudo k8s config | sudo tee "${HOME}/.kube/config" >/dev/null
sudo chown "$(id -u):$(id -g)" "${HOME}/.kube/config"
chmod 600 "${HOME}/.kube/config"
