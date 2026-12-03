#!/usr/bin/env python3
# Copyright 2024 Canonical Ltd.
# See LICENSE file for licensing details.

import logging
import pathlib
import subprocess
import time

import jubilant
import pytest
import requests
from fixtures import NOBLE, deploy_package, perform_livepatch_integrations
from helpers import ACTIVE_STATUS, APP_IMAGE_RESOURCE, APP_NAME, APP_PORT, DB_ENDPOINT, wait_for_apps

logger = logging.getLogger(__name__)

# The upgrade test runs two upgrade tests.
# 1. Upgrade from the latest *published* stable release to the locally built charm. The stable
#    release is deployed on 24.04.
# 2. Upgrade from the pre-12-factor charm to the locally built charm. This test deploys
#    the pre-12-factor charm without the database relation and then upgrades it to the locally built charm.
#    The relation is left out because the pre-12-factor charm's `database` endpoint was renamed to
#    `postgresql`, so `juju refresh` fails with "would break relation ... database" while it is related.
#    PostgreSQL is related through the new `postgresql` endpoint after the upgrade instead.


def _assert_app_is_up(juju: jubilant.Juju) -> None:
    """Assert the app is active and its debug status endpoint responds."""
    status = juju.status()
    logger.info(f"Status: {status}")
    assert status.apps[APP_NAME].app_status.current == ACTIVE_STATUS

    address = status.apps[APP_NAME].units[f"{APP_NAME}/0"].address
    url = f"http://{address}:{APP_PORT}/debug/status"
    logger.info("Querying app address: %s", url)
    r = requests.get(url, timeout=30.0)
    assert r.status_code == 200
    logger.info(f"Output = {r.json()}")


@pytest.mark.juju_setup
def test_deploy_current_stable(juju: jubilant.Juju):
    """Deploy the current stable release and check it is up."""
    deploy_package(juju, channel="latest/stable", base=NOBLE)

    logger.info("Getting model status")
    _assert_app_is_up(juju)


def test_upgrade(juju: jubilant.Juju, charm: pathlib.Path, app_image_resource: str):
    """Test upgrading from the current stable release works as expected."""
    # Deploy the locally built charm and wait for active/idle status
    logger.info("refreshing running application with the new local charm")
    # `juju refresh --path` requires every oci-image resource to be supplied
    # again, exactly like the initial local deploy does.
    juju.refresh(APP_NAME, path=charm, resources={APP_IMAGE_RESOURCE: app_image_resource})

    logger.info("waiting for the upgraded unit to be ready")
    wait_for_apps(juju, [APP_NAME], status=ACTIVE_STATUS, timeout=600)

    logger.info("Getting model status after upgrade")
    _assert_app_is_up(juju)


# Upgrade from the pre-12-factor charm without the database relation (see the note at the top).
# Juju 3.6 does not remove the stable charm's `livepatch` and `livepatch-schema-upgrade`
# containers from the StatefulSet on refresh (https://github.com/juju/juju/issues/22433);
# the charm removes them itself once it is trusted. The tests below expect that behaviour,
# so the tests that need the trust flow are skipped on a Juju release that already prunes the containers on refresh.
# They use their own model (`k8s_juju`), independent of the tests above.

LEGACY_CHANNEL = "legacy/edge"  # the pre-12-factor charm; latest/stable also carries 12-factor releases
LEGACY_CONTAINERS = {"livepatch", "livepatch-schema-upgrade"}
TRUST_MESSAGE = f"Upgrade blocked: run 'juju trust {APP_NAME} --scope=cluster' to remove legacy containers"
UNIT = f"{APP_NAME}/0"
STATEFULSET = f"statefulset/{APP_NAME}"
POD = f"pod/{APP_NAME}-0"
CONTAINERS_JSONPATH = {
    STATEFULSET: "{.spec.template.spec.containers[*].name}",
    POD: "{.spec.containers[*].name}",
}


def _container_names(juju: jubilant.Juju, resource: str) -> set[str]:
    """Return the container names of the app's StatefulSet template or of its first pod."""
    # `juju.model` is "<controller>:<model>", while the Kubernetes namespace is just the model name.
    namespace = (juju.model or "").split(":")[-1]
    out = subprocess.run(
        ["kubectl", "get", resource, "-n", namespace, "-o", f"jsonpath={CONTAINERS_JSONPATH[resource]}"],
        capture_output=True,
        encoding="utf-8",
        check=True,
    ).stdout
    return set(out.split())


def _has_legacy_containers(juju: jubilant.Juju, *resources: str) -> bool:
    """Whether any of the given resources (the StatefulSet template and/or the pod) has a legacy container."""
    return any(LEGACY_CONTAINERS & _container_names(juju, resource) for resource in resources)


def _legacy_containers_pruned_by_juju(juju: jubilant.Juju) -> bool:
    """Whether Juju has already refreshed the app to the local charm and left no legacy container behind."""
    if not juju.status().apps[APP_NAME].charm.startswith("local:"):
        return False
    try:
        return not _has_legacy_containers(juju, STATEFULSET, POD)
    except subprocess.CalledProcessError:
        # The pod briefly does not exist while the StatefulSet rolls out.
        return False


def _unit_error_log(juju: jubilant.Juju) -> str:
    """Return the whole ERROR-level log of the app's unit.

    Filtering avoids the message, logged once, scrolling out of a fixed-size tail of the model log.
    """
    return juju.cli("debug-log", "--replay", "--no-tail", "--level", "ERROR", "--include", f"unit-{APP_NAME}-0")


def _run_for_diagnostics(title: str, command: list[str]) -> str:
    """Run a command and return its output under a title; failures are reported instead of raised."""
    result = subprocess.run(command, capture_output=True, encoding="utf-8", check=False, timeout=120)
    return f"===== {title} (exit {result.returncode}) =====\n{result.stdout}{result.stderr}"


def _diagnostics(juju: jubilant.Juju) -> str:
    """Collect what is needed to tell why the charm never logged the trust message."""
    namespace = (juju.model or "").split(":")[-1]
    service_account = f"system:serviceaccount:{namespace}:{APP_NAME}"
    kubectl = ["kubectl", "-n", namespace]
    model = juju.model or ""
    containers_jsonpath = f"jsonpath={CONTAINERS_JSONPATH[STATEFULSET]}"
    sections = [
        (
            "unit log (all levels)",
            ["juju", "debug-log", "-m", model, "--replay", "--no-tail", "--include", f"unit-{APP_NAME}-0"],
        ),
        ("juju status", ["juju", "status", "-m", model, "--format", "yaml"]),
        ("pod description", [*kubectl, "describe", POD]),
        ("statefulset containers", [*kubectl, "get", STATEFULSET, "-o", containers_jsonpath]),
        ("can patch statefulset", [*kubectl, "auth", "can-i", "patch", "statefulsets", f"--as={service_account}"]),
        ("can get pods", [*kubectl, "auth", "can-i", "get", "pods", f"--as={service_account}"]),
    ]
    parts = []
    for title, command in sections:
        try:
            parts.append(_run_for_diagnostics(title, command))
        except (OSError, subprocess.SubprocessError) as exc:
            parts.append(f"===== {title} =====\ncould not run {command}: {exc!r}")
    return "\n".join(parts)


def _wait_for_no_legacy_containers(juju: jubilant.Juju, timeout: float = 300) -> None:
    """Wait until neither the StatefulSet template nor the pod has a legacy container."""
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        try:
            if not _has_legacy_containers(juju, STATEFULSET, POD):
                return
        except subprocess.CalledProcessError:
            # The pod briefly does not exist while the StatefulSet rolls out.
            logger.info("pod is being recreated")
        time.sleep(5)
    raise AssertionError(f"legacy containers still present after {timeout}s")


@pytest.mark.juju_setup
def test_deploy_legacy_without_database(k8s_juju: jubilant.Juju):
    """Deploy the pre-12-factor charm without relating it to PostgreSQL."""
    deploy_package(k8s_juju, channel=LEGACY_CHANNEL, integrate=False)

    assert LEGACY_CONTAINERS <= _container_names(k8s_juju, STATEFULSET)


def test_refresh_blocks_until_trusted(k8s_juju: jubilant.Juju, charm: pathlib.Path, app_image_resource: str):
    """Refresh to the local charm, which logs that it must be trusted to remove the legacy containers."""
    logger.info("refreshing running application with the new local charm")
    k8s_juju.refresh(APP_NAME, path=charm, resources={APP_IMAGE_RESOURCE: app_image_resource})

    # The unit log is checked, not the status: Juju shows a pod error (the legacy containers
    # failing to start) instead of a Blocked charm status.
    deadline = time.monotonic() + 60
    while TRUST_MESSAGE not in _unit_error_log(k8s_juju):
        if _legacy_containers_pruned_by_juju(k8s_juju):
            pytest.skip("Juju already removes the legacy containers on refresh, so there is nothing to trust")
        if time.monotonic() >= deadline:
            diagnostics = _diagnostics(k8s_juju)
            logger.error("the charm did not ask to be trusted; diagnostics:\n%s", diagnostics)
            pytest.fail(f"the charm did not ask to be trusted\n{diagnostics}")
        time.sleep(10)
    assert _has_legacy_containers(k8s_juju, STATEFULSET)


def test_trust_removes_legacy_containers(k8s_juju: jubilant.Juju):
    """Trusting the application lets the charm remove the legacy containers, and trust can then be revoked."""
    if not _has_legacy_containers(k8s_juju, STATEFULSET):
        pytest.skip("Juju already removes the legacy containers on refresh, so there is nothing to trust")
    k8s_juju.trust(APP_NAME, scope="cluster")

    _wait_for_no_legacy_containers(k8s_juju)
    wait_for_apps(k8s_juju, [APP_NAME], timeout=600)
    assert k8s_juju.status().apps[APP_NAME].units[UNIT].workload_status.message != TRUST_MESSAGE

    k8s_juju.trust(APP_NAME, scope="cluster", remove=True)
    wait_for_apps(k8s_juju, [APP_NAME], timeout=300)


def test_upgraded_charm_is_functional(k8s_juju: jubilant.Juju):
    """The refreshed charm works once related to PostgreSQL and the legacy containers stay gone."""
    perform_livepatch_integrations(k8s_juju, DB_ENDPOINT)
    wait_for_apps(k8s_juju, [APP_NAME], status=ACTIVE_STATUS, timeout=600)
    _assert_app_is_up(k8s_juju)

    k8s_juju.config(APP_NAME, {"server.log-level": "debug"})
    wait_for_apps(k8s_juju, [APP_NAME], status=ACTIVE_STATUS, timeout=300)
    for resource in (STATEFULSET, POD):
        assert not _has_legacy_containers(k8s_juju, resource)
