# Copyright 2026 Canonical Ltd.
# See LICENSE file for licensing details.

"""Removal of the pre-12-factor charm's containers left behind by `juju refresh`.

Juju 3.6 updates the StatefulSet with a strategic merge patch, which never
removes containers that are absent from the new charm
(https://github.com/juju/juju/issues/22433). The leftover `livepatch` container
binds the same Pebble port as `app` and crash-loops. Newer Juju releases (4.1) use a
JSON merge patch and drop the containers themselves. When this fix is backported to Juju 3.6,
the operations performed by this module will be no-op.
"""

import logging

from lightkube import Client
from lightkube.core.exceptions import ApiError
from lightkube.resources.apps_v1 import StatefulSet
from lightkube.resources.core_v1 import Pod
from lightkube.types import PatchType

logger = logging.getLogger(__name__)

LEGACY_CONTAINERS = ("livepatch", "livepatch-schema-upgrade")

HTTP_FORBIDDEN = 403
HTTP_NOT_FOUND = 404


class NotTrustedError(Exception):
    """The charm is not allowed to patch its StatefulSet (missing `juju trust`)."""


def _retry_hint(pod_name: str) -> str:
    """Tell the operator how to retry the removal on this unit, which is not necessarily the leader."""
    unit = "/".join(pod_name.rsplit("-", 1))
    return f"if the pod keeps failing, run `juju run {unit} restart` to retry"


def remove_legacy_containers(app_name: str, namespace: str, pod_name: str) -> None:
    """Remove the legacy containers from the application's StatefulSet.

    Reading the unit's own pod is allowed without `juju trust`, so charms that
    have nothing to clean up never need it. Only if the pod still has a legacy
    container is the StatefulSet (which requires trust) patched.

    Args:
        app_name: the application (and StatefulSet) name.
        namespace: the Kubernetes namespace, i.e. the Juju model name.
        pod_name: the name of this unit's pod.

    Raises:
        NotTrustedError: the Kubernetes API denied patching the StatefulSet.
    """
    try:
        client = Client()
        pod = client.get(Pod, pod_name, namespace=namespace)
        legacy = [c.name for c in (pod.spec.containers if pod.spec else []) if c.name in LEGACY_CONTAINERS]
        if not legacy:
            return
        logger.info("removing legacy containers %s from StatefulSet %s", legacy, app_name)
        patch = {"spec": {"template": {"spec": {"containers": [{"name": n, "$patch": "delete"} for n in legacy]}}}}
        client.patch(StatefulSet, app_name, patch, namespace=namespace, patch_type=PatchType.STRATEGIC)
    except ApiError as exc:
        # Not allowed to patch the StatefulSet: the operator must run `juju trust`.
        if exc.status.code == HTTP_FORBIDDEN:
            raise NotTrustedError(str(exc)) from exc
        # A missing pod or StatefulSet leaves nothing to clean up, so it is not worth logging.
        # Any other API error is logged only; the next reconcile retries.
        if exc.status.code != HTTP_NOT_FOUND:
            logger.error("could not remove legacy containers: %s; %s", exc, _retry_hint(pod_name))
    except Exception as exc:  # pylint: disable=broad-exception-caught
        # Never fail a hook over this; the next hook retries.
        logger.exception("could not remove legacy containers: %s; %s", exc, _retry_hint(pod_name))
