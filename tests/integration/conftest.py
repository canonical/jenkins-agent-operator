# Copyright 2025 Canonical Ltd.
# See LICENSE file for licensing details.

"""Fixtures for Jenkins-agent-k8s-operator charm integration tests."""

import json
import logging
import os
import platform
import socket
import textwrap
import time
import typing
from dataclasses import dataclass
from urllib.parse import urlparse

import docker
import jenkinsapi
import jubilant
import pytest

from tests.integration import JENKINS_AGENT_EXECUTORS

from .gateway import (
    JENKINS_AGENT_HOSTNAME,
    JENKINS_UI_HOSTNAME,
    GatewayEndpoint,
    GatewayEndpoints,
    deploy_agent_relay,
    deploy_certificates,
    deploy_gateway,
    install_runner_hosts,
    model_namespace,
    new_gateway_client,
    prepare_external_agent_unit,
    wait_for_gateway_vip,
    wait_for_login_page,
)

logger = logging.getLogger(__name__)

JENKINS_APPLICATION_NAME = "jenkins-k8s"
JENKINS_AGENT_APPLICATION_NAME = "jenkins-agent"
JENKINS_AGENT_HOME = "/srv/jenkins-agent"
JENKINS_AGENT_USER = "jenkins-agent-test"
ANY_CHARM_APPLICATION_NAME = "any-charm"
# Controller names are overridable so the suite can run against an existing
# testbed (for example `concierge-k8s`/`concierge-lxd`) instead of only CI.
K8S_CONTROLLER_NAME = os.environ.get("JENKINS_K8S_CONTROLLER", "ck8s")
LXD_CONTROLLER_NAME = os.environ.get("JENKINS_LXD_CONTROLLER", "localhost")
UI_GATEWAY_APPLICATION_NAME = "jenkins-ui-gateway"
AGENT_GATEWAY_APPLICATION_NAME = "jenkins-agent-gateway"
CERTIFICATES_APPLICATION_NAME = "self-signed-certificates"
SECONDS_PER_MINUTE = 60
JENKINS_DEPLOY_TIMEOUT = 25 * SECONDS_PER_MINUTE
AGENT_DEPLOY_TIMEOUT = 20 * SECONDS_PER_MINUTE
ANY_CHARM_DEPLOY_TIMEOUT = 15 * SECONDS_PER_MINUTE
GATEWAY_DEPLOY_TIMEOUT = 20 * SECONDS_PER_MINUTE
GATEWAY_READY_TIMEOUT = 15 * SECONDS_PER_MINUTE
GATEWAY_VIP_POLL_INTERVAL = 5
DOCKER_HEALTH_RETRIES = 10
DOCKER_HEALTH_INTERVAL = 1


@pytest.fixture(scope="module", name="charm")
def charm_fixture(request: pytest.FixtureRequest) -> str:
    """The path to charm."""
    charm = request.config.getoption("--charm-file")
    assert charm, "Charm file not provided"
    # An absolute path stops Juju treating the argument as a charm name, which
    # is ambiguous when a same-named charm also exists on CharmHub.
    return os.path.abspath(charm)


@pytest.fixture(scope="module", name="keep_models")
def keep_models_fixture(request: pytest.FixtureRequest):
    """Whether to keep models after testing."""
    return request.config.option.keep_models


@pytest.fixture(scope="module", name="juju")
def juju_fixture(keep_models: bool):
    """The LXD model that hosts the machine agent."""
    with jubilant.temp_model(controller=LXD_CONTROLLER_NAME, keep=keep_models) as juju:
        yield juju


@pytest.fixture(scope="module", name="use_docker")
def use_docker_fixture(request: pytest.FixtureRequest):
    """Whether to use Docker to host Jenkins for testing."""
    return request.config.getoption("--use-docker")


@pytest.fixture(scope="module", name="arch")
def arch_fixture():
    """Get the current machine architecture."""
    arch = platform.uname().processor
    if arch in ("aarch64", "arm64"):
        return "arm64"
    if arch in ("ppc64le", "ppc64el"):
        return "ppc64el"
    if arch in ("x86_64", "amd64"):
        return "amd64"
    if arch in ("s390x",):
        return "s390x"
    raise NotImplementedError(f"Unimplemented arch {arch}")


@pytest.fixture(scope="module", name="k8s_juju")
def k8s_juju_fixture(use_docker: bool, keep_models: bool):
    """The Canonical Kubernetes model that hosts the Jenkins server."""
    if use_docker:
        yield None
        return

    with jubilant.temp_model(controller=K8S_CONTROLLER_NAME, keep=keep_models) as juju:
        yield juju


@dataclass
class JenkinsServer:
    """Information about Jenkins server.

    Attributes:
        address: Server address.
        port: Server port.
        username: Server admin username.
        password: Server admin password.
        gateway: Gateway API endpoints, when the server runs on Kubernetes.
    """

    address: str
    username: str
    password: str
    port: str = "8080"
    gateway: GatewayEndpoints | None = None


def _get_juju_jenkins_server_password(juju: jubilant.Juju, application: str):
    """Get Juju deployed Jenkins server password."""
    result = juju.run(f"{application}/0", "get-admin-password")
    password = result.results.get("password", "")
    assert password, f"Failed to get password from results: {result}"
    return password


def _deploy_gateways(k8s_juju: jubilant.Juju) -> None:
    """Deploy the UI and agent-discovery Gateways with a shared self-signed CA."""
    deploy_certificates(k8s_juju)
    deploy_gateway(k8s_juju, UI_GATEWAY_APPLICATION_NAME, JENKINS_UI_HOSTNAME)
    deploy_gateway(k8s_juju, AGENT_GATEWAY_APPLICATION_NAME, JENKINS_AGENT_HOSTNAME)
    k8s_juju.integrate(
        f"{UI_GATEWAY_APPLICATION_NAME}:certificates",
        f"{CERTIFICATES_APPLICATION_NAME}:certificates",
    )
    k8s_juju.integrate(
        f"{AGENT_GATEWAY_APPLICATION_NAME}:certificates",
        f"{CERTIFICATES_APPLICATION_NAME}:certificates",
    )
    k8s_juju.wait(jubilant.all_active, timeout=GATEWAY_DEPLOY_TIMEOUT)


def _proxied_gateway_url(k8s_juju: jubilant.Juju, application: str) -> str:
    """Read the URL published by a Gateway API Integrator application.

    The URL is published once the ingress relation reconciles, so poll briefly
    rather than assuming a single action call is enough.
    """
    deadline = time.monotonic() + GATEWAY_READY_TIMEOUT
    last_proxied: dict = {}
    while time.monotonic() < deadline:
        result = k8s_juju.run(f"{application}/0", "get-proxied-endpoints")
        last_proxied = json.loads(result.results["proxied-endpoints"])
        try:
            return last_proxied[JENKINS_APPLICATION_NAME]["url"]
        except (KeyError, TypeError):
            time.sleep(GATEWAY_VIP_POLL_INTERVAL)
    raise AssertionError(
        f"Gateway {application} did not publish a URL for {JENKINS_APPLICATION_NAME}: "
        f"{last_proxied!r}"
    )


def _resolve_gateway_endpoints(k8s_juju: jubilant.Juju) -> GatewayEndpoints:
    """Read the dynamically allocated VIP and URL for each Gateway."""
    namespace = model_namespace(k8s_juju)
    ui = GatewayEndpoint(
        application=UI_GATEWAY_APPLICATION_NAME,
        hostname=JENKINS_UI_HOSTNAME,
        vip=wait_for_gateway_vip(
            UI_GATEWAY_APPLICATION_NAME, namespace, timeout=GATEWAY_READY_TIMEOUT
        ),
        url=_proxied_gateway_url(k8s_juju, UI_GATEWAY_APPLICATION_NAME),
    )
    agent = GatewayEndpoint(
        application=AGENT_GATEWAY_APPLICATION_NAME,
        hostname=JENKINS_AGENT_HOSTNAME,
        vip=wait_for_gateway_vip(
            AGENT_GATEWAY_APPLICATION_NAME, namespace, timeout=GATEWAY_READY_TIMEOUT
        ),
        url=_proxied_gateway_url(k8s_juju, AGENT_GATEWAY_APPLICATION_NAME),
    )
    endpoints = GatewayEndpoints(ui=ui, agent=agent)
    install_runner_hosts(endpoints.all())
    return endpoints


def _deploy_jenkins_server_juju(
    agent_juju: jubilant.Juju, k8s_juju: jubilant.Juju
) -> JenkinsServer:
    """Deploy Jenkins on Canonical K8s and expose it through Gateway API."""
    _deploy_gateways(k8s_juju)
    k8s_juju.deploy(JENKINS_APPLICATION_NAME, channel="latest/edge")
    k8s_juju.wait(jubilant.all_active, timeout=JENKINS_DEPLOY_TIMEOUT)
    unit_status = (
        k8s_juju.status().get_units(JENKINS_APPLICATION_NAME).get(f"{JENKINS_APPLICATION_NAME}/0")
    )
    assert unit_status, f"Unit status not found for {JENKINS_APPLICATION_NAME}"
    password = _get_juju_jenkins_server_password(
        juju=k8s_juju, application=JENKINS_APPLICATION_NAME
    )
    k8s_model = k8s_juju.model
    assert k8s_model, "Kubernetes model not found"
    k8s_model_name = k8s_model.removeprefix(f"{K8S_CONTROLLER_NAME}:")
    k8s_juju.cli(
        "offer",
        "--controller",
        K8S_CONTROLLER_NAME,
        f"{k8s_model_name}.{JENKINS_APPLICATION_NAME}:agent",
        JENKINS_APPLICATION_NAME,
        include_model=False,
    )
    agent_juju.consume(f"{K8S_CONTROLLER_NAME}:{k8s_model_name}.{JENKINS_APPLICATION_NAME}")
    k8s_juju.integrate(
        f"{JENKINS_APPLICATION_NAME}:ingress",
        f"{UI_GATEWAY_APPLICATION_NAME}:gateway",
    )
    k8s_juju.integrate(
        f"{JENKINS_APPLICATION_NAME}:agent-discovery-ingress",
        f"{AGENT_GATEWAY_APPLICATION_NAME}:gateway",
    )
    k8s_juju.wait(jubilant.all_active, timeout=GATEWAY_READY_TIMEOUT)
    gateway = _resolve_gateway_endpoints(k8s_juju)
    # The Jenkins pod reports active (Juju/Pebble) while the JVM still returns
    # 503 during warm-up. Gate on the app actually serving the login page so
    # every client built from this fixture -- jenkins_client polls on
    # construction, and the gateway clients too -- gets a warm Jenkins instead
    # of racing its startup.
    wait_for_login_page(gateway.ui)
    return JenkinsServer(
        address=unit_status.address,
        username="admin",
        password=password,
        gateway=gateway,
    )


def _deploy_jenkins_server_docker():
    """Deploy Jenkins server via host Docker."""
    client = docker.from_env()
    container = client.containers.run(
        image="docker.io/jenkins/jenkins:lts-jdk17",
        name="jenkins",
        detach=True,
        ports={
            "8080": 8080,
        },
        # Restart is required due to Jenkins requiring restart after plugin installation. When
        # Jenkins server exits, the Docker container will also exit.
        restart_policy={"Name": "always"},
        # Bypass setup wizard to simplify testing
        environment={"JAVA_OPTS": "-Djenkins.install.runSetupWizard=false"},
    )

    attempt = 0
    while (
        run_result := container.exec_run(cmd=["curl", "--fail", "-v", "localhost:8080/health"])
    ).exit_code != 0 and attempt < DOCKER_HEALTH_RETRIES:
        attempt += 1
        time.sleep(DOCKER_HEALTH_INTERVAL)
    assert run_result.exit_code == 0, "Unable to run Jenkins server in Docker."

    # Required to successfully register agent
    result = container.exec_run(["jenkins-plugin-cli", "--plugins", "instance-identity"])
    assert result.exit_code == 0, "Failed to install instance-identity plugin"

    # Getting host IP address is required to access Jenkins from a charm VM host.
    s = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
    s.connect(("8.8.8.8", 80))
    host_ip_addr = s.getsockname()[0]
    s.close()

    # Ignore B106:hardcoded_password_funcarg, the Docker server is launched without user creds.
    return JenkinsServer(address=str(host_ip_addr), username="", password="")  # nosec: B106


@pytest.fixture(scope="module", name="jenkins_server")
def jenkins_server_fixture(
    juju: jubilant.Juju, k8s_juju: jubilant.Juju | None, use_docker: bool
) -> JenkinsServer:
    """Deploy the Jenkins server used by the suite."""
    system_arch = platform.uname().processor
    logger.info("system arch: %s", system_arch)
    if use_docker:
        logger.info("Deploying Jenkins server via Docker: %s", system_arch)
        return _deploy_jenkins_server_docker()
    if k8s_juju is None:
        raise RuntimeError("A Kubernetes controller is required when not using Docker")
    logger.info("Deploying Jenkins server via Juju: %s", system_arch)
    return _deploy_jenkins_server_juju(agent_juju=juju, k8s_juju=k8s_juju)


@pytest.fixture(scope="module", name="jenkins_client")
def jenkins_client_fixture(
    jenkins_server: JenkinsServer, use_docker: bool
) -> jenkinsapi.jenkins.Jenkins:
    """The Jenkins server client, addressed directly at the unit."""
    if use_docker:
        client = jenkinsapi.jenkins.Jenkins(
            baseurl=f"http://{jenkins_server.address}:{jenkins_server.port}"
        )
        client.safe_restart()
        return client

    # Jenkins serves under the ingress path prefix (set via --prefix), so direct
    # unit access must include it or the API returns 404.
    prefix = ""
    if jenkins_server.gateway is not None:
        prefix = urlparse(jenkins_server.gateway.ui.url).path
    return jenkinsapi.jenkins.Jenkins(
        baseurl=f"http://{jenkins_server.address}:{jenkins_server.port}{prefix}",
        username=jenkins_server.username,
        password=jenkins_server.password,
    )


@pytest.fixture(scope="module", name="gateway_endpoints")
def gateway_endpoints_fixture(jenkins_server: JenkinsServer) -> GatewayEndpoints | None:
    """The dynamically allocated Gateway endpoints, when on Kubernetes."""
    return jenkins_server.gateway


@pytest.fixture(scope="module", name="gateway_ui_client")
def gateway_ui_client_fixture(
    jenkins_server: JenkinsServer, gateway_endpoints: GatewayEndpoints | None
) -> jenkinsapi.jenkins.Jenkins:
    """A Jenkins client routed through the public UI Gateway."""
    if gateway_endpoints is None:
        pytest.skip("Gateway API ingress requires a Juju-deployed Jenkins server")
    return new_gateway_client(
        gateway_endpoints.ui, jenkins_server.username, jenkins_server.password
    )


@pytest.fixture(scope="module", name="gateway_agent_client")
def gateway_agent_client_fixture(
    jenkins_server: JenkinsServer, gateway_endpoints: GatewayEndpoints | None
) -> jenkinsapi.jenkins.Jenkins:
    """A Jenkins client routed through the agent-discovery Gateway."""
    if gateway_endpoints is None:
        pytest.skip("Gateway API ingress requires a Juju-deployed Jenkins server")
    return new_gateway_client(
        gateway_endpoints.agent, jenkins_server.username, jenkins_server.password
    )


@pytest.fixture(scope="module", name="agent_gateway_relay")
def agent_gateway_relay_fixture(
    k8s_juju: jubilant.Juju | None,
    gateway_endpoints: GatewayEndpoints | None,
):
    """Deploy the in-cluster relay in front of the agent Gateway VIP.

    The relay is required because the LXD agent container cannot reach the
    Gateway VIP directly -- see gateway.py's relay documentation block for the
    full substrate explanation (MetalLB does not announce Gateway VIPs and the
    Cilium datapath does not deliver bridge-origin traffic to the Gateway's
    Envoy). The relay is a normal in-cluster Deployment+Service, so it is torn
    down automatically with the model. It yields the relay's ClusterIP -- a
    real-backend service reachable from LXD -- or ``None`` on the Docker lane,
    which has no Gateway VIP.
    """
    if gateway_endpoints is None:
        yield None
        return
    assert k8s_juju is not None
    namespace = model_namespace(k8s_juju)
    cluster_ip = deploy_agent_relay(namespace, gateway_endpoints.agent.vip)
    logger.info(
        "agent gateway relay: ClusterIP %s -> Gateway VIP %s",
        cluster_ip,
        gateway_endpoints.agent.vip,
    )
    yield cluster_ip


@pytest.fixture(scope="module", name="jenkins_agent_application", params=["ubuntu@24.04"])
def jenkins_agent_application_fixture(
    juju: jubilant.Juju,
    charm: str,
    request: typing.Any,
    arch: str,
    gateway_endpoints: GatewayEndpoints | None,
    k8s_juju: jubilant.Juju | None,
    agent_gateway_relay: str | None,
):
    """Build and deploy the charm."""
    juju.deploy(
        charm,
        app=JENKINS_AGENT_APPLICATION_NAME,
        num_units=1,
        base=request.param,
        # Use non-default values so the integration suite exercises the user/home
        # configuration against a real unit rather than only checking templates.
        config={
            "jenkins_agent_labels": "machine",
            "jenkins_agent_executors": JENKINS_AGENT_EXECUTORS,
            "agent_user": JENKINS_AGENT_USER,
            "jenkins_home": JENKINS_AGENT_HOME,
        },
        constraints={"arch": arch},
    )
    juju.wait(jubilant.all_agents_idle, timeout=AGENT_DEPLOY_TIMEOUT)
    if gateway_endpoints is not None:
        # The Gateways serve self-signed certificates; map their hostnames and
        # trust the test CA on the agent unit before it ever connects. The agent
        # reaches jenkins-agent.local through the in-cluster relay because the
        # raw Gateway VIP is not routable from the LXD agent container.
        assert k8s_juju is not None
        prepare_external_agent_unit(
            juju,
            k8s_juju,
            JENKINS_AGENT_APPLICATION_NAME,
            gateway_endpoints.all(),
            gateway_endpoints.ui,
            relay_cluster_ip=agent_gateway_relay,
        )
    return JENKINS_AGENT_APPLICATION_NAME


def _register_agent_node(jenkins_client: jenkinsapi.jenkins.Jenkins, model_name: str):
    """Register agent node.

    Args:
        jenkins_client: Jenkins server client.
        model_name: Juju model name (used for model-prefixed agent name).
    """
    agent_node_meta = {
        "num_executors": 1,
        "node_description": "Test JNLP Node on Docker",
        "remote_fs": JENKINS_AGENT_HOME,
        "labels": "machine",
        "exclusive": True,
    }
    node_name = f"{model_name}-{JENKINS_AGENT_APPLICATION_NAME}-0"
    jenkins_client.nodes.create_node(node_name, agent_node_meta)
    script = (
        f'println(jenkins.model.Jenkins.getInstance().getComputer("{node_name}").getJnlpMac())'
    )
    secret = jenkins_client.run_groovy_script(script).strip()
    return secret


def _generate_any_charm_src_overwrite(jenkins_server_url: str, agent_node_secret: str):
    """Generate any charm src.

    Args:
        jenkins_server_url: URL of the Jenkins server.
        agent_node_secret: Secret token for the agent node.
    """
    return {
        "any_charm.py": textwrap.dedent(
            f"""\
        import logging
        from any_charm_base import AnyCharmBase

        logger = logging.getLogger(__name__)

        AGENT_RELATION="require-jenkins-agent-v0"

        class AnyCharm(AnyCharmBase):
            def __init__(self, *args, **kwargs):
                super().__init__(*args, **kwargs)
                self.framework.observe(self.on[AGENT_RELATION].relation_changed, self._reconcile)

            def _reconcile(self, event):
                relation = self.model.get_relation(AGENT_RELATION)
                logger.info("Relation: %s", relation)
                if not relation:
                    return
                relation.data[self.model.unit].update({{"url": "{jenkins_server_url}"}})
                for unit in relation.units:
                    agent_name = relation.data[unit].get("name")
                    if agent_name:
                        relation.data[self.model.unit].update(
                            {{f"{{agent_name}}_secret": "{agent_node_secret}"}}
                        )
        """
        ),
    }


@pytest.fixture(scope="module", name="jenkins_agent_requirer")
def jenkins_agent_requirer_fixture(
    use_docker: bool,
    jenkins_client: jenkinsapi.jenkins.Jenkins,
    juju: jubilant.Juju,
    arch: str,
):
    """Jenkins agent requirer, the acting Jenkins server."""
    if not use_docker:
        return JENKINS_APPLICATION_NAME

    # Register agent node for AnyCharm
    assert juju.model, "model name required for agent node registration"
    model_name: str = juju.model.split(":")[-1] if ":" in juju.model else juju.model
    agent_secret = _register_agent_node(jenkins_client=jenkins_client, model_name=model_name)
    juju.deploy(
        ANY_CHARM_APPLICATION_NAME,
        channel="latest/beta",
        config={
            "src-overwrite": json.dumps(
                _generate_any_charm_src_overwrite(
                    jenkins_server_url=jenkins_client.base_server_url(),
                    agent_node_secret=agent_secret,
                )
            )
        },
        constraints={"arch": arch},
    )
    juju.wait(jubilant.all_agents_idle, timeout=ANY_CHARM_DEPLOY_TIMEOUT)
    return ANY_CHARM_APPLICATION_NAME
