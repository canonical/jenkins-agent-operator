#!/usr/bin/env bash
# Copyright 2026 Canonical Ltd.
# See LICENSE file for licensing details.

# Create the two Juju controllers used by the suite:
#   * ck8s     - Canonical Kubernetes, hosts the Jenkins server charm
#   * localhost - LXD, hosts the machine agent charm
set -euo pipefail

K8S_CONTROLLER="ck8s"
LXD_CONTROLLER="localhost"

if ! command -v juju >/dev/null 2>&1; then
  sudo snap install juju --classic --channel=3/stable
fi

if ! sudo lxc info >/dev/null 2>&1; then
  sudo snap install lxd --channel=latest/stable
  sudo lxd init --auto
fi

if ! juju controllers --format json | grep -q "\"${LXD_CONTROLLER}\""; then
  juju bootstrap "${LXD_CONTROLLER}" "${LXD_CONTROLLER}"
fi

if ! juju clouds --client --format json | grep -q "\"${K8S_CONTROLLER}\""; then
  juju add-k8s "${K8S_CONTROLLER}" --client --kubeconfig "${HOME}/.kube/config"
fi

if ! juju controllers --format json | grep -q "\"${K8S_CONTROLLER}\""; then
  juju bootstrap "${K8S_CONTROLLER}" "${K8S_CONTROLLER}"
fi

for controller in "${LXD_CONTROLLER}" "${K8S_CONTROLLER}"; do
  juju switch "${controller}"
  juju model-defaults test-mode=true
done
juju switch "${LXD_CONTROLLER}"

juju controllers
