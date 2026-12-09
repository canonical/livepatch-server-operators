# Canonical Livepatch Server (K8s Charm)

[![CharmHub Badge](https://charmhub.io/canonical-livepatch-server-k8s/badge.svg)](https://charmhub.io/canonical-livepatch-server-k8s)
[![Release](https://github.com/canonical/livepatch-k8s-operator/actions/workflows/publish_charm.yaml/badge.svg)](https://github.com/canonical/livepatch-k8s-operator/actions/workflows/publish_charm.yaml)
[![Tests](https://github.com/canonical/livepatch-k8s-operator/actions/workflows/test.yaml/badge.svg?branch=main)](https://github.com/canonical/livepatch-k8s-operator/actions/workflows/test.yaml?query=branch%3Amain)

## Description

The Livepatch K8s charm is the easiest and the recommended way to deploy the Livepatch server on K8s. This charm configures and runs the Livepatch server, which serves Livepatch-es and metadata attached to them to the clients. Canonical Livepatch patches high and critical linux kernel vulnerabilities, removing the immediate need to reboot to upgrade the kernel, instead allowing the downtime to be scheduled. It is a part of the Ubuntu Pro offering.

⚠️ For users who want to deploy an entire Livepatch on-prem server (including its dependencies), it is recommended to use the `k8s/stable` channel of the [bundle](https://charmhub.io/canonical-livepatch-onprem?channel=k8s/stable) made for this purpose. For more detailed steps on using the bundle, please see the [tutorials](https://ubuntu.com/security/livepatch/docs/livepatch_on_prem/tutorial) on the Livepatch website.

## Usage

The Livepatch server may be deployed using the Juju command line as follows:

```sh
juju deploy canonical-livepatch-server-k8s
```

The charm configures a Pebble HTTP readiness check that probes the Livepatch
server's `/debug/info` endpoint once per minute.

## Upgrading from the pre-12-factor charm

### Remove the database relation first

The [legacy Livepatch Server K8s charm's](https://charmhub.io/canonical-livepatch-server-k8s?channel=legacy/edge) `database` endpoint was renamed to `postgresql`, so Juju refuses to refresh while it is related (`cannot upgrade application ... would break relation "<app>:database postgresql-k8s:database"`). Back up the database, remove the relation, refresh, and wait for the new charm to start before integrating the **same PostgreSQL application** through the new endpoint. New `postgresql` relations request the database name `livepatch-server`, so the provider can reconnect the charm to the existing data.

**Avoid upgrading from the legacy charm to 12-factor v2.7.2 revisions 105 (Ubuntu 24.04) and 106 (Ubuntu 26.04)** when the application is not named `livepatch-server`. These revisions request a database named after the Juju application instead. Use a revision that requests `livepatch-server` for new PostgreSQL relations. Check available revisions with `juju info canonical-livepatch-server-k8s` before refreshing.

If related, the legacy `log-proxy` and `send-traces` endpoints (now `logging` and `tracing`) must also be removed before refreshing.

```sh
juju remove-relation canonical-livepatch-server-k8s:database postgresql-k8s:database
```

Refresh to a revision that requests the `livepatch-server` database name (see
`juju info canonical-livepatch-server-k8s`; avoid revisions 105 and 106 as
noted above), specifying `--base` to switch from Ubuntu 22.04. Replace `BASE`
(for example, `ubuntu@24.04` or `ubuntu@26.04`) and `REVISION_NUMBER` with the
matching base and revision:

```sh
juju refresh canonical-livepatch-server-k8s --base BASE --revision REVISION_NUMBER
```

Optionally check the unit status before re-integrating (the unit will be `blocked` waiting for the `postgresql` relation):

```sh
juju status --watch 5s
```

Recreate the relation with the same PostgreSQL application:

```sh
juju integrate canonical-livepatch-server-k8s:postgresql postgresql-k8s:database
```

> **Already using a 12-factor charm?** Revisions 105 and 106 requested a database named after the Juju application. Re-creating the PostgreSQL relation with a charm that requests `livepatch-server` may switch to a database containing different data or no data. Back up both databases and plan any necessary migration before re-integrating. Refreshing the charm does not automatically merge or recover data.

### Legacy containers

On Juju 3.6 (and 4.0), refreshing from the [legacy Livepatch Server K8s charm](https://charmhub.io/canonical-livepatch-server-k8s?channel=legacy/edge) leaves its `livepatch` and `livepatch-schema-upgrade` containers in the StatefulSet ([juju/juju#22433](https://github.com/juju/juju/issues/22433)), which makes the pod crash-loop. The charm removes them itself, but patching the StatefulSet requires cluster access. If the unit shows `Upgrade blocked: run 'juju trust <app> --scope=cluster' to remove legacy containers`, grant it, wait for the legacy-container block to clear (if `postgresql` has not been re-integrated yet, the unit will still be `blocked` waiting for the `postgresql` relation, which is expected), then revoke it:

```sh
juju trust canonical-livepatch-server-k8s --scope=cluster
juju trust canonical-livepatch-server-k8s --scope=cluster --remove
```

If the unit still shows the status message as `Upgrade blocked:...` after trusting, or if the pod keeps crash-looping because the charm failed to remove the legacy containers for another reason (the unit log then shows `could not remove legacy containers`), run `juju run canonical-livepatch-server-k8s/<unit-number> restart` on the unit that logged the error to retry the removal. Deployments that don't have the legacy containers, including new deployments, never need `--trust`.

## Integrations

### Database

Livepatch server requires integration with a PostgreSQL charm via the `postgresql` endpoint. As an example, users can deploy a [PostgreSQL](https://charmhub.io/postgresql-k8s) database and integrate it with Livepatch as follows:

```sh
juju deploy postgresql-k8s --trust
juju integrate canonical-livepatch-server-k8s:postgresql postgresql-k8s:database
```

There is also an endpoint, named `database-legacy`, which can be used with PostgreSQL charm's legacy endpoint, `db`. But it is strongly recommended that users integrate with the `postgresql` endpoint mentioned earlier.

### Nginx ingress (`nginx-route`)

Livepatch provides an endpoint, named `nginx-route`, which can be integrated with the [`nginx-ingress-integrator`](https://charmhub.io/nginx-ingress-integrator) charm to expose the Livepatch server via an Nginx-controlled cluster ingress. As an example, users can integrate with this endpoint by using Juju as follows:

```sh
juju integrate canonical-livepatch-server-k8s:nginx-route nginx-ingress-integrator:nginx-route
```

### Loki (optional)

Livepatch can be optionally integrated with [Loki](https://charmhub.io/loki-k8s) via the `logging` endpoint. Users can integrate using Juju as follows:

```sh
juju integrate canonical-livepatch-server-k8s:logging loki-k8s:logging
```

### Grafana dashboard (optional, provides)

Livepatch provides observability dashboards on Grafana. Users can monitor the status of the running Livepatch server via many metrics, including (but not limited to):
- Rate of HTTP response status codes (e.g., 200, 404, or 403) for a range of percentile values.
- Rate of incoming HTTP requests per second.
- Database metrics (i.e., errors and response times).

For this purpose, there is an endpoint, named `grafana-dashboard`, which implements the `grafana_dashboard` interface and can be integrated with [Grafana](https://charmhub.io/grafana-k8s). Users can integrate other applications with this endpoint by using Juju as follows:

```sh
juju integrate canonical-livepatch-server-k8s:grafana-dashboard grafana-k8s:grafana-dashboard
```

### Prometheus (optional, provides)

Users can integrate Livepatch server with Prometheus to have it scrape the metrics. For this purpose, there is an endpoint, named `metrics-endpoint`, which implements the `prometheus_scrape` interface and can be integrated with [Prometheus](https://charmhub.io/prometheus-k8s). Users can integrate other applications with this endpoint by using Juju as follows:

```sh
juju integrate canonical-livepatch-server-k8s:metrics-endpoint prometheus-k8s:metrics-endpoint
```

### Air-gapped Contracts (optional, requires)

Livepatch can be optionally integrated with [`pro-airgapped-server`](https://charmhub.io/pro-airgapped-server) via the `pro-airgapped-server` endpoint. Note that since the `pro-airgapped-server` is a machine charm, a cross-model relation is needed. Assuming there is a SaaS named `pro-airgapped-server` in the model, the integration can be done by using this command:

```sh
juju integrate canonical-livepatch-server-k8s:pro-airgapped-server pro-airgapped-server
```

### Livepatch CVE service (optional, requires)

Livepatch can be optionally integrated with [Livepatch CVE service](https://charmhub.io/canonical-livepatch-cve-k8s) via the `cve-catalog` endpoint. This integration provides the Livepatch server with the information about CVEs fixed in Ubuntu kernels. The integration can be done by using this command:

```sh
juju integrate canonical-livepatch-server-k8s canonical-livepatch-cve-k8s
```

## OCI Image

This charm uses an OCI image, built as a ROCK and published on GitHub Container Registry (GHCR) as `ghcr.io/canonical/livepatch-server`.

## Documentation

For more detailed instructions on deploying Livepatch server, please see the documentation for this service, available on the [Livepatch website](https://ubuntu.com/security/livepatch/docs).

## Contributing

Please see the [Juju SDK documentation](https://juju.is/docs/sdk) for more information about developing and improving charms and [Contributing](CONTRIBUTING.md) for developer guidance.

## License

The Livepatch K8s charm is free software, distributed under the Apache Software License, version 2.0. See [License](LICENSE) for more details.
