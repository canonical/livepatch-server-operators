# Copyright 2026 Canonical Ltd.
# See LICENSE file for licensing details.

"""Deployment helpers shared by the integration test modules."""

import logging
import pathlib
from typing import Optional

import jubilant
from helpers import (
    ACTIVE_STATUS,
    APP_IMAGE_RESOURCE,
    APP_NAME,
    APP_PORT,
    BLOCKED_STATUS,
    DB_ENDPOINT,
    POSTGRESQL_CHANNEL,
    POSTGRESQL_NAME,
    fast_forward,
    wait_for_apps,
)

logger = logging.getLogger(__name__)

JAMMY = "ubuntu@22.04"
NOBLE = "ubuntu@24.04"

CHARM_CONFIG = {
    "patch-storage.type": "postgres",
    "auth.basic.enabled": True,
    "contracts.enabled": False,
    "patch-cache.cache-size": 128,
    "patch-cache.cache-ttl": "1h",
    "patch-cache.enabled": True,
    "patch-sync.enabled": True,
    "server.burst-limit": 500,
    "server.concurrency-limit": 50,
    "server.is-hosted": True,
    "server.log-level": "info",
    # Use the charm's own K8s Service name (and port) so hosted-server responses
    # advertise a patch URL that resolves in-cluster. The application is named
    # APP_NAME, and the charm exposes its Service under `self.app.name`.
    "server.url-template": f"http://{APP_NAME}:{APP_PORT}/v1/patches/{{filename}}",
}


def deploy_package(  # pylint: disable=too-many-positional-arguments
    juju: jubilant.Juju,
    charm: Optional[pathlib.Path] = None,
    app_image_resource: Optional[str] = None,
    channel: Optional[str] = None,
    base: str = JAMMY,
    integrate: bool = True,
) -> None:
    """Deploy the application and its dependencies.

    Args:
        juju: Juju instance operating on the target (K8s) model.
        charm: Path of the local charm; required unless `channel` is given.
        app_image_resource: Value for the `app-image` resource: an image reference, or a
            path to a Juju OCI credentials file. Required unless `channel` is given.
        channel: if given, the charm is deployed from this Charmhub channel (instead of the local charm).
        base: base to deploy the charm from `channel` on; ignored for local deploys.
        integrate: if False, stop once the application is blocked on its missing database,
            without relating it to PostgreSQL.
    """
    if channel:
        logger.info("Deploying the charm from Charmhub channel %s", channel)
        juju.deploy(APP_NAME, APP_NAME, channel=channel, config=CHARM_CONFIG, num_units=1, base=base)
    else:
        assert charm is not None, "charm is required for local deploys"
        assert app_image_resource, f"a {APP_IMAGE_RESOURCE!r} value is required for local deploys"
        logger.info("Deploying local charm %s", charm)
        # Juju rejects a local charm deploy on a k8s model unless every
        # oci-image resource is supplied explicitly; it does not fall back to
        # the `upstream-source` declared in charmcraft.yaml (that default only
        # applies when charmcraft uploads the charm to Charmhub).
        juju.deploy(
            charm,
            APP_NAME,
            config=CHARM_CONFIG,
            num_units=1,
            resources={APP_IMAGE_RESOURCE: app_image_resource},
        )

    juju.deploy(POSTGRESQL_NAME, POSTGRESQL_NAME, base=JAMMY, channel=POSTGRESQL_CHANNEL, trust=True)

    with fast_forward(juju):
        logger.info(f"Waiting for {POSTGRESQL_NAME}")
        wait_for_apps(juju, [POSTGRESQL_NAME], status=ACTIVE_STATUS, timeout=600)
        logger.info(f"Waiting for {APP_NAME}")
        wait_for_apps(juju, [APP_NAME], status=BLOCKED_STATUS, timeout=600)
        if not integrate:
            return

        logger.info("Making relations")
        perform_livepatch_integrations(juju, DB_ENDPOINT)

        # The charm automatically triggers schema upgrade after the integrations are made.
        # So, we should wait for an active state.
        logger.info("Waiting for active idle")
        status = wait_for_apps(juju, [APP_NAME], status=ACTIVE_STATUS, timeout=300)
        assert status.apps[APP_NAME].units[f"{APP_NAME}/0"].workload_status.current == ACTIVE_STATUS


def deploy_package_if_needed(  # pylint: disable=too-many-positional-arguments
    juju: jubilant.Juju,
    charm: Optional[pathlib.Path] = None,
    app_image_resource: Optional[str] = None,
    channel: Optional[str] = None,
    base: str = JAMMY,
    integrate: bool = True,
) -> None:
    """Deploy the application and its dependencies only if not already deployed."""
    if APP_NAME in juju.status().apps:
        logger.info("%s already deployed; skipping deploy", APP_NAME)
        return

    deploy_package(
        juju,
        charm=charm,
        app_image_resource=app_image_resource,
        integrate=integrate,
        channel=channel,
        base=base,
    )


def perform_livepatch_integrations(juju: jubilant.Juju, db_endpoint: str = DB_ENDPOINT) -> None:
    """Integrate the Livepatch charm with postgresql-k8s.

    Args:
        juju: Juju instance operating on the target model.
        db_endpoint: Livepatch's database endpoint name.
    """
    logger.info("Integrating Livepatch and Postgresql")
    juju.integrate(f"{APP_NAME}:{db_endpoint}", f"{POSTGRESQL_NAME}:database")
