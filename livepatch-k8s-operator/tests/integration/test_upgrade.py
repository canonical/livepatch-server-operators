#!/usr/bin/env python3
# Copyright 2024 Canonical Ltd.
# See LICENSE file for licensing details.

import json
import logging
import pathlib
import subprocess
import time
from typing import Optional

import jubilant
import pytest
import requests
from fixtures import deploy_package, perform_livepatch_integrations
from helpers import ACTIVE_STATUS, APP_IMAGE_RESOURCE, APP_NAME, APP_PORT, DB_ENDPOINT, wait_for_apps

logger = logging.getLogger(__name__)

# The upgrade test runs two upgrade tests.
# 1. Upgrade from the latest *published* stable release to the locally built charm. The stable
#    release is deployed on the local charm's base when current on latest/stable, or otherwise
#    on the most recently published base in latest/stable.
# 2. Upgrade from the pre-12-factor charm to the locally built charm. This test deploys
#    the pre-12-factor charm without the database relation and then upgrades it to the locally built charm.
#    The relation is left out because the pre-12-factor charm's `database` endpoint was renamed to
#    `postgresql`, so `juju refresh` fails with "would break relation ... database" while it is related.
#    PostgreSQL is related through the new `postgresql` endpoint after the upgrade instead.

STABLE_CHANNEL = "latest/stable"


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


def _format_base(base: dict) -> str:
    """Format a Charmhub or manifest base mapping as `<name>@<channel>`."""
    return f"{base['name']}@{base['channel']}"


def _base_sort_key(base: dict) -> tuple[int, ...]:
    """Return a numeric sort key for a base channel such as `24.04`."""
    return tuple(int(part) for part in str(base["channel"]).split(".") if part.isdigit())


def _select_published_base(juju: jubilant.Juju, channel: str, charm_base: str, charm_arch: str) -> str:
    """Select the base to deploy from `channel` before upgrading to the local charm.

    Prefer `charm_base` if `channel` publishes it at the channel's latest version
    for `charm_arch`. Otherwise fall back to the most recent base in the
    highest-revision entry (handling both brand-new bases not yet on `channel`
    and older bases that are no longer maintained there).
    """
    track, risk = channel.split("/", 1)
    info = json.loads(juju.cli("info", APP_NAME, "--format", "json", include_model=False))
    entries = [
        entry
        for entry in info.get("channels", {}).get(track, {}).get(risk, [])
        if charm_arch in entry.get("architectures", []) and entry.get("bases")
    ]
    assert entries, f"No {channel} entries found for {APP_NAME} ({charm_arch})"

    latest_entry = max(entries, key=lambda entry: entry["revision"])
    latest_version = latest_entry.get("version")
    for entry in entries:
        if latest_version and entry.get("version") != latest_version:
            continue
        if charm_base in (_format_base(base) for base in entry["bases"]):
            return charm_base

    newest_base = max(latest_entry["bases"], key=_base_sort_key)
    return _format_base(newest_base)


def _refresh_base(juju: jubilant.Juju, charm_base: str) -> Optional[str]:
    """Return `charm_base` if the deployed app is on a different base, else None."""
    current_base = juju.status().apps[APP_NAME].base
    if current_base and f"{current_base.name}@{current_base.channel}" == charm_base:
        return None
    return charm_base


@pytest.mark.juju_setup
def test_deploy_current_stable(juju: jubilant.Juju, charm_base: str, charm_arch: str):
    """Deploy the current stable release and check it is up."""
    base = _select_published_base(juju, STABLE_CHANNEL, charm_base, charm_arch)
    deploy_package(juju, channel=STABLE_CHANNEL, base=base)

    logger.info("Getting model status")
    _assert_app_is_up(juju)


def test_upgrade(juju: jubilant.Juju, charm: pathlib.Path, charm_base: str, app_image_resource: str):
    """Test upgrading from the current stable release works as expected."""
    # Deploy the locally built charm and wait for active/idle status
    logger.info("refreshing running application with the new local charm")
    # `juju refresh --path` requires every oci-image resource to be supplied
    # again, exactly like the initial local deploy does.
    juju.refresh(
        APP_NAME,
        path=charm,
        base=_refresh_base(juju, charm_base),
        resources={APP_IMAGE_RESOURCE: app_image_resource},
    )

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


def test_refresh_blocks_until_trusted(
    k8s_juju: jubilant.Juju, charm: pathlib.Path, charm_base: str, app_image_resource: str
):
    """Refresh to the local charm, which logs that it must be trusted to remove the legacy containers."""
    logger.info("refreshing running application with the new local charm")
    # The legacy charm only exists for 22.04, while the local charm is built for 24.04 and later,
    # so the refresh must switch the base explicitly.
    k8s_juju.refresh(
        APP_NAME,
        path=charm,
        base=_refresh_base(k8s_juju, charm_base),
        resources={APP_IMAGE_RESOURCE: app_image_resource},
    )

    # The unit log is checked, not the status: Juju shows a pod error (the legacy containers
    # failing to start) instead of a Blocked charm status.
    deadline = time.monotonic() + 600
    while TRUST_MESSAGE not in _unit_error_log(k8s_juju):
        if _legacy_containers_pruned_by_juju(k8s_juju):
            pytest.skip("Juju already removes the legacy containers on refresh, so there is nothing to trust")
        assert time.monotonic() < deadline, "the charm did not ask to be trusted"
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
