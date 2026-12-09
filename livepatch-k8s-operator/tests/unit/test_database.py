# Copyright 2026 Canonical Ltd.
# See LICENSE file for licensing details.

"""Tests for the main PostgreSQL database request and upgrade compatibility."""

import dataclasses

import pytest
from ops import testing

from charm import LivepatchCharm

from .conftest import APP_CONTAINER, SERVICE_NAME


@pytest.mark.parametrize("app_name", ["livepatch-server", "custom-livepatch"])
def test_new_database_relation_requests_legacy_name(app_name):
    """A new relation requests the legacy database regardless of the application name."""
    context = testing.Context(LivepatchCharm, app_name=app_name)
    relation = testing.Relation("postgresql", interface="postgresql_client")

    state_out = context.run(context.on.relation_created(relation), testing.State(leader=True, relations={relation}))

    assert state_out.get_relation(relation.id).local_app_data["database"] == "livepatch-server"


@pytest.mark.parametrize("leader", [True, False])
@pytest.mark.parametrize("provider_database", [None, "custom-livepatch"])
def test_existing_database_relation_uses_provider_or_fallback_on_upgrade(
    leader, provider_database, base_state, mock_leader_settings
):
    """Both units use the provider's database or the same fallback after refresh."""
    app_name = "custom-livepatch"
    context = testing.Context(LivepatchCharm, app_name=app_name)
    relation = testing.Relation(
        "postgresql",
        interface="postgresql_client",
        local_app_data={"database": app_name},
        remote_app_data={
            "endpoints": "postgresql-primary.test-model.svc.cluster.local:5432",
            "username": "livepatch",
            "password": "test-password",  # nosec B105
            **({"database": provider_database} if provider_database else {}),
        },
    )
    state = testing.State(**base_state)
    state = dataclasses.replace(
        state,
        leader=leader,
        relations={r for r in state.relations if r.endpoint != "postgresql"} | {relation},
    )

    state_out = context.run(context.on.upgrade_charm(), state)

    assert state_out.get_relation(relation.id).local_app_data["database"] == app_name
    env = state_out.get_container(APP_CONTAINER).plan.services[SERVICE_NAME].environment
    assert env["POSTGRESQL_DB_CONNECT_STRING"].endswith(f"/{provider_database or 'livepatch-server'}")
    assert env["LP_DATABASE_CONNECTION_STRING"] == env["POSTGRESQL_DB_CONNECT_STRING"]


def test_metrics_relation_still_requests_its_own_database():
    """The custom metrics requirer is independent of the main database name."""
    context = testing.Context(LivepatchCharm, app_name="custom-livepatch")
    relation = testing.Relation("metrics-db", interface="postgresql_client")

    state_out = context.run(context.on.relation_created(relation), testing.State(leader=True, relations={relation}))

    assert state_out.get_relation(relation.id).local_app_data["database"] == "livepatch-metrics-db"


def test_non_leader_accepts_provider_uri_without_database_field(base_state):
    """A provider URI identifies the established database even without a separate name field."""
    context = testing.Context(LivepatchCharm, app_name="custom-livepatch")
    uri = "postgresql://user:password@postgresql:5432/custom-livepatch"  # nosec B105
    relation = testing.Relation("postgresql", interface="postgresql_client", remote_app_data={"uris": uri})
    state = testing.State(**base_state)
    state = dataclasses.replace(
        state, leader=False, relations={r for r in state.relations if r.endpoint != "postgresql"} | {relation}
    )

    state_out = context.run(context.on.config_changed(), state)

    env = state_out.get_container(APP_CONTAINER).plan.services[SERVICE_NAME].environment
    assert env["POSTGRESQL_DB_CONNECT_STRING"] == uri


@pytest.mark.parametrize("leader", [True, False])
def test_main_database_relation_broken_does_not_fail(leader, base_state):
    """Removing the main relation leaves the charm blocked, without a databag access error."""
    context = testing.Context(LivepatchCharm)
    state = testing.State(**base_state)
    relation = next(r for r in state.relations if r.endpoint == "postgresql")
    state = dataclasses.replace(state, leader=leader)

    state_out = context.run(context.on.relation_broken(relation), state)

    assert isinstance(state_out.unit_status, testing.BlockedStatus)
