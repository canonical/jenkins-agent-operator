# Copyright 2026 Canonical Ltd.
# See LICENSE file for licensing details.

"""Canonical Kubernetes Gateway API helpers for the integration tests.

This module owns the Gateway API infrastructure details: gateway charm
deployment, VIP discovery and hostname routing. Test modules should not call
``kubectl`` or write ``/etc/hosts`` directly.
"""

import ipaddress
import json
import logging
import subprocess  # nosec: B404 - subprocess is required to drive kubectl and /etc/hosts
import time
from dataclasses import dataclass
from typing import Any, Iterable

import jenkinsapi.jenkins
import requests
import urllib3
from jubilant import CLIError

logger = logging.getLogger(__name__)

GATEWAY_CHARM = "gateway-api-integrator"
# gateway-api-integrator publishes a numeric series track; `latest/edge` lags
# behind and lacks the get-proxied-endpoints action the suite relies on.
GATEWAY_CHANNEL = "1/stable"
CERTIFICATES_CHARM = "self-signed-certificates"
# self-signed-certificates is published under a numeric series track, not `latest`.
CERTIFICATES_CHANNEL = "1/stable"
GATEWAY_CLASS = "ck-gateway"

VIP_NETWORK = ipaddress.IPv4Network("198.18.0.0/24")
VIP_FIRST = ipaddress.IPv4Address("198.18.0.10")
VIP_LAST = ipaddress.IPv4Address("198.18.0.20")
JENKINS_UI_HOSTNAME = "jenkins.local"
JENKINS_AGENT_HOSTNAME = "jenkins-agent.local"
HOSTS_MARKER = "jenkins-gateway-integration"
VIP_POLL_INTERVAL = 5
VIP_TIMEOUT = 900
TLS_CLIENT_TIMEOUT = 60
JENKINS_UI_READY_TIMEOUT = 600
JENKINS_UI_READY_INTERVAL = 10

urllib3.disable_warnings(urllib3.exceptions.InsecureRequestWarning)


@dataclass(frozen=True)
class GatewayEndpoint:
    """A programmed Gateway, its VIP and the URL published to the requirer."""

    application: str
    hostname: str
    vip: str
    url: str


@dataclass(frozen=True)
class GatewayEndpoints:
    """The UI and agent-discovery Gateways exposed by the test model."""

    ui: GatewayEndpoint
    agent: GatewayEndpoint

    def all(self) -> tuple[GatewayEndpoint, ...]:
        """Return both Gateway endpoints."""
        return (self.ui, self.agent)


def is_test_vip(value: str) -> bool:
    """Return whether ``value`` is a VIP from the integration-test pool."""
    try:
        address = ipaddress.IPv4Address(value)
    except (ValueError, ipaddress.AddressValueError):
        return False
    return address in VIP_NETWORK and VIP_FIRST <= address <= VIP_LAST


def model_namespace(juju: Any) -> str:
    """Return the Kubernetes namespace used by a Jubilant model."""
    model = getattr(juju, "model", "") or ""
    return model.split(":")[-1]


def deploy_gateway(juju: Any, application: str, hostname: str) -> None:
    """Deploy a Gateway API Integrator bound to the Canonical K8s GatewayClass."""
    juju.deploy(
        GATEWAY_CHARM,
        app=application,
        channel=GATEWAY_CHANNEL,
        trust=True,
        config={"gateway-class": GATEWAY_CLASS, "external-hostname": hostname},
    )


def deploy_certificates(juju: Any) -> None:
    """Deploy the self-signed CA used by the Gateway HTTPS listeners."""
    juju.deploy(CERTIFICATES_CHARM, channel=CERTIFICATES_CHANNEL, trust=True)


def wait_for_gateway_vip(application: str, namespace: str, *, timeout: int = VIP_TIMEOUT) -> str:
    """Wait until a Gateway is Programmed and has a VIP from the test pool."""
    deadline = time.monotonic() + timeout
    last_seen = "Gateway not found"
    while time.monotonic() < deadline:
        gateway = _kubectl_json("get", "gateway", "-n", namespace, application)
        if gateway:
            status = gateway.get("status") or {}
            addresses = [address.get("value") for address in status.get("addresses") or []]
            vips = [
                address
                for address in addresses
                if isinstance(address, str) and is_test_vip(address)
            ]
            programmed = any(
                condition.get("type") == "Programmed" and condition.get("status") == "True"
                for condition in status.get("conditions") or []
            )
            if vips and programmed:
                return vips[0]
            last_seen = f"addresses={addresses!r} programmed={programmed}"
        time.sleep(VIP_POLL_INTERVAL)
    raise AssertionError(
        f"Gateway {namespace}/{application} did not receive a Programmed VIP "
        f"in {VIP_FIRST}-{VIP_LAST} within {timeout}s: {last_seen}"
    )


def install_runner_hosts(endpoints: Iterable[GatewayEndpoint]) -> None:
    """Map the Gateway hostnames to their VIPs on the test runner."""
    subprocess.run(  # nosec: B603 B607 - the script only appends test VIP host entries
        ["sudo", "sh", "-c", _hosts_script(endpoints)],
        check=True,
        timeout=60,
    )


def install_unit_hosts(
    juju: Any,
    application: str,
    endpoints: Iterable[GatewayEndpoint],
    hostname_overrides: dict[str, str] | None = None,
) -> None:
    """Map the Gateway hostnames to their VIPs inside an external agent unit.

    Args:
        juju: Juju connection to the model hosting the agent unit.
        application: The agent application whose unit to configure.
        endpoints: The Gateway endpoints to map in the unit's /etc/hosts.
        hostname_overrides: Optional ``hostname -> address`` substitutions. Used
            for the in-cluster relay: the agent reaches ``jenkins-agent.local``
            via the relay's ClusterIP (a real-backend service reachable from the
            LXD container) instead of the raw Gateway VIP, which is not
            routable from that network. See :func:`deploy_agent_relay`.
    """
    overrides = hostname_overrides or {}
    unit = f"{application}/0"
    entries = "".join(
        f"{overrides.get(e.hostname, e.vip)} {e.hostname} {HOSTS_MARKER}\n" for e in endpoints
    )
    # Juju serialises the remote command before the unit shell runs it, which
    # corrupts a compound ``sh -c`` script and its nested quotes. Drive sed and
    # tee as plain commands and send the hosts content over stdin instead.
    juju.cli("ssh", unit, "--", "sudo", "sed", "-i", f"/{HOSTS_MARKER}/d", "/etc/hosts")
    juju.cli("ssh", unit, "--", "sudo", "tee", "-a", "/etc/hosts", stdin=entries)


def get_test_ca(juju: Any, application: str, hostname: str, *, timeout: int = 300) -> str:
    """Fetch the Gateway test CA through the get-certificate action.

    The certificates relation can still be reconciling when a Gateway first
    reports Programmed, so poll briefly for the action to succeed.

    Args:
        juju: The Juju connection to the model owning the Gateway application.
        application: The Gateway API Integrator application name.
        hostname: The Gateway external hostname whose certificate to fetch.
        timeout: Maximum number of seconds to wait for the action to succeed.

    Returns:
        The test CA certificate in PEM format.
    """
    deadline = time.monotonic() + timeout
    last_error = "the action was never attempted"
    while time.monotonic() < deadline:
        try:
            action = juju.run(
                f"{application}/0", "get-certificate", {"hostname": hostname}, wait=120
            )
        except (CLIError, TimeoutError) as exc:
            last_error = str(exc)
        else:
            if action.status == "completed" and action.results.get("ca"):
                return str(action.results["ca"])
            last_error = f"action status {action.status!r}: {action.message}"
        time.sleep(VIP_POLL_INTERVAL)
    raise AssertionError(f"Could not fetch the test CA from {application}: {last_error}")


def install_unit_ca(juju: Any, application: str, ca: str) -> None:
    """Trust the Gateway test CA inside an external agent unit.

    The agent downloads agent.jar with curl and connects over a WebSocket, and
    both verify the Gateway's self-signed certificate against the system trust
    store. update-ca-certificates also syncs the store into the JVM cacerts,
    which the agent's Java process uses.
    """
    unit = f"{application}/0"
    directory = "/usr/local/share/ca-certificates"
    path = f"{directory}/jenkins-gateway-integration-ca.crt"
    pem = ca if ca.endswith("\n") else f"{ca}\n"
    juju.cli("ssh", unit, "--", "sudo", "mkdir", "-p", directory)
    juju.cli("ssh", unit, "--", "sudo", "tee", path, stdin=pem)
    juju.cli("ssh", unit, "--", "sudo", "update-ca-certificates")


def prepare_external_agent_unit(
    agent_juju: Any,
    k8s_juju: Any,
    application: str,
    endpoints: Iterable[GatewayEndpoint],
    ca_source: GatewayEndpoint,
    relay_cluster_ip: str | None = None,
) -> None:
    """Point an external agent unit at the Gateways and trust the test CA.

    Args:
        agent_juju: Juju connection to the model hosting the agent unit.
        k8s_juju: Juju connection to the model hosting the Gateways.
        application: The agent application whose unit to prepare.
        endpoints: The Gateway endpoints to map in the unit's /etc/hosts.
        ca_source: The Gateway endpoint whose certificate identifies the test CA.
        relay_cluster_ip: The in-cluster relay's ClusterIP (see
            :func:`deploy_agent_relay`). When set, the unit's
            ``jenkins-agent.local`` entry points at the relay instead of the raw
            agent Gateway VIP, because that VIP is not routable from the LXD
            agent container. Other hostnames keep their VIP.
    """
    overrides: dict[str, str] = {}
    if relay_cluster_ip is not None:
        overrides[JENKINS_AGENT_HOSTNAME] = relay_cluster_ip
    install_unit_hosts(agent_juju, application, endpoints, hostname_overrides=overrides)
    ca = get_test_ca(k8s_juju, ca_source.application, ca_source.hostname)
    install_unit_ca(agent_juju, application, ca)


# ---------------------------------------------------------------------------
# In-cluster relay for the agent -> Gateway VIP path
# ---------------------------------------------------------------------------
# WHY THIS IS REQUIRED (a substrate limitation, not a test convenience):
#
# The jenkins-agent machine charm runs in an LXD container on the "localhost"
# cloud, attached to the unmanaged LXD bridge (lxdbr0). On the current
# Canonical Kubernetes substrate (CK 1.36.x bundling Cilium 1.19.4) a Cilium
# Gateway VIP is reachable only from host-process sockets (Cilium socket-LB)
# and from Cilium-managed pod interfaces. A packet that originates on the LXD
# bridge and is addressed to a Gateway VIP is never load-balanced to the
# Gateway's Envoy, for two independent reasons:
#
#   1. MetalLB does not announce Gateway VIPs at all. Cilium omits the
#      ``kubernetes.io/service-name`` label on the EndpointSlice it creates for
#      a Gateway's LoadBalancer Service, so MetalLB cannot map the slice and
#      skips the announcement (cilium/cilium#45209; fixed in Cilium 1.19.5 but
#      not yet shipped in a Canonical Kubernetes release).
#   2. Even once announced and ARP-resolved, the container->VIP packets are
#      blackholed at the host: no Cilium datapath hook covers the unmanaged
#      bridge interface, and the Gateway's Envoy listeners bind host loopback
#      only, reachable solely through Cilium's internal redirect machinery.
#
# Verified on the testbed: LXD container -> ordinary LoadBalancer VIP /
# ClusterIP with a real pod backend = OK; LXD container -> Gateway VIP =
# blackholed; pod -> Gateway VIP = OK; host process -> Gateway VIP = OK.
#
# The relay is a plain in-cluster L4 (TCP) workload deployed into the test
# model's own namespace. The agent's /etc/hosts maps ``jenkins-agent.local`` to
# the relay's ClusterIP (a normal service with a real pod backend, which IS
# reachable from LXD) instead of the raw VIP, and the relay forwards those bytes
# to the dynamically-discovered Gateway VIP. It is a byte pipe: it terminates no
# TLS, so the agent's TLS/SNI and WebSocket handshake still run end-to-end
# against the real Gateway Envoy, which terminates TLS with the self-signed test
# certificate and routes over the real HTTPRoute to Jenkins. The single
# deviation from "agent dials the VIP directly" is that the agent's first TCP
# hop lands on the relay rather than the VIP.
#
# The relay lives in the Juju model namespace, so ``juju destroy-model`` removes
# it automatically; there is no host-network mutation and no orphaned process.
# Tracked upstream: Canonical Kubernetes should bundle Cilium >= 1.19.5 and
# provide a Gateway-VIP datapath for non-pod, non-host clients.
AGENT_RELAY_NAME = "jenkins-agent-gateway-relay"
AGENT_RELAY_IMAGE = "python:alpine"
AGENT_RELAY_PORT = 443
RELAY_DEPLOY_TIMEOUT = 240

# Minimal stdlib-only TCP forwarder. It reads its target from the environment so
# the test can inject the dynamically-discovered Gateway VIP at deploy time.
_RELAY_SCRIPT = """\
import os
import socket
import threading

# L4 byte pipe: forward each accepted connection verbatim to the Gateway VIP.
# No TLS termination, so the agent's TLS/SNI and WebSocket pass through to the
# real Gateway Envoy unchanged.
LISTEN_PORT = int(os.environ.get("RELAY_LISTEN_PORT", "443"))
TARGET_HOST = os.environ["RELAY_TARGET_HOST"]
TARGET_PORT = int(os.environ.get("RELAY_TARGET_PORT", str(LISTEN_PORT)))


def _pipe(source: socket.socket, destination: socket.socket) -> None:
    try:
        while True:
            data = source.recv(65536)
            if not data:
                break
            destination.sendall(data)
    except OSError:
        pass
    finally:
        try:
            destination.shutdown(socket.SHUT_WR)
        except OSError:
            pass


def _handle(client: socket.socket) -> None:
    try:
        upstream = socket.create_connection((TARGET_HOST, TARGET_PORT), timeout=30)
    except OSError:
        client.close()
        return
    threading.Thread(target=_pipe, args=(client, upstream), daemon=True).start()
    _pipe(upstream, client)
    client.close()
    upstream.close()


def main() -> None:
    server = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
    server.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
    server.bind(("0.0.0.0", LISTEN_PORT))
    server.listen(256)
    print(f"relay listening on :{LISTEN_PORT} -> {TARGET_HOST}:{TARGET_PORT}", flush=True)
    while True:
        client, _ = server.accept()
        threading.Thread(target=_handle, args=(client,), daemon=True).start()


if __name__ == "__main__":
    main()
"""


def deploy_agent_relay(
    namespace: str,
    vip: str,
    *,
    port: int = AGENT_RELAY_PORT,
    timeout: int = RELAY_DEPLOY_TIMEOUT,
) -> str:
    """Deploy the in-cluster L4 relay in front of the agent Gateway VIP.

    See the relay documentation block above for why this is required. The relay
    is a TCP byte pipe (it terminates no TLS) running as a Deployment plus a
    ClusterIP Service in ``namespace``; the agent's /etc/hosts maps
    ``jenkins-agent.local`` to the returned ClusterIP and the relay forwards
    those bytes to ``vip:port`` (the dynamically-discovered Gateway address).

    Args:
        namespace: The test model's Kubernetes namespace. The relay is created
            here so ``juju destroy-model`` removes it automatically.
        vip: The agent Gateway VIP the relay forwards to.
        port: The TCP port to relay (443 for the agent's HTTPS URL).
        timeout: Seconds to wait for the relay Deployment to become available.

    Returns:
        The relay Service's ClusterIP, which is reachable from the LXD agent
        container unlike the raw Gateway VIP.
    """
    ipaddress.IPv4Address(vip)  # fail fast on a malformed VIP
    label = {"app": AGENT_RELAY_NAME}
    resources = [
        {
            "apiVersion": "v1",
            "kind": "ConfigMap",
            "metadata": {"name": AGENT_RELAY_NAME, "namespace": namespace},
            "data": {"relay.py": _RELAY_SCRIPT},
        },
        {
            "apiVersion": "apps/v1",
            "kind": "Deployment",
            "metadata": {"name": AGENT_RELAY_NAME, "namespace": namespace},
            "spec": {
                "replicas": 1,
                "selector": {"matchLabels": label},
                "template": {
                    "metadata": {"labels": label},
                    "spec": {
                        "containers": [
                            {
                                "name": "relay",
                                "image": AGENT_RELAY_IMAGE,
                                "command": ["python", "/relay/relay.py"],
                                "ports": [{"containerPort": port}],
                                "env": [
                                    {"name": "RELAY_LISTEN_PORT", "value": str(port)},
                                    {"name": "RELAY_TARGET_HOST", "value": vip},
                                    {"name": "RELAY_TARGET_PORT", "value": str(port)},
                                ],
                                "volumeMounts": [{"name": "relay", "mountPath": "/relay"}],
                                "readinessProbe": {
                                    "tcpSocket": {"port": port},
                                    "initialDelaySeconds": 2,
                                    "periodSeconds": 5,
                                },
                            }
                        ],
                        "volumes": [{"name": "relay", "configMap": {"name": AGENT_RELAY_NAME}}],
                    },
                },
            },
        },
        {
            "apiVersion": "v1",
            "kind": "Service",
            "metadata": {"name": AGENT_RELAY_NAME, "namespace": namespace},
            "spec": {
                "type": "ClusterIP",
                "selector": label,
                "ports": [{"port": port, "targetPort": port}],
            },
        },
    ]
    for resource in resources:
        _kubectl_apply(json.dumps(resource))
    wait = subprocess.run(  # nosec: B603 B607 - fixed kubectl verbs and test-derived values
        [
            "sudo",
            "k8s",
            "kubectl",
            "wait",
            "-n",
            namespace,
            "--for=condition=available",
            f"deployment/{AGENT_RELAY_NAME}",
            f"--timeout={timeout}s",
        ],
        capture_output=True,
        text=True,
        check=False,
        timeout=timeout + 30,
    )
    if wait.returncode != 0:
        raise AssertionError(
            f"agent relay Deployment not available in {namespace}: {wait.stderr.strip()}"
        )
    service = _kubectl_json("get", "svc", AGENT_RELAY_NAME, "-n", namespace)
    cluster_ip = ((service or {}).get("spec") or {}).get("clusterIP")
    if not cluster_ip or cluster_ip == "None":
        raise AssertionError(f"agent relay Service has no ClusterIP: {service}")
    return str(cluster_ip)


def new_gateway_client(
    endpoint: GatewayEndpoint, username: str, password: str
) -> jenkinsapi.jenkins.Jenkins:
    """Build a Jenkins client that trusts the Gateway's self-signed certificate."""
    return jenkinsapi.jenkins.Jenkins(
        baseurl=endpoint.url,
        username=username,
        password=password,
        ssl_verify=False,
        timeout=TLS_CLIENT_TIMEOUT,
    )


def get_login_page(endpoint: GatewayEndpoint) -> requests.Response:
    """Fetch the Jenkins login page through a Gateway VIP."""
    # The Gateway serves a self-signed certificate from the test CA.
    return requests.get(  # nosec: B501 - the test CA is self-signed
        f"{endpoint.url}/login", verify=False, timeout=TLS_CLIENT_TIMEOUT
    )


def wait_for_login_page(endpoint: GatewayEndpoint) -> requests.Response:
    """Poll the Jenkins login page until the Gateway backend is ready.

    Jenkins needs a short warm-up after the unit reports active before the
    Gateway backend serves requests, so a single probe can race a 503.
    """
    deadline = time.monotonic() + JENKINS_UI_READY_TIMEOUT
    response = get_login_page(endpoint)
    while response.status_code != 200 and time.monotonic() < deadline:
        time.sleep(JENKINS_UI_READY_INTERVAL)
        response = get_login_page(endpoint)
    return response


def _hosts_script(endpoints: Iterable[GatewayEndpoint]) -> str:
    entries = [f"{endpoint.vip} {endpoint.hostname} {HOSTS_MARKER}" for endpoint in endpoints]
    lines = [f"sed -i '/{HOSTS_MARKER}/d' /etc/hosts"]
    lines.extend(f"echo '{entry}' >> /etc/hosts" for entry in entries)
    return "\n".join(lines)


def _kubectl_json(*arguments: str) -> dict[str, Any] | None:
    try:
        result = subprocess.run(  # nosec: B603 B607 - the arguments are fixed kubectl verbs
            ["sudo", "k8s", "kubectl", *arguments, "-o", "json"],
            capture_output=True,
            text=True,
            check=False,
            timeout=60,
        )
    except (OSError, subprocess.TimeoutExpired) as exc:
        logger.warning("kubectl failed: %s", exc)
        return None
    if result.returncode != 0:
        logger.debug("kubectl %s: %s", " ".join(arguments), result.stderr.strip())
        return None
    try:
        return json.loads(result.stdout)
    except json.JSONDecodeError:
        logger.warning("kubectl returned invalid JSON: %s", result.stdout[:200])
        return None


def _kubectl_apply(manifest: str) -> None:
    """Apply a single Kubernetes manifest (JSON or YAML) read from stdin."""
    result = subprocess.run(  # nosec: B603 B607 - the manifest is built from fixed test values
        ["sudo", "k8s", "kubectl", "apply", "-f", "-"],
        input=manifest,
        capture_output=True,
        text=True,
        check=False,
        timeout=60,
    )
    if result.returncode != 0:
        raise RuntimeError(f"kubectl apply failed: {result.stderr.strip()}")
