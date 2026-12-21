#!/usr/bin/env bash
# Copyright 2026 Canonical Ltd.
# See LICENSE file for licensing details.

# Pack the charm under test and run the integration suite with uv + tox.
set -euo pipefail

sudo snap install charmcraft --classic --channel=latest/stable
charmcraft pack

# The suite deploys the charm on ubuntu@24.04, so select the matching packed
# base instead of whichever file `find` happens to return first.
arch="$(dpkg --print-architecture)"
charm_file="$(find . -maxdepth 1 -name "jenkins-agent_ubuntu@24.04-${arch}.charm" -print -quit)"
if [ -z "${charm_file}" ]; then
  charm_file="$(find . -maxdepth 1 -name 'jenkins-agent_ubuntu@24.04-*.charm' -print -quit)"
fi
if [ -z "${charm_file}" ]; then
  echo "No packed ubuntu@24.04 charm found" >&2
  exit 1
fi
echo "Using charm: ${charm_file}"

if ! command -v tox >/dev/null 2>&1; then
  uv tool install tox --with tox-uv
fi

tox -e integration -- --charm-file "${charm_file}" "$@"
