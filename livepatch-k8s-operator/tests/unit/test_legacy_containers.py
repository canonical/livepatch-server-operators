# Copyright 2026 Canonical Ltd.
# See LICENSE file for licensing details.

"""State-transition (Scenario) tests for the cleanup of legacy containers after a charm refresh."""

import dataclasses

import pytest
from lightkube.core.exceptions import ApiError
from lightkube.models.core_v1 import Container as K8sContainer
from lightkube.models.core_v1 import PodSpec
from lightkube.models.meta_v1 import Status
from lightkube.resources.apps_v1 import StatefulSet
from lightkube.resources.core_v1 import Pod
from lightkube.types import PatchType
from ops import testing

import legacy_containers

from .conftest import APP_CONTAINER, APP_NAME, SERVICE_NAME

TRUST_MESSAGE = f"Upgrade blocked: run 'juju trust {APP_NAME} --scope=cluster' to remove legacy containers"
POD_NAME = f"{APP_NAME}-0"


class FakeClient:
    """Records lightkube calls; `pod_containers` is what the unit's pod reports."""

    pod_containers: list[str] = ["app"]
    patch_error: Exception | None = None
    calls: list[tuple]

    def __init__(self):
        FakeClient.calls = []

    def get(self, res, name, namespace=None):
        """Return the unit's pod with the configured containers."""
        FakeClient.calls.append(("get", res, name, namespace))
        return Pod(spec=PodSpec(containers=[K8sContainer(name=n) for n in FakeClient.pod_containers]))

    def patch(self, res, name, obj, *, namespace=None, patch_type=None):
        """Record the patch, failing with `patch_error` if set."""
        FakeClient.calls.append(("patch", res, name, obj, namespace, patch_type))
        if FakeClient.patch_error:
            raise FakeClient.patch_error


def api_error(code: int) -> ApiError:
    """Build a Kubernetes API error with the given HTTP status code."""
    return ApiError(status=Status(code=code, message="boom"))


@pytest.fixture
def k8s(monkeypatch):
    """Replace lightkube's Client with a recording fake and reset its behaviour."""
    monkeypatch.setattr(FakeClient, "pod_containers", ["app"])
    monkeypatch.setattr(FakeClient, "patch_error", None)
    monkeypatch.setattr(FakeClient, "calls", [], raising=False)
    monkeypatch.setattr(legacy_containers, "Client", FakeClient)
    return FakeClient


def patches(k8s) -> list[tuple]:
    """Return the StatefulSet patches the fake client received."""
    return [call for call in k8s.calls if call[0] == "patch"]


def test_clean_pod_is_left_alone(context, base_state, k8s):
    """arrange: unit whose pod only has the `app` container (fresh deploy, or a Juju that prunes containers).
    act: config-changed.
    assert: the StatefulSet is never touched and the charm is active without needing trust.
    """
    state_out = context.run(context.on.config_changed(), testing.State(**base_state))

    assert k8s.calls == [("get", Pod, POD_NAME, "test-model")]
    assert state_out.unit_status == testing.ActiveStatus()


def test_legacy_containers_are_deleted_from_statefulset(context, base_state, k8s, mock_leader_settings):
    """arrange: unit whose pod still has both legacy containers and an unrelated sidecar.
    act: upgrade-charm.
    assert: the StatefulSet is patched to delete exactly the two legacy containers.
    """
    k8s.pod_containers = ["app", "livepatch", "livepatch-schema-upgrade", "other-sidecar"]

    state_out = context.run(context.on.upgrade_charm(), testing.State(**base_state))

    expected = {
        "spec": {
            "template": {
                "spec": {
                    "containers": [
                        {"name": "livepatch", "$patch": "delete"},
                        {"name": "livepatch-schema-upgrade", "$patch": "delete"},
                    ]
                }
            }
        }
    }
    assert patches(k8s) == [("patch", StatefulSet, APP_NAME, expected, "test-model", PatchType.STRATEGIC)]
    assert state_out.unit_status == testing.ActiveStatus()


def test_only_legacy_containers_present_are_deleted(context, base_state, k8s):
    """arrange: unit whose pod has just one of the legacy containers.
    act: config-changed.
    assert: only that container is deleted.
    """
    k8s.pod_containers = ["app", "livepatch"]

    context.run(context.on.config_changed(), testing.State(**base_state))

    (call,) = patches(k8s)
    assert call[3]["spec"]["template"]["spec"]["containers"] == [{"name": "livepatch", "$patch": "delete"}]


def test_missing_trust_blocks_with_instructions(context, base_state, k8s, caplog):
    """arrange: unit with legacy containers, and the API denies patching the StatefulSet.
    act: config-changed.
    assert: the unit is blocked with the `juju trust` instruction, which is also logged since Juju can hide
        a Blocked status behind a pod error, and the workload is not reconfigured.
    """
    k8s.pod_containers = ["app", "livepatch"]
    k8s.patch_error = api_error(403)

    state_out = context.run(context.on.config_changed(), testing.State(**base_state))

    assert state_out.unit_status == testing.BlockedStatus(TRUST_MESSAGE)
    assert state_out.app_status == testing.BlockedStatus(TRUST_MESSAGE)
    assert TRUST_MESSAGE in caplog.text
    assert not state_out.get_container(APP_CONTAINER).plan.services[SERVICE_NAME].environment


def test_non_leader_removes_legacy_containers(context, base_state, k8s):
    """arrange: non-leader unit with legacy containers in its pod, e.g. the leader's pod has not rolled out yet.
    act: config-changed.
    assert: the non-leader patches the StatefulSet itself.
    """
    k8s.pod_containers = ["app", "livepatch"]
    state_in = dataclasses.replace(testing.State(**base_state), leader=False)

    context.run(context.on.config_changed(), state_in)

    assert len(patches(k8s)) == 1


def test_non_leader_blocks_only_its_own_status_without_trust(context, base_state, k8s):
    """arrange: non-leader unit with legacy containers and no permission to patch.
    act: config-changed.
    assert: the unit is blocked with the `juju trust` instruction; the app status is left to the leader.
    """
    k8s.pod_containers = ["app", "livepatch"]
    k8s.patch_error = api_error(403)
    state_in = dataclasses.replace(testing.State(**base_state), leader=False)

    state_out = context.run(context.on.config_changed(), state_in)

    assert state_out.unit_status == testing.BlockedStatus(TRUST_MESSAGE)
    assert state_out.app_status == testing.UnknownStatus()


@pytest.mark.parametrize("error", [api_error(500), api_error(404), RuntimeError("connection refused")])
def test_other_errors_do_not_fail_the_hook(context, base_state, k8s, error):
    """arrange: unit with legacy containers, and the patch fails for a reason other than permissions.
    act: config-changed.
    assert: the hook does not raise and the charm still reconciles to active; the next hook retries.
    """
    k8s.pod_containers = ["app", "livepatch"]
    k8s.patch_error = error

    state_out = context.run(context.on.config_changed(), testing.State(**base_state))

    assert state_out.unit_status == testing.ActiveStatus()


@pytest.mark.parametrize("error", [api_error(500), RuntimeError("connection refused")])
def test_failed_removal_logs_how_to_retry(context, base_state, k8s, caplog, error):
    """arrange: unit with legacy containers, and the patch fails for a reason other than permissions.
    act: config-changed.
    assert: the log tells the operator to run the restart action on this unit to retry.
    """
    k8s.pod_containers = ["app", "livepatch"]
    k8s.patch_error = error

    context.run(context.on.config_changed(), testing.State(**base_state))

    assert f"juju run {APP_NAME}/0 restart" in caplog.text


def test_forbidden_pod_read_does_not_ask_for_trust(context, base_state, k8s, monkeypatch):
    """arrange: unit whose own pod read is forbidden.
    act: config-changed.
    assert: the charm does not ask for trust, which is only needed to patch the StatefulSet.
    """

    def forbidden_get(*_args, **_kwargs):
        raise api_error(403)

    monkeypatch.setattr(k8s, "get", staticmethod(forbidden_get))

    state_out = context.run(context.on.config_changed(), testing.State(**base_state))

    assert state_out.unit_status == testing.ActiveStatus()


def test_failed_pod_read_does_not_fail_the_hook(context, base_state, k8s, caplog, monkeypatch):
    """arrange: unit whose own pod cannot be read.
    act: config-changed.
    assert: the failure is logged with how to retry, and the charm is active.
    """

    def failing_get(*_args, **_kwargs):
        raise api_error(500)

    monkeypatch.setattr(k8s, "get", staticmethod(failing_get))

    state_out = context.run(context.on.config_changed(), testing.State(**base_state))

    assert f"juju run {APP_NAME}/0 restart" in caplog.text
    assert state_out.unit_status == testing.ActiveStatus()


def test_unreachable_cluster_does_not_fail_the_hook(context, base_state, monkeypatch):
    """arrange: unit outside a cluster, so building the Kubernetes client fails.
    act: config-changed.
    assert: the hook does not raise and the charm is active.
    """

    def broken_client():
        raise RuntimeError("no in-cluster config")

    monkeypatch.setattr(legacy_containers, "Client", broken_client)

    state_out = context.run(context.on.config_changed(), testing.State(**base_state))

    assert state_out.unit_status == testing.ActiveStatus()


def test_restart_action_fails_without_trust(context, base_state, k8s):
    """arrange: unit with legacy containers and no permission to patch.
    act: restart action.
    assert: the action fails with the `juju trust` instruction instead of reporting a restart.
    """
    k8s.pod_containers = ["app", "livepatch"]
    k8s.patch_error = api_error(403)

    with pytest.raises(testing.ActionFailed) as exc_info:
        context.run(context.on.action("restart"), testing.State(**base_state))

    assert TRUST_MESSAGE in exc_info.value.message


def test_get_resource_token_action_warns_without_trust(context, base_state, k8s, monkeypatch):
    """arrange: leader unit with legacy containers and no permission to patch.
    act: get-resource-token action.
    assert: the token is stored, and the result warns that the workload was not restarted.
    """
    k8s.pod_containers = ["app", "livepatch"]
    k8s.patch_error = api_error(403)
    monkeypatch.setattr("charm.get_machine_token", lambda *a, **k: "machine-token")
    monkeypatch.setattr("charm.get_resource_token", lambda *a, **k: "resource-token")

    context.run(
        context.on.action("get-resource-token", params={"contract-token": "contract-token"}),
        testing.State(**base_state),
    )

    assert context.action_results["result"] == "resource token set"
    assert TRUST_MESSAGE in context.action_results["warning"]
