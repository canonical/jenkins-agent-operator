#!/usr/bin/env bash
# Copyright 2026 Canonical Ltd.
# See LICENSE file for licensing details.

# Best-effort diagnostics for the Gateway API integration lane. This script
# must never fail the job, so every command is guarded.
set +e

echo "=== Juju controllers ==="
juju controllers || true

echo "=== Juju models ==="
juju models || true

for model in $(juju models --format json 2>/dev/null | jq -r '.models[]."short-name"'); do
  echo "=== Juju status: ${model} ==="
  juju status -m "${model}" --relations --storage --color=false || true
done

echo "=== Gateway API resources ==="
sudo k8s kubectl get gatewayclass,gateway,httproute,svc,pods -A -o wide || true

echo "=== Gateway details ==="
sudo k8s kubectl describe gateway -A || true

echo "=== Gateway VIP network ==="
ip address show dummy0 || true
ip route || true
cat /etc/hosts || true

echo "=== Disk usage ==="
df -h || true
