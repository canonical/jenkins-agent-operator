#!/usr/bin/env bash
# Copyright 2026 Canonical Ltd.
# See LICENSE file for licensing details.

# Reclaim disk space on Ubuntu runners before pulling the Canonical Kubernetes,
# Cilium, Jenkins and agent images used by the integration suite.
set -euo pipefail

echo "Disk usage before cleanup:"
df -h

sudo rm -rf /usr/share/dotnet
sudo rm -rf /opt/ghc
sudo rm -rf /usr/local/lib/android
sudo rm -rf /opt/hostedtoolcache/CodeQL
sudo rm -rf /usr/local/share/boost
sudo rm -rf "${AGENT_TOOLSDIRECTORY:-/opt/hostedtoolcache}"
sudo docker system prune --all --force || true
sudo apt-get clean

echo "Disk usage after cleanup:"
df -h
