# Copyright 2026 Canonical Ltd.
# See LICENSE file for licensing details.

"""Unit tests for GarmCharm, driven through Scenario.

Each test runs the real charm against a State and asserts on the resulting State: the Juju
secrets it created, the files it pushed, the Pebble plan it left behind, and the status it
reported. Only GARM's HTTP surface is stubbed (the ``garm_api`` fixture) — no GARM process
listens in a unit test — so the charm's own logic always runs for real.

The pure config-rendering helpers in charm.py are tested in test_garm_toml.py.
"""

import dataclasses
import json
import logging
import os
import types
import typing
from unittest.mock import MagicMock, PropertyMock, patch

import ops
import pytest
import yaml
from ops import pebble
from scenario import ActionFailed, Container, Context, Model, PeerRelation, Relation, Secret, State
from scenario.errors import UncaughtCharmError

try:
    import tomllib
except ImportError:
    import tomli as tomllib  # type: ignore[no-redef]

import garm_template
from agent_tools import AgentToolsError
from charm import (
    DATABASE_PASSPHRASE_CONFIG_NAME,
    GARM_ADMIN_CREDENTIALS_LABEL,
    GARM_PORT,
    GARM_PROVIDERS_LABEL,
    GARM_PROVIDERS_SECRET_KEY,
    GARM_SECRETS_LABEL,
    GarmCharm,
    ProviderRecordError,
    _parse_provider_record,
)
from charm_state import (
    DEBUG_SSH_INTEGRATION_NAME,
    GARM_CONFIGURATOR_RELATION_NAME,
    PROVIDER_TYPE_LXD,
    RUNNER_RELEASES_URL_CONFIG_NAME,
    ProviderConfig,
)
from garm_api import GarmApiError, GarmConnectionError
from github_reconciler import (
    DEFAULT_GITHUB_ENDPOINT,
    MANAGED_CREDENTIAL_DESCRIPTION,
    CredentialSpec,
)
from scaleset_reconciler import Handover, ScalesetProgress

MODEL_NAME = "garm-model"
CONTAINER_NAME = "app"
SERVICE_NAME = "app"

# The rock ships an `app` service that the go-framework's layer overrides; without it in the
# container's base layer paas_charm's restart() fails to find the service to replace.
_ROCK_LAYER = pebble.Layer(
    {
        "services": {
            "app": {
                "override": "replace",
                "summary": "GARM GitHub Actions Runner Manager",
                "startup": "disabled",
                "command": "/usr/local/bin/garm-entrypoint.py",
            }
        }
    }
)

# The key paas_charm's KeySecretStorage keeps in the peer databag; is_ready() gates on it.
_SECRET_STORAGE_KEY = "go_secret_key"

_GARM_SECRETS_CONTENT = {"jwt-secret": "test-jwt-secret", "db-passphrase": "a" * 32}
_ADMIN_CREDENTIALS_CONTENT = {
    "username": "admin",
    "password": "TestPass-123!",
    "email": "admin@garm.local",
    "full-name": "GARM Admin",
}

_POSTGRESQL_DATA = {
    "endpoints": "10.0.0.5:5432",
    "username": "garm",
    "password": "pw",
    "database": "garm",
}

_PROVIDER_VALUES = {
    "provider_type": "openstack",
    "openstack_auth_url": "https://ks1.example.com:5000/v3",
    "openstack_username": "admin1",
    "openstack_password": "pass1",
    "openstack_project_name": "proj1",
    "openstack_user_domain_name": "Default",
    "openstack_project_domain_name": "Default",
    "openstack_region_name": "RegionOne",
    "openstack_network": "net1",
}


def _provider_data(**overrides: str) -> dict[str, str]:
    """Return provider fields JSON-encoded the way the configurator publishes them."""
    values = {**_PROVIDER_VALUES, **overrides}
    return {key: json.dumps(value) for key, value in values.items()}


_PROVIDER_UNIT_DATA = _provider_data()

_SCALESET_UNIT_DATA = {
    "name": "my-scaleset",
    "provider_name": "garm-configurator-0",
    "image_id": "img-1",
    "flavor": "m1.large",
    "os_arch": "amd64",
    "max_runner": "5",
    "min_idle_runner": "1",
    "repo": "myorg/myrepo",
}


def _lxd_provider_data(**overrides: typing.Any) -> dict[str, str]:
    """Return LXD provider fields JSON-encoded the way the configurator publishes them."""
    values = {
        "provider_type": "lxd",
        "lxd_api_url": "https://lxd.example.com:8443",
        "lxd_project_name": "runners",
        "lxd_secure_boot": True,
        **overrides,
    }
    return {key: json.dumps(value) for key, value in values.items()}


def _lxd_provider_unit_data(
    certificate: Secret, key: Secret, server_certificate: Secret | None = None
) -> dict[str, str]:
    """Return LXD provider relation data pointing at the given certificate secrets."""
    overrides: dict[str, typing.Any] = {
        "lxd_client_certificate_secret_uri": certificate.id,
        "lxd_client_key_secret_uri": key.id,
    }
    if server_certificate is not None:
        overrides["lxd_server_certificate_secret_uri"] = server_certificate.id
    return _lxd_provider_data(**overrides)


_TEMPLATE_ID = 99
_AGENT_VERSION = "v0.1.1"


@pytest.fixture(name="ctx")
def ctx_fixture() -> Context:
    return Context(GarmCharm)


@dataclasses.dataclass
class _GarmApiMocks:
    """The stubbed GARM HTTP surface.

    Attributes:
        client: charm.GarmApiClient — the unauthenticated client used for first-run.
        auth: charm.GarmAuthenticatedClient.
        auth_client: The authenticated client instance every reconciler is built against.
        github: charm.GithubReconciler.
        entity: charm.EntityReconciler.
        scaleset: charm.ScalesetReconciler.
        apply_template: charm._apply_garm_template, returning _TEMPLATE_ID.
        agent_tools: charm.ensure_agent_tools, returning _AGENT_VERSION.
        calls: Parent mock recording the reconcile steps in the order they run.
    """

    client: MagicMock
    auth: MagicMock
    auth_client: MagicMock
    github: MagicMock
    entity: MagicMock
    scaleset: MagicMock
    apply_template: MagicMock
    agent_tools: MagicMock
    calls: MagicMock


@pytest.fixture(name="garm_api")
def garm_api_fixture() -> typing.Iterator[_GarmApiMocks]:
    """Stub GARM's HTTP surface, recording the reconcile steps in call order."""
    with (
        patch("charm.GarmApiClient") as client_cls,
        patch("charm.GarmAuthenticatedClient") as auth_cls,
        patch("charm.GithubReconciler") as github_cls,
        patch("charm.EntityReconciler") as entity_cls,
        patch("charm.ScalesetReconciler") as scaleset_cls,
        patch("charm._apply_garm_template", return_value=_TEMPLATE_ID) as apply_template,
        patch("charm.ensure_agent_tools", return_value=_AGENT_VERSION) as agent_tools,
    ):
        auth_client = auth_cls.from_login.return_value
        # No scaleset is mid-replacement by default, so the charm reports active. The
        # referenced set is what the pass observed GARM still holds: empty means no scaleset
        # references any provider.
        scaleset_cls.return_value.reconcile.return_value = ([], [])
        calls = MagicMock()
        calls.attach_mock(auth_client.update_controller, "controller")
        calls.attach_mock(agent_tools, "agent_tools")
        calls.attach_mock(github_cls.return_value.reconcile, "github")
        calls.attach_mock(auth_client.set_tools_metadata_url, "tools_metadata_url")
        calls.attach_mock(entity_cls.return_value.reconcile, "entity")
        calls.attach_mock(scaleset_cls.return_value.reconcile, "scaleset")
        yield _GarmApiMocks(
            client=client_cls,
            auth=auth_cls,
            auth_client=auth_client,
            github=github_cls,
            entity=entity_cls,
            scaleset=scaleset_cls,
            apply_template=apply_template,
            agent_tools=agent_tools,
            calls=calls,
        )


def _owned_secrets(admin_content: dict | None = None) -> list[Secret]:
    """The two labelled secrets a leader creates, as they exist on later reconciles."""
    return [
        Secret(label=GARM_SECRETS_LABEL, owner="app", tracked_content=_GARM_SECRETS_CONTENT),
        Secret(
            label=GARM_ADMIN_CREDENTIALS_LABEL,
            owner="app",
            tracked_content=_ADMIN_CREDENTIALS_CONTENT if admin_content is None else admin_content,
        ),
    ]


def _state(
    *,
    leader: bool = True,
    can_connect: bool = True,
    postgresql_data: dict | None = None,
    config: dict[str, str] | None = None,
    configurator_related: bool = True,
    configurator_units_data: dict[int, dict] | None = None,
    configurator_relations: typing.Sequence[Relation] | None = None,
    debug_ssh_related: bool = False,
    secrets: typing.Sequence[Secret] = (),
    unit_status: ops.StatusBase | None = None,
    app_status: ops.StatusBase | None = None,
    planned_units: int = 1,
    recorded_providers: list[dict[str, str]] | None = None,
) -> State:
    """Build a GARM charm State that is ready to serve unless a caller opts out.

    Defaults to a leader whose workload is reachable, whose postgresql relation carries
    connection data, and whose single configurator unit publishes a full OpenStack provider
    and scaleset spec — the state in which restart() runs end to end.
    """
    relations: list[Relation | PeerRelation] = [
        Relation(
            endpoint="postgresql",
            remote_app_name="postgresql",
            remote_app_data=_POSTGRESQL_DATA if postgresql_data is None else postgresql_data,
        ),
        PeerRelation(
            endpoint="secret-storage", local_app_data={_SECRET_STORAGE_KEY: "peer-secret-key"}
        ),
    ]
    if configurator_related:
        relations.extend(
            configurator_relations
            if configurator_relations is not None
            else [
                Relation(
                    endpoint=GARM_CONFIGURATOR_RELATION_NAME,
                    remote_app_name="garm-configurator",
                    remote_units_data=(
                        {0: {**_PROVIDER_UNIT_DATA, **_SCALESET_UNIT_DATA}}
                        if configurator_units_data is None
                        else configurator_units_data
                    ),
                )
            ]
        )
    if debug_ssh_related:
        relations.append(
            Relation(
                endpoint=DEBUG_SSH_INTEGRATION_NAME,
                remote_app_name="tmate-ssh-server",
                remote_units_data={0: {}},
            )
        )
    statuses = {}
    if unit_status is not None:
        statuses["unit_status"] = unit_status
    if app_status is not None:
        statuses["app_status"] = app_status
    return State(
        leader=leader,
        model=Model(name=MODEL_NAME),
        containers=[
            Container(name=CONTAINER_NAME, can_connect=can_connect, layers={"garm": _ROCK_LAYER})
        ],
        relations=relations,
        secrets=[
            *secrets,
            *([_recorded_secret(recorded_providers)] if recorded_providers else []),
        ],
        planned_units=planned_units,
        config={} if config is None else config,
        **statuses,
    )


def _recorded_secret(providers: list[dict[str, str]]) -> Secret:
    """Return the ``garm-providers`` secret a previous restart recorded.

    The secret is the charm's whole knowledge of a departed configurator's credentials,
    which Juju drops from relation data once its unit departs.
    """
    return Secret(
        label=GARM_PROVIDERS_LABEL,
        owner="app",
        tracked_content={
            GARM_PROVIDERS_SECRET_KEY: json.dumps(providers, sort_keys=True, separators=(",", ":"))
        },
    )


def _provider_config(unit_name: str) -> dict[str, str]:
    """Return a provider config as the charm publishes it for one configurator unit."""
    return {
        "unit_name": unit_name,
        "auth_url": _PROVIDER_VALUES["openstack_auth_url"],
        "username": _PROVIDER_VALUES["openstack_username"],
        "password": _PROVIDER_VALUES["openstack_password"],
        "project_name": _PROVIDER_VALUES["openstack_project_name"],
        "user_domain_name": _PROVIDER_VALUES["openstack_user_domain_name"],
        "project_domain_name": _PROVIDER_VALUES["openstack_project_domain_name"],
        "region_name": _PROVIDER_VALUES["openstack_region_name"],
        "network": _PROVIDER_VALUES["openstack_network"],
    }


def _openstack_provider(
    unit_name: str = "garm-configurator-0", password: str = "pass"
) -> ProviderConfig:
    """Return an OpenStack provider config, as the charm holds it in memory."""
    return ProviderConfig(
        unit_name=unit_name,
        auth_url=_PROVIDER_VALUES["openstack_auth_url"],
        username=_PROVIDER_VALUES["openstack_username"],
        password=password,
        project_name=_PROVIDER_VALUES["openstack_project_name"],
        user_domain_name=_PROVIDER_VALUES["openstack_user_domain_name"],
        project_domain_name=_PROVIDER_VALUES["openstack_project_domain_name"],
        region_name=_PROVIDER_VALUES["openstack_region_name"],
        network=_PROVIDER_VALUES["openstack_network"],
    )


def _lxd_provider(unit_name: str = "garm-configurator-0") -> ProviderConfig:
    """Return an LXD provider config, as the charm holds it in memory."""
    return ProviderConfig(
        unit_name=unit_name,
        provider_type=PROVIDER_TYPE_LXD,
        lxd_api_url="https://lxd.example.com:8443",
        lxd_client_certificate="client-certificate",
        lxd_client_key="client-key",
    )


def _configurator_relation(app_name: str) -> Relation:
    """Return a configurator relation publishing one provider and one scaleset."""
    return Relation(
        endpoint=GARM_CONFIGURATOR_RELATION_NAME,
        remote_app_name=app_name,
        remote_units_data={
            0: {
                **_PROVIDER_UNIT_DATA,
                **_SCALESET_UNIT_DATA,
                "name": f"scaleset-{app_name}",
                "provider_name": f"{app_name}-0",
            }
        },
    )


def _empty_configurator_relation() -> Relation:
    """Return a joined configurator relation whose units have published nothing yet."""
    return Relation(
        endpoint=GARM_CONFIGURATOR_RELATION_NAME,
        remote_app_name="garm-configurator",
        remote_units_data={},
    )


def _held_scaleset(provider_name: str | None, name: str = "held-scaleset-left-behind"):
    """Return a scaleset as GARM reports it after a pass: only the fields the charm reads."""
    return types.SimpleNamespace(name=name, provider_name=provider_name)


def _recorded_provider_names(state: State) -> list[str]:
    """Return the provider names the ``garm-providers`` record holds, latest revision."""
    secret = next(secret for secret in state.secrets if secret.label == GARM_PROVIDERS_LABEL)
    return [
        config["unit_name"]
        for config in json.loads(secret.latest_content[GARM_PROVIDERS_SECRET_KEY])
    ]


def _recorded_provider_types(state: State) -> list[str]:
    """Return the provider types the ``garm-providers`` record holds, latest revision."""
    secret = next(secret for secret in state.secrets if secret.label == GARM_PROVIDERS_LABEL)
    return [
        config.get("provider_type", "openstack")
        for config in json.loads(secret.latest_content[GARM_PROVIDERS_SECRET_KEY])
    ]


def _secret_content(state: State, label: str) -> dict[str, str]:
    """Return the content of the state's secret with the given label."""
    return next(secret for secret in state.secrets if secret.label == label).tracked_content


def _service_environment(state: State) -> dict[str, str]:
    """Return the app service's environment from the state's effective Pebble plan."""
    return state.get_container(CONTAINER_NAME).plan.services[SERVICE_NAME].environment


def _published_provider_names(state: State) -> list[str]:
    """Return the provider names the state's service environment publishes, in order."""
    providers = json.loads(_service_environment(state)["GARM_PROVIDERS_JSON"])
    return [provider["unit_name"] for provider in providers]


def _stop_workload(state: State) -> State:
    """Stop the app service, so that a subsequent replan is observable as a restart."""
    container = state.get_container(CONTAINER_NAME)
    stopped = dataclasses.replace(
        container,
        service_statuses={
            **container.service_statuses,
            SERVICE_NAME: pebble.ServiceStatus.INACTIVE,
        },
    )
    return dataclasses.replace(state, containers={stopped})


def _workload_status(state: State) -> pebble.ServiceStatus:
    """Return the app service's status in the given state."""
    return state.get_container(CONTAINER_NAME).service_statuses[SERVICE_NAME]


# --- Secrets -------------------------------------------------------------------------------


def test_leader_creates_garm_secrets(ctx: Context, garm_api: _GarmApiMocks):
    """
    arrange: A leader unit with no GARM secrets yet.
    act: Run install.
    assert: Both labelled secrets are created, so other units can fetch them by label.
    """
    out = ctx.run(ctx.on.install(), _state())

    assert {secret.label for secret in out.secrets} == {
        GARM_SECRETS_LABEL,
        GARM_ADMIN_CREDENTIALS_LABEL,
        GARM_PROVIDERS_LABEL,
    }


def test_non_leader_creates_no_secrets(ctx: Context, garm_api: _GarmApiMocks):
    """
    arrange: A unit that is not the Juju leader.
    act: Run install.
    assert: No secrets are created — only the leader may create them.
    """
    out = ctx.run(ctx.on.install(), _state(leader=False))

    assert not out.secrets


def test_existing_secrets_are_not_regenerated(ctx: Context, garm_api: _GarmApiMocks):
    """
    arrange: A leader whose GARM secrets already exist.
    act: Run install.
    assert: Their contents are untouched — regenerating them would invalidate every
        JWT GARM has issued and orphan its encrypted database rows.
    """
    out = ctx.run(ctx.on.install(), _state(secrets=_owned_secrets()))

    assert _secret_content(out, GARM_SECRETS_LABEL) == _GARM_SECRETS_CONTENT
    assert _secret_content(out, GARM_ADMIN_CREDENTIALS_LABEL) == _ADMIN_CREDENTIALS_CONTENT


def test_configured_database_passphrase_is_used(ctx: Context, garm_api: _GarmApiMocks):
    """
    arrange: The operator supplies the existing database passphrase through a Juju secret.
    act: Reconcile GARM.
    assert: The configured value reaches the workload instead of the legacy labelled secret.
    """
    configured = Secret(tracked_content={"value": "the-existing-passphrase"})
    state = _state(
        config={DATABASE_PASSPHRASE_CONFIG_NAME: configured.id},
        secrets=[*_owned_secrets(), configured],
    )

    out = ctx.run(ctx.on.update_status(), state)

    assert _service_environment(out)["GARM_PASSPHRASE"] == "the-existing-passphrase"


def test_invalid_configured_database_passphrase_blocks_garm(ctx: Context, garm_api: _GarmApiMocks):
    """
    arrange: The configured database secret has no value field.
    act: Reconcile GARM.
    assert: GARM waits rather than starting with a potentially wrong passphrase.
    """
    configured = Secret(tracked_content={"not-value": "wrong"})
    state = _state(
        config={DATABASE_PASSPHRASE_CONFIG_NAME: configured.id},
        secrets=[*_owned_secrets(), configured],
    )

    out = ctx.run(ctx.on.update_status(), state)

    assert out.unit_status == ops.WaitingStatus("Waiting for GARM secrets")


def test_secrets_are_created_before_the_workload_is_ready(ctx: Context, garm_api: _GarmApiMocks):
    """
    arrange: A leader whose workload container is not reachable yet.
    act: Run install.
    assert: The secrets exist even though the charm stops at the readiness gate, so they are
        in place on install/leader-elected before pebble comes up.
    """
    out = ctx.run(ctx.on.install(), _state(can_connect=False))

    assert {secret.label for secret in out.secrets} == {
        GARM_SECRETS_LABEL,
        GARM_ADMIN_CREDENTIALS_LABEL,
    }
    assert out.unit_status == ops.WaitingStatus("Waiting for pebble ready")


def test_non_leader_waits_for_the_leader_to_create_secrets(ctx: Context, garm_api: _GarmApiMocks):
    """
    arrange: A non-leader unit before the leader has created the GARM secrets.
    act: Run update-status.
    assert: The unit waits rather than rendering a config without a JWT secret.
    """
    out = ctx.run(ctx.on.update_status(), _state(leader=False))

    assert out.unit_status == ops.WaitingStatus("Waiting for GARM secrets")


# --- Workload configuration ---------------------------------------------------------------


def test_workload_is_configured_from_relation_data(ctx: Context, garm_api: _GarmApiMocks):
    """
    arrange: A ready charm whose configurator unit publishes OpenStack credentials.
    act: Run update-status.
    assert: The service environment carries the postgresql connection and complete provider
        JSON, and the entrypoint runs GARM against its generated config.
    """
    with patch.dict(os.environ, {}, clear=True):
        out = ctx.run(ctx.on.update_status(), _state())

    container = out.get_container(CONTAINER_NAME)
    environment = _service_environment(out)
    assert environment["POSTGRESQL_DB_HOSTNAME"] == "10.0.0.5"
    assert environment["POSTGRESQL_DB_PORT"] == "5432"
    providers = json.loads(environment["GARM_PROVIDERS_JSON"])
    assert providers[0]["unit_name"] == "garm-configurator-0"
    assert providers[0]["password"] == "pass1"

    assert container.plan.services[SERVICE_NAME].command == "/usr/local/bin/garm-entrypoint.py"
    assert out.unit_status == ops.ActiveStatus()


@pytest.mark.parametrize(
    "server_certificate, expected_server_certificate",
    [
        pytest.param("server-certificate", "server-certificate", id="pinned-server-certificate"),
        pytest.param(None, "", id="system-trust-store"),
    ],
)
def test_lxd_provider_is_configured_from_relation_data(
    ctx: Context, garm_api: _GarmApiMocks, server_certificate, expected_server_certificate
):
    """
    arrange: A configurator unit publishing an LXD provider whose certificate secrets are
        readable, with or without an optional server certificate.
    act: Run update-status.
    assert: The workload receives the LXD provider with the certificate contents resolved,
        so the entrypoint can render the provider config and certificate files. An absent
        server certificate is published empty, so the entrypoint uses the system trust store
        instead of refusing the provider.
    """
    certificate = Secret(tracked_content={"value": "client-certificate"})
    key = Secret(tracked_content={"value": "client-key"})
    server_certificate_secret = (
        Secret(tracked_content={"value": server_certificate}) if server_certificate else None
    )
    unit_data = {
        **_lxd_provider_unit_data(certificate, key, server_certificate_secret),
        **_SCALESET_UNIT_DATA,
        "image_id": "ubuntu:24.04",
    }
    secrets = [certificate, key]
    if server_certificate_secret is not None:
        secrets.append(server_certificate_secret)

    out = ctx.run(
        ctx.on.update_status(),
        _state(configurator_units_data={0: unit_data}, secrets=secrets),
    )

    (provider,) = json.loads(_service_environment(out)["GARM_PROVIDERS_JSON"])
    assert provider["provider_type"] == "lxd"
    assert provider["lxd_api_url"] == "https://lxd.example.com:8443"
    assert provider["lxd_project_name"] == "runners"
    assert provider["lxd_secure_boot"] is True
    assert provider["lxd_client_certificate"] == "client-certificate"
    assert provider["lxd_client_key"] == "client-key"
    assert provider["lxd_server_certificate"] == expected_server_certificate
    assert "auth_url" not in provider


@pytest.mark.parametrize(
    "unreadable_secret, expected_log",
    [
        pytest.param(
            "client",
            "client certificate or key secret is not readable",
            id="unreadable-client-secret",
        ),
        pytest.param(
            "server",
            "server certificate secret is not readable",
            id="unreadable-server-certificate",
        ),
    ],
)
def test_lxd_provider_with_unreadable_secret_is_skipped(
    ctx: Context,
    garm_api: _GarmApiMocks,
    caplog: pytest.LogCaptureFixture,
    unreadable_secret: str,
    expected_log: str,
):
    """
    arrange: An LXD provider whose client or optional server certificate secret is not
        readable yet.
    act: Run update-status.
    assert: The provider is skipped with a warning naming the unreadable secret, so a
        secret-grant race is retried on the next relation-changed event rather than the
        provider being published with missing credentials or falling back to the system trust
        store when certificate pinning was requested.
    """
    certificate = Secret(tracked_content={"value": "client-certificate"})
    key = Secret(tracked_content={"value": "client-key"})
    server_certificate = Secret(tracked_content={"value": "server-certificate"})
    unit_data = {
        **_lxd_provider_unit_data(certificate, key, server_certificate),
        **_SCALESET_UNIT_DATA,
    }
    # Omitting the secrets from the state is how this simulates a grant that has not landed.
    secrets = [] if unreadable_secret == "client" else [certificate, key]

    out = ctx.run(
        ctx.on.update_status(),
        _state(configurator_units_data={0: unit_data}, secrets=secrets),
    )

    assert json.loads(_service_environment(out)["GARM_PROVIDERS_JSON"]) == []
    assert expected_log in caplog.text


def test_lxd_provider_creates_a_scaleset_with_the_lxd_image(ctx: Context, garm_api: _GarmApiMocks):
    """
    arrange: A configurator unit publishing an LXD provider and a scaleset whose image is an
        LXD image reference.
    act: Run update-status.
    assert: The scaleset is reconciled against the LXD provider with the image reference
        passed through unchanged, so GARM pulls ubuntu:24.04 from the ubuntu remote.
    """
    certificate = Secret(tracked_content={"value": "client-certificate"})
    key = Secret(tracked_content={"value": "client-key"})
    unit_data = {
        **_lxd_provider_unit_data(certificate, key),
        **_SCALESET_UNIT_DATA,
        "image_id": "ubuntu:24.04",
        "labels": "lxd,ubuntu",
    }

    ctx.run(
        ctx.on.update_status(),
        _state(configurator_units_data={0: unit_data}, secrets=[certificate, key]),
    )

    (spec,) = garm_api.scaleset.return_value.reconcile.call_args.args[0]
    assert spec.provider_name == "garm-configurator-0"
    assert spec.image == "ubuntu:24.04"
    assert spec.labels == ["lxd", "ubuntu"]


@pytest.mark.parametrize(
    "unit_count, expected_status, expected_provider_names",
    [
        pytest.param(
            0,
            ops.WaitingStatus("Waiting for garm-configurator relation"),
            None,
            id="no-units",
        ),
        pytest.param(1, ops.ActiveStatus(), ["garm-configurator-0"], id="one-unit"),
        pytest.param(
            2,
            ops.ActiveStatus(),
            ["garm-configurator-0", "garm-configurator-1"],
            id="two-units",
        ),
    ],
)
def test_configurator_application_uses_every_unit(
    ctx: Context,
    garm_api: _GarmApiMocks,
    unit_count: int,
    expected_status: ops.StatusBase,
    expected_provider_names: list[str] | None,
):
    """
    arrange: A configurator application has the parametrized number of units.
    act: Reconcile the GARM charm.
    assert: No units waits; otherwise every unit configures GARM, because the requirer exposes
        one provider per related unit.
    """
    unit_data = {
        unit_id: {
            **_PROVIDER_UNIT_DATA,
            **_SCALESET_UNIT_DATA,
            "name": f"scaleset-{unit_id}",
            "provider_name": f"garm-configurator-{unit_id}",
        }
        for unit_id in range(unit_count)
    }

    out = ctx.run(ctx.on.update_status(), _state(configurator_units_data=unit_data))

    assert out.unit_status == expected_status
    if expected_provider_names is not None:
        providers = json.loads(_service_environment(out)["GARM_PROVIDERS_JSON"])
        assert [provider["unit_name"] for provider in providers] == expected_provider_names
    else:
        garm_api.scaleset.assert_not_called()


def test_multiple_configurator_applications_are_supported(ctx: Context, garm_api: _GarmApiMocks):
    """
    arrange: Two separately deployed configurator applications publish provider data.
    act: Reconcile the GARM charm.
    assert: Both providers are rendered and reconciliation completes, so the endpoint supports
        multiple remote applications as declared by its metadata.
    """
    configurator_relations = [
        Relation(
            endpoint=GARM_CONFIGURATOR_RELATION_NAME,
            remote_app_name="configurator-a",
            remote_units_data={
                0: {
                    **_PROVIDER_UNIT_DATA,
                    **_SCALESET_UNIT_DATA,
                    "name": "scaleset-a",
                    "provider_name": "configurator-a-0",
                }
            },
        ),
        Relation(
            endpoint=GARM_CONFIGURATOR_RELATION_NAME,
            remote_app_name="configurator-b",
            remote_units_data={
                0: {
                    **_provider_data(openstack_auth_url="https://ks2.example.com:5000/v3"),
                    **_SCALESET_UNIT_DATA,
                    "name": "scaleset-b",
                    "provider_name": "configurator-b-0",
                }
            },
        ),
    ]

    first = ctx.run(
        ctx.on.update_status(),
        _state(configurator_relations=configurator_relations),
    )
    second = ctx.run(ctx.on.update_status(), first)

    first_environment = _service_environment(first)
    second_environment = _service_environment(second)
    assert first_environment["GARM_PROVIDERS_JSON"] == second_environment["GARM_PROVIDERS_JSON"]
    providers = json.loads(first_environment["GARM_PROVIDERS_JSON"])
    assert [provider["unit_name"] for provider in providers] == [
        "configurator-a-0",
        "configurator-b-0",
    ]
    assert second.unit_status == ops.ActiveStatus()


def test_workload_is_not_configured_without_postgresql_data(ctx: Context, garm_api: _GarmApiMocks):
    """
    arrange: A postgresql relation that has not published connection data yet.
    act: Run update-status.
    assert: The entrypoint remains disabled until PostgreSQL data is available, and the unit
        reports the missing integration.
    """
    out = ctx.run(ctx.on.update_status(), _state(postgresql_data={}))

    service = out.get_container(CONTAINER_NAME).plan.services[SERVICE_NAME]
    assert service.command == "/usr/local/bin/garm-entrypoint.py"
    assert service.startup == "disabled"
    assert out.unit_status == ops.BlockedStatus("missing integrations: postgresql")


def test_proxy_vars_reach_the_workload(ctx: Context, garm_api: _GarmApiMocks):
    """
    arrange: Juju model proxy config for HTTP and HTTPS.
    act: Run update-status.
    assert: Both case variants land in the service environment, where GARM and the provider
        executables it forks read them.
    """
    proxy = {
        "JUJU_CHARM_HTTP_PROXY": "http://proxy.example.com:3128",
        "JUJU_CHARM_HTTPS_PROXY": "https://proxy.example.com:3129",
    }
    with patch.dict(os.environ, proxy, clear=True):
        out = ctx.run(ctx.on.update_status(), _state())

    environment = _service_environment(out)
    assert environment["http_proxy"] == "http://proxy.example.com:3128"
    assert environment["HTTP_PROXY"] == "http://proxy.example.com:3128"
    assert environment["https_proxy"] == "https://proxy.example.com:3129"
    assert environment["HTTPS_PROXY"] == "https://proxy.example.com:3129"


def test_unchanged_config_restarts_stopped_workload(ctx: Context, garm_api: _GarmApiMocks):
    """
    arrange: A charm that has already configured the workload, then stopped its service.
    act: Run update-status again against the same config.
    assert: Pebble's replan starts the startup-enabled service, even though its configuration is
        unchanged.
    """
    with patch.dict(os.environ, {}, clear=True):
        configured = ctx.run(ctx.on.update_status(), _state())
        out = ctx.run(ctx.on.update_status(), _stop_workload(configured))

    assert out.unit_status == ops.ActiveStatus()
    assert _workload_status(out) == pebble.ServiceStatus.ACTIVE


def test_proxy_value_change_restarts_the_workload(ctx: Context, garm_api: _GarmApiMocks):
    """
    arrange: A configured workload whose model proxy then changes value only — the same
        variable stays set, so the variable names embedded in the TOML do not change.
    act: Run update-status.
    assert: The service is replanned with the new value, i.e. a value-only change is detected
        rather than being missed as an unchanged config.
    """
    with patch.dict(os.environ, {"JUJU_CHARM_HTTP_PROXY": "http://proxy-a:3128"}, clear=True):
        configured = ctx.run(ctx.on.update_status(), _state())
    with patch.dict(os.environ, {"JUJU_CHARM_HTTP_PROXY": "http://proxy-b:3128"}, clear=True):
        out = ctx.run(ctx.on.update_status(), _stop_workload(configured))

    environment = _service_environment(out)
    assert environment["http_proxy"] == "http://proxy-b:3128"
    assert environment["HTTP_PROXY"] == "http://proxy-b:3128"
    assert _workload_status(out) == pebble.ServiceStatus.ACTIVE


def test_clearing_the_proxy_removes_it_from_the_workload(ctx: Context, garm_api: _GarmApiMocks):
    """
    arrange: A configured workload whose model proxy is then cleared.
    act: Run update-status.
    assert: The proxy variables are gone from the running service's environment rather than
        lingering from the previous layer.
    """
    with patch.dict(os.environ, {"JUJU_CHARM_HTTP_PROXY": "http://proxy-a:3128"}, clear=True):
        configured = ctx.run(ctx.on.update_status(), _state())
    with patch.dict(os.environ, {}, clear=True):
        out = ctx.run(ctx.on.update_status(), configured)

    environment = _service_environment(out)
    assert "http_proxy" not in environment
    assert "HTTP_PROXY" not in environment


# --- garm-configurator relation gating ----------------------------------------------------


def test_missing_configurator_relation_prunes_orphaned_scalesets(
    ctx: Context, garm_api: _GarmApiMocks
):
    """
    arrange: A ready charm whose garm-configurator relation has been removed.
    act: Run update-status.
    assert: Scalesets are reconciled against an empty desired state, deleting the ones the
        removed relation orphaned. The workload keeps running with an empty provider set,
        so nothing the relations no longer justify stays published, and the unit reports
        what it is waiting for.
    """
    out = ctx.run(ctx.on.update_status(), _state(configurator_related=False))

    garm_api.scaleset.return_value.reconcile.assert_called_once_with([])
    service = out.get_container(CONTAINER_NAME).plan.services[SERVICE_NAME]
    assert service.command == "/usr/local/bin/garm-entrypoint.py"
    assert service.startup == "enabled"
    assert json.loads(service.environment["GARM_PROVIDERS_JSON"]) == []
    assert out.unit_status == ops.WaitingStatus("Waiting for garm-configurator relation")


def test_remove_runs_garm_cleanup_before_charm_termination(ctx: Context, garm_api: _GarmApiMocks):
    """
    arrange: A ready charm with GARM admin credentials.
    act: Emit the application remove event.
    assert: Cleanup runs with the authenticated client before removal completes.
    """
    with patch("charm.GarmResourceCleanup") as cleanup_cls:
        out = ctx.run(ctx.on.remove(), _state(secrets=_owned_secrets(), planned_units=0))

    cleanup_cls.assert_called_once_with(garm_api.auth_client)
    cleanup_cls.return_value.run.assert_called_once_with()
    assert out is not None


def test_remove_skips_cleanup_when_garm_never_completed_first_run(
    ctx: Context, garm_api: _GarmApiMocks, caplog: pytest.LogCaptureFixture
):
    """
    arrange: GARM reports HTTP 409 for controller-info and no admin secret exists.
    act: Emit application removal.
    assert: Removal succeeds without authentication or cleanup because GARM has no resources.
    """
    garm_api.client.return_value.is_initialized.return_value = False

    with patch("charm.GarmResourceCleanup") as cleanup_cls:
        ctx.run(ctx.on.remove(), _state(planned_units=0))

    cleanup_cls.assert_not_called()
    garm_api.auth.from_login.assert_not_called()
    garm_api.client.assert_called_once_with("http://127.0.0.1:8080/api/v1")
    assert "has not completed first-run" in caplog.text


def test_remove_unit_skips_global_cleanup_while_application_remains(
    ctx: Context, garm_api: _GarmApiMocks
):
    """
    arrange: A leader unit is being removed while another application unit remains planned.
    act: Emit the remove event.
    assert: Global GARM cleanup is skipped so a scale-down does not destroy active runners.
    """
    with patch("charm.GarmResourceCleanup") as cleanup_cls:
        ctx.run(
            ctx.on.remove(),
            _state(secrets=_owned_secrets(), planned_units=1),
        )

    cleanup_cls.assert_not_called()
    garm_api.auth.from_login.assert_not_called()


def test_remove_blocks_when_garm_initialization_state_is_unknown(
    ctx: Context, garm_api: _GarmApiMocks, caplog: pytest.LogCaptureFixture
):
    """
    arrange: The unauthenticated GARM initialization probe cannot reach the API.
    act: Emit application removal.
    assert: Removal remains blocked because resources cannot be proven absent.
    """
    garm_api.client.return_value.is_initialized.side_effect = GarmConnectionError(
        "connection refused"
    )

    with pytest.raises(UncaughtCharmError, match="Cannot determine whether GARM was initialized"):
        ctx.run(ctx.on.remove(), _state(planned_units=0))

    garm_api.auth.from_login.assert_not_called()
    assert "restore GARM/API availability" in caplog.text


def test_remove_allows_unreachable_garm_without_postgresql_setup(
    ctx: Context, garm_api: _GarmApiMocks, caplog: pytest.LogCaptureFixture
):
    """
    arrange: PostgreSQL is not configured and GARM's API is unreachable.
    act: Emit application removal.
    assert: Removal succeeds because GARM could not have been initialized without PostgreSQL.
    """
    garm_api.client.return_value.is_initialized.side_effect = GarmConnectionError(
        "connection refused"
    )

    with patch("charm.GarmResourceCleanup") as cleanup_cls:
        ctx.run(ctx.on.remove(), _state(planned_units=0, postgresql_data={}))

    cleanup_cls.assert_not_called()
    garm_api.auth.from_login.assert_not_called()
    assert "PostgreSQL is not configured" in caplog.text


def test_remove_refuses_without_admin_credentials(
    ctx: Context, garm_api: _GarmApiMocks, caplog: pytest.LogCaptureFixture
):
    """
    arrange: A charm without GARM admin credentials.
    act: Emit the application remove event.
    assert: Removal fails and no authenticated client is created.
    """
    with pytest.raises(UncaughtCharmError, match="credentials are unavailable"):
        ctx.run(ctx.on.remove(), _state(planned_units=0))

    garm_api.auth.from_login.assert_not_called()
    assert "Operator action: restore the labelled admin credentials secret" in caplog.text


def test_no_configurator_unpublishes_the_last_provider(
    ctx: Context, garm_api: _GarmApiMocks, caplog: pytest.LogCaptureFixture
):
    """
    arrange: The record still holds a provider, and no configurator relation is left — the
        state in which the last trim has been recorded but not yet published.
    act: Run update-status twice.
    assert: The first hook publishes the record and trims it once no scaleset references it;
        the next hook starts the workload with an empty provider set, so the published set can
        never outlive the relation that justified it.
    """
    garm_api.scaleset.return_value.reconcile.return_value = ([], [])

    with caplog.at_level(logging.INFO):
        trimmed = ctx.run(
            ctx.on.update_status(),
            _state(
                configurator_related=False,
                recorded_providers=[_provider_config("garm-configurator-0")],
            ),
        )

    # The record is published for this hook — nothing says the provider is dead yet — and the
    # trim that follows empties it.
    assert _published_provider_names(trimmed) == ["garm-configurator-0"]
    assert _recorded_provider_names(trimmed) == []
    assert (
        "Removing provider garm-configurator-0: no scaleset references it any more" in caplog.text
    )

    out = ctx.run(ctx.on.update_status(), trimmed)

    service = out.get_container(CONTAINER_NAME).plan.services[SERVICE_NAME]
    assert json.loads(service.environment["GARM_PROVIDERS_JSON"]) == []
    assert out.unit_status == ops.WaitingStatus("Waiting for garm-configurator relation")


def test_silent_configurator_keeps_the_record_published_and_does_not_reconcile(
    ctx: Context, garm_api: _GarmApiMocks, caplog: pytest.LogCaptureFixture
):
    """
    arrange: A configurator relation that exists but has no units yet, while the record holds
        a provider.
    act: Run update-status.
    assert: The recorded provider is published so the running GARM keeps what a drain needs,
        and the reconcile chain does NOT run: every reconciler deletes what it is not told to
        keep, so an unfinished relation would otherwise cost the scalesets it is about to
        describe.
    """
    with caplog.at_level(logging.INFO):
        out = ctx.run(
            ctx.on.update_status(),
            _state(
                configurator_relations=[_empty_configurator_relation()],
                recorded_providers=[_provider_config("garm-configurator-0")],
            ),
        )

    service = out.get_container(CONTAINER_NAME).plan.services[SERVICE_NAME]
    assert json.loads(service.environment["GARM_PROVIDERS_JSON"])[0]["unit_name"] == (
        "garm-configurator-0"
    )
    garm_api.scaleset.assert_not_called()
    assert out.unit_status == ops.WaitingStatus("Waiting for garm-configurator relation")
    assert "provider data not yet available" in caplog.text


def test_unpopulated_configurator_relation_does_not_prune(
    ctx: Context, garm_api: _GarmApiMocks, caplog: pytest.LogCaptureFixture
):
    """
    arrange: A garm-configurator relation that is present but has no units yet.
    act: Run update-status.
    assert: Scalesets are NOT reconciled — pruning against the empty desired state would
        delete live scalesets — and the unit waits for the relation to finish publishing.
    """
    with caplog.at_level(logging.INFO):
        out = ctx.run(
            ctx.on.update_status(),
            _state(configurator_relations=[_empty_configurator_relation()]),
        )

    garm_api.scaleset.assert_not_called()
    assert out.unit_status == ops.WaitingStatus("Waiting for garm-configurator relation")
    assert "GARM configurator provider data not yet available" in caplog.text


def test_missing_configurator_relation_refreshes_stale_app_status(
    ctx: Context, garm_api: _GarmApiMocks
):
    """
    arrange: A stale app status and no garm-configurator relation.
    act: Run update-status.
    assert: Both unit and app status report the wait, so the app status cannot freeze stale.
    """
    stale = ops.WaitingStatus("Waiting for pebble ready")
    out = ctx.run(
        ctx.on.update_status(),
        _state(configurator_related=False, unit_status=stale, app_status=stale),
    )

    assert out.unit_status == ops.WaitingStatus("Waiting for garm-configurator relation")
    assert out.app_status == ops.WaitingStatus("Waiting for garm-configurator relation")


# --- Provider lifecycle across a departing configurator -----------------------------------


def test_departing_configurator_provider_is_kept_while_its_scaleset_remains(
    ctx: Context, garm_api: _GarmApiMocks, caplog: pytest.LogCaptureFixture
):
    """
    arrange: Two configurators published providers, then one is removed from the model while
        GARM still holds the scaleset it created — the state relation-broken leaves behind.
    act: Run update-status, the hook the broken relation triggers.
    assert: The removed provider is still published, credentials included, so GARM keeps the
        provider worker that tears its runner down and the scaleset worker that purges the
        row; the reconciler still sees the scaleset as orphaned and drains it. Dropping the
        provider here would strand the scaleset: GARM rejects deleting the runner in its
        ``deleted`` status and the scaleset while it still lists runners.
    """
    garm_api.scaleset.return_value.reconcile.return_value = (
        [],
        [_held_scaleset("garm-configurator-0")],
    )

    with caplog.at_level(logging.INFO):
        out = ctx.run(
            ctx.on.update_status(),
            _state(
                configurator_relations=[_configurator_relation("configurator-b")],
                recorded_providers=[
                    _provider_config("configurator-b-0"),
                    _provider_config("garm-configurator-0"),
                ],
            ),
        )

    providers = json.loads(_service_environment(out)["GARM_PROVIDERS_JSON"])
    assert [provider["unit_name"] for provider in providers] == [
        "configurator-b-0",
        "garm-configurator-0",
    ]
    # The kept config is the recorded one, not a name rebuilt from the remaining relation
    # data — the departed unit's credentials are gone from Juju.
    assert providers[1]["password"] == _PROVIDER_VALUES["openstack_password"]
    reconciled = garm_api.scaleset.return_value.reconcile.call_args.args[0]
    assert [spec.name for spec in reconciled] == ["scaleset-configurator-b"]
    assert (
        "Keeping providers a live scaleset still references: ['garm-configurator-0']"
        in caplog.text
    )
    assert out.unit_status == ops.ActiveStatus()


def test_departing_configurator_provider_is_removed_once_its_scaleset_is_gone(
    ctx: Context, garm_api: _GarmApiMocks, caplog: pytest.LogCaptureFixture
):
    """
    arrange: The removal state above, reconciled with the departing configurator's scaleset
        still in GARM — the hook where its provider has to stay published.
    act: Reconcile again, with GARM no longer holding that scaleset, then once more.
    assert: The record loses the provider on that hook, and the set GARM is started with
        loses it on the next — the trim is recorded after the pass that justified it, so it
        takes effect at the following replan rather than restarting GARM twice.
    """
    garm_api.scaleset.return_value.reconcile.return_value = (
        [],
        [_held_scaleset("garm-configurator-0")],
    )
    with caplog.at_level(logging.INFO):
        fired = ctx.run(
            ctx.on.update_status(),
            _state(
                configurator_relations=[_configurator_relation("configurator-b")],
                recorded_providers=[
                    _provider_config("configurator-b-0"),
                    _provider_config("garm-configurator-0"),
                ],
            ),
        )

    assert _published_provider_names(fired) == ["configurator-b-0", "garm-configurator-0"]
    assert _recorded_provider_names(fired) == ["configurator-b-0", "garm-configurator-0"]

    garm_api.scaleset.return_value.reconcile.return_value = ([], [])
    with caplog.at_level(logging.INFO):
        trimmed = ctx.run(ctx.on.update_status(), fired)

    # The record is trimmed on the hook that observed the scaleset gone; GARM still runs the
    # set it was started with until the next replan.
    assert _recorded_provider_names(trimmed) == ["configurator-b-0"]
    assert _published_provider_names(trimmed) == ["configurator-b-0", "garm-configurator-0"]
    assert (
        "Removing provider garm-configurator-0: no scaleset references it any more" in caplog.text
    )

    out = ctx.run(ctx.on.update_status(), trimmed)

    assert _published_provider_names(out) == ["configurator-b-0"]
    assert _recorded_provider_names(out) == ["configurator-b-0"]


def test_provider_set_is_not_shrunk_when_the_scaleset_state_is_unknown(
    ctx: Context, garm_api: _GarmApiMocks, caplog: pytest.LogCaptureFixture
):
    """
    arrange: A departing configurator, and a reconcile pass that cannot establish which
        scalesets GARM holds — connection failure, no credentials, or a scaleset that names
        no provider.
    act: Run update-status.
    assert: Every published provider is kept. "Nothing references it" cannot be concluded
        from "could not tell": a provider kept a hook too long only costs a stale entry,
        whereas one dropped while a scaleset still needs it is the deadlock.
    """
    garm_api.scaleset.return_value.reconcile.return_value = ([], None)

    with caplog.at_level(logging.INFO):
        out = ctx.run(
            ctx.on.update_status(),
            _state(
                configurator_relations=[_configurator_relation("configurator-b")],
                recorded_providers=[
                    _provider_config("configurator-b-0"),
                    _provider_config("garm-configurator-0"),
                ],
            ),
        )

    assert _published_provider_names(out) == ["configurator-b-0", "garm-configurator-0"]
    assert "keeping every provider this hook" in caplog.text


def test_unattributable_scaleset_is_reported_and_does_not_block_the_trim(
    ctx: Context, garm_api: _GarmApiMocks, caplog: pytest.LogCaptureFixture
):
    """
    arrange: A departing configurator, a live scaleset that names no provider, and one that
        names the surviving configurator's provider.
    act: Run update-status.
    assert: The unmapped scaleset is reported as an orphan and the trim carries on: the
        departed provider goes, the surviving one stays. Keeping every provider for a row
        nothing can attribute to one would disable trimming for the whole application without
        making that row any more deletable — GARM resolves a scaleset's provider from the same
        field the charm cannot read.
    """
    garm_api.scaleset.return_value.reconcile.return_value = (
        [],
        [_held_scaleset(None), _held_scaleset("configurator-b-0")],
    )

    with caplog.at_level(logging.INFO):
        out = ctx.run(
            ctx.on.update_status(),
            _state(
                configurator_relations=[_configurator_relation("configurator-b")],
                recorded_providers=[
                    _provider_config("configurator-b-0"),
                    _provider_config("garm-configurator-0"),
                ],
            ),
        )

    # The trim lands in the record on this hook; the published set follows on the next one.
    assert _recorded_provider_names(out) == ["configurator-b-0"]
    assert "name no provider" in caplog.text
    assert "Removing provider garm-configurator-0" in caplog.text

    later = ctx.run(ctx.on.update_status(), out)

    assert _published_provider_names(later) == ["configurator-b-0"]


def test_recorded_provider_set_survives_a_replaced_pod(ctx: Context, garm_api: _GarmApiMocks):
    """
    arrange: Two configurators publishing providers, reconciled once so the set is recorded,
        then a replaced pod: the same relations minus one configurator, a GARM that still
        holds that configurator's scaleset, and no Pebble plan of its own.
    act: Reconcile on the new pod.
    assert: The removed provider is still published. The plan a drain relies on does not
        survive a pod replacement, so the recorded set is what keeps a drain that is days
        long from being undone by a reschedule.
    """
    configurator_relations = [
        _configurator_relation("garm-configurator"),
        _configurator_relation("configurator-b"),
    ]
    first = ctx.run(ctx.on.update_status(), _state(configurator_relations=configurator_relations))
    recorded = _recorded_provider_names(first)
    assert set(recorded) == {"garm-configurator-0", "configurator-b-0"}

    garm_api.scaleset.return_value.reconcile.return_value = (
        [],
        [_held_scaleset("garm-configurator-0")],
    )
    out = ctx.run(
        ctx.on.update_status(),
        _state(
            configurator_relations=[_configurator_relation("configurator-b")],
            recorded_providers=[_provider_config(name) for name in recorded],
        ),
    )

    assert _published_provider_names(out) == ["configurator-b-0", "garm-configurator-0"]


def test_removing_the_last_configurator_keeps_the_drain_alive_across_a_pod(
    ctx: Context, garm_api: _GarmApiMocks
):
    """
    arrange: The last configurator is gone, its scaleset is still in GARM, and the record
        holds its provider — then the pod is replaced, so no Pebble layer survives.
    act: Reconcile on the replaced pod.
    assert: The recorded provider is still published and GARM is started with it. The early
        return that reports "waiting for the relation" would skip the record entirely, and a
        replaced pod would start with no provider at all, so the scaleset could never drain.
    """
    garm_api.scaleset.return_value.reconcile.return_value = (
        [],
        [_held_scaleset("garm-configurator-0")],
    )

    fired = ctx.run(
        ctx.on.update_status(),
        _state(
            configurator_related=False,
            recorded_providers=[_provider_config("garm-configurator-0")],
        ),
    )

    assert _published_provider_names(fired) == ["garm-configurator-0"]
    assert _recorded_provider_names(fired) == ["garm-configurator-0"]
    service = fired.get_container(CONTAINER_NAME).plan.services[SERVICE_NAME]
    assert service.startup == "enabled"
    # Nothing is related, so every scaleset is orphaned and the sweep drains it.
    assert garm_api.scaleset.return_value.reconcile.call_args.args[0] == []

    replaced = ctx.run(
        ctx.on.update_status(),
        _state(
            configurator_related=False,
            recorded_providers=[_provider_config("garm-configurator-0")],
        ),
    )

    assert _published_provider_names(replaced) == ["garm-configurator-0"]


def test_record_is_emptied_once_its_last_scaleset_is_gone(
    ctx: Context, garm_api: _GarmApiMocks, caplog: pytest.LogCaptureFixture
):
    """
    arrange: No configurator left, and GARM holds no scaleset any more.
    act: Reconcile, then reconcile once more.
    assert: The record is emptied on the first pass — so a departed provider's credentials do
        not linger with nothing left to drain — and the next pass goes back to reporting what
        it waits for, with no provider published.
    """
    garm_api.scaleset.return_value.reconcile.return_value = ([], [])

    with caplog.at_level(logging.INFO):
        emptied = ctx.run(
            ctx.on.update_status(),
            _state(
                configurator_related=False,
                recorded_providers=[_provider_config("garm-configurator-0")],
            ),
        )

    assert (
        "Removing provider garm-configurator-0: no scaleset references it any more" in caplog.text
    )
    assert _recorded_provider_names(emptied) == []

    out = ctx.run(ctx.on.update_status(), emptied)

    assert out.unit_status == ops.WaitingStatus("Waiting for garm-configurator relation")
    # The record stays empty: nothing is republished, so a provider whose scalesets are all
    # gone cannot come back when a new configurator relates.
    assert _recorded_provider_names(out) == []


def test_related_configurator_credentials_replace_the_recorded_ones(
    ctx: Context, garm_api: _GarmApiMocks
):
    """
    arrange: A recorded provider for a configurator that is related again with a new
        OpenStack password.
    act: Reconcile.
    assert: The relation data wins, so a rotated password reaches GARM rather than the
        recorded copy silently pinning the old one.
    """
    stale = _provider_config("garm-configurator-0")
    stale["password"] = "stale-password"

    out = ctx.run(ctx.on.update_status(), _state(recorded_providers=[stale]))

    providers = json.loads(_service_environment(out)["GARM_PROVIDERS_JSON"])
    assert providers[0]["password"] == _PROVIDER_VALUES["openstack_password"]


def test_provider_type_change_drains_the_old_backend_before_switching(
    ctx: Context, garm_api: _GarmApiMocks, caplog: pytest.LogCaptureFixture
):
    """
    arrange: A configurator that previously published OpenStack now publishes LXD under the
        same provider name, while GARM still holds the scaleset the OpenStack backend created.
    act: Reconcile with that scaleset live, then once GARM no longer holds it, then once more.
    assert: The old backend stays published and the scaleset is not recreated until the old
        backend has retired it; only then is the new backend recorded, and the following hook
        publishes it and recreates the scaleset. Switching the backend first would send the
        old scaleset's teardown to LXD and orphan the OpenStack VM.
    """
    certificate = Secret(tracked_content={"value": "client-certificate"})
    key = Secret(tracked_content={"value": "client-key"})
    unit_data = {
        **_lxd_provider_unit_data(certificate, key),
        **_SCALESET_UNIT_DATA,
        "image_id": "ubuntu:24.04",
    }
    state = _state(
        configurator_units_data={0: unit_data},
        secrets=[certificate, key],
        recorded_providers=[_provider_config("garm-configurator-0")],
    )
    garm_api.scaleset.return_value.reconcile.return_value = (
        [],
        [_held_scaleset("garm-configurator-0")],
    )

    with caplog.at_level(logging.INFO):
        draining = ctx.run(ctx.on.update_status(), state)

    (old_provider,) = json.loads(_service_environment(draining)["GARM_PROVIDERS_JSON"])
    assert old_provider["provider_type"] == "openstack"
    assert old_provider["password"] == _PROVIDER_VALUES["openstack_password"]
    assert garm_api.scaleset.return_value.reconcile.call_args.args[0] == []
    assert "Deferring scaleset my-scaleset" in caplog.text
    assert _recorded_provider_types(draining) == ["openstack"]

    garm_api.scaleset.return_value.reconcile.return_value = ([], [])

    with caplog.at_level(logging.INFO):
        settled = ctx.run(ctx.on.update_status(), draining)

    (still_old,) = json.loads(_service_environment(settled)["GARM_PROVIDERS_JSON"])
    assert still_old["provider_type"] == "openstack"
    assert _recorded_provider_types(settled) == ["lxd"]
    assert "Provider type change converged" in caplog.text

    garm_api.scaleset.return_value.reconcile.reset_mock()
    switched = ctx.run(ctx.on.update_status(), settled)

    (new_provider,) = json.loads(_service_environment(switched)["GARM_PROVIDERS_JSON"])
    assert new_provider["provider_type"] == "lxd"
    assert new_provider["lxd_api_url"] == "https://lxd.example.com:8443"
    (spec,) = garm_api.scaleset.return_value.reconcile.call_args.args[0]
    assert spec.provider_name == "garm-configurator-0"
    assert spec.image == "ubuntu:24.04"


def test_provider_type_transitions_only_match_a_provider_both_recorded_and_related():
    """
    arrange: A recorded OpenStack provider, related again as LXD, and a provider that is not
        recorded at all.
    act: Compute the provider-type transitions.
    assert: Only the provider whose type actually changed is a transition, so a fresh provider
        or a same-type rotation keeps the ordinary relation-wins path.
    """
    old = _openstack_provider()
    new = _lxd_provider()

    assert GarmCharm._provider_type_transitions([new], {old.unit_name: old}) == {old.unit_name}
    assert GarmCharm._provider_type_transitions([new], {}) == set()
    assert GarmCharm._provider_type_transitions([old], {old.unit_name: old}) == set()


def test_published_providers_keeps_the_recorded_backend_during_a_transition():
    """
    arrange: A recorded OpenStack provider and a related LXD provider under the same name,
        both with and without the type change being flagged.
    act: Compute the published provider set.
    assert: A transition keeps the recorded backend, while an ordinary update lets the
        relation win so a rotated password still reaches GARM.
    """
    old = _openstack_provider(password="old-password")
    new = _lxd_provider()

    (kept,) = GarmCharm._published_providers([new], {old.unit_name: old}, {old.unit_name})
    (rotated,) = GarmCharm._published_providers([new], {old.unit_name: old}, set())

    assert kept is old
    assert rotated is new


def test_settle_provider_transitions_waits_for_the_old_scalesets():
    """
    arrange: A provider changing from OpenStack to LXD, with a live scaleset still naming it,
        with none naming it, and with the live scalesets unknown.
    act: Settle the transitions for each case.
    assert: The old backend is kept while the scaleset is live or its state is unknown, and
        the new backend is recorded only once GARM holds no scaleset that names it.
    """
    old = _openstack_provider()
    new = _lxd_provider()
    transitioning = {old.unit_name}

    assert GarmCharm._settle_provider_transitions(
        [old], [new], transitioning, [_held_scaleset(old.unit_name)]
    ) == [old]
    assert GarmCharm._settle_provider_transitions([old], [new], transitioning, []) == [new]
    assert GarmCharm._settle_provider_transitions([old], [new], transitioning, None) == [old]


def test_incomplete_related_provider_blocks_the_update(ctx: Context, garm_api: _GarmApiMocks):
    """
    arrange: A configurator publishes its provider with an empty password, as when its
        password secret is not readable yet, over a record holding the complete provider.
    act: Reconcile.
    assert: The unit blocks naming the provider, and nothing is applied: GARM is not
        restarted or reconciled and the record is not rewritten, so the running configuration
        is held instead of breaking the provider's scalesets and poisoning the record.
    """
    state = _state(
        configurator_units_data={
            0: {**_provider_data(openstack_password=""), **_SCALESET_UNIT_DATA}
        },
        recorded_providers=[_provider_config("garm-configurator-0")],
    )

    out = ctx.run(ctx.on.update_status(), state)

    assert out.unit_status == ops.BlockedStatus("Incomplete provider config: garm-configurator-0")
    assert "garm-command" not in out.get_container(CONTAINER_NAME).layers
    garm_api.auth.from_login.assert_not_called()
    assert _secret_content(out, GARM_PROVIDERS_LABEL) == _secret_content(
        state, GARM_PROVIDERS_LABEL
    )


def test_invalid_configurator_relation_blocks_the_update(ctx: Context, garm_api: _GarmApiMocks):
    """
    arrange: A configurator unit whose provider payload is not valid JSON, as when it has not
        finished publishing.
    act: Reconcile.
    assert: The unit blocks on the invalid relation and nothing is applied, so a partial
        provider is never rendered and its scalesets are not pruned.
    """
    provider_data = _provider_data()
    provider_data["openstack_auth_url"] = "not-json"
    state = _state(
        configurator_units_data={0: {**provider_data, **_SCALESET_UNIT_DATA}},
        recorded_providers=[_provider_config("garm-configurator-0")],
    )

    out = ctx.run(ctx.on.update_status(), state)

    assert isinstance(out.unit_status, ops.BlockedStatus)
    assert out.unit_status.message.startswith("Invalid garm-configurator relation data:")
    assert "garm-command" not in out.get_container(CONTAINER_NAME).layers
    garm_api.auth.from_login.assert_not_called()


def test_conflicting_configurator_scalesets_block_the_update(
    ctx: Context, garm_api: _GarmApiMocks
):
    """
    arrange: Two configurator units publishing the same scaleset name, which GARM cannot
        represent as two scalesets.
    act: Reconcile.
    assert: The unit blocks rather than picking a winner by iteration order, and no scaleset
        is reconciled.
    """
    first = Relation(
        endpoint=GARM_CONFIGURATOR_RELATION_NAME,
        remote_app_name="configurator-a",
        remote_units_data={
            0: {**_PROVIDER_UNIT_DATA, **_SCALESET_UNIT_DATA, "provider_name": "configurator-a-0"}
        },
    )
    second = Relation(
        endpoint=GARM_CONFIGURATOR_RELATION_NAME,
        remote_app_name="configurator-b",
        remote_units_data={
            0: {**_PROVIDER_UNIT_DATA, **_SCALESET_UNIT_DATA, "provider_name": "configurator-b-0"}
        },
    )

    out = ctx.run(
        ctx.on.update_status(),
        _state(configurator_relations=[first, second]),
    )

    assert isinstance(out.unit_status, ops.BlockedStatus)
    assert out.unit_status.message.startswith("Invalid garm-configurator relation data:")
    garm_api.scaleset.assert_not_called()


def test_publishing_does_not_ask_garm_for_its_scalesets(ctx: Context, garm_api: _GarmApiMocks):
    """
    arrange: A configured charm whose recorded provider set matches its relations.
    act: Run update-status.
    assert: The publish path issues no scaleset listing of its own — the reconcile pass is
        the single observation, so a hook cannot publish a set from one reading and trim it
        from another.
    """
    ctx.run(
        ctx.on.update_status(),
        _state(recorded_providers=[_provider_config("garm-configurator-0")]),
    )

    garm_api.auth_client.list_scalesets.assert_not_called()
    garm_api.scaleset.return_value.reconcile.assert_called_once()


def test_unrebuildable_provider_is_reported(
    ctx: Context, garm_api: _GarmApiMocks, caplog: pytest.LogCaptureFixture
):
    """
    arrange: A departing configurator, and a scaleset whose provider is neither related nor
        recorded — a stack already deadlocked before this charm, or GARM data this charm did
        not create.
    act: Run update-status.
    assert: The provider the charm cannot rebuild is named, rather than left to the
        reconciler's retry warnings, because no hook can finish that teardown unaided.
    """
    garm_api.scaleset.return_value.reconcile.return_value = (
        [],
        [_held_scaleset("garm-configurator-0"), _held_scaleset("vanished-configurator-0")],
    )

    with caplog.at_level(logging.INFO):
        ctx.run(
            ctx.on.update_status(),
            _state(
                configurator_relations=[_configurator_relation("configurator-b")],
                recorded_providers=[
                    _provider_config("configurator-b-0"),
                    _provider_config("garm-configurator-0"),
                ],
            ),
        )

    assert "no longer published and cannot be rebuilt" in caplog.text
    assert "vanished-configurator-0" in caplog.text


def test_unknown_provider_type_is_named():
    """
    arrange: A recorded provider names a provider type the charm does not know.
    act: Parse the record.
    assert: The error names the offending type, so a hand-edited or stale record is easy to
        debug without inspecting the raw secret.
    """
    record = json.dumps([{"unit_name": "garm-configurator-0", "provider_type": "bogus"}])

    with pytest.raises(ProviderRecordError, match="unknown provider type: 'bogus'"):
        _parse_provider_record(record, "the GARM provider record")


def test_unreadable_record_fails_the_hook(ctx: Context, garm_api: _GarmApiMocks):
    """
    arrange: The provider record exists but cannot be read.
    act: Reconcile.
    assert: The error reaches Juju, which puts the unit in error state. Carrying on would
        publish a set derived from an incomplete record, dropping a provider a scaleset
        still needs — and that provider's credentials are unrecoverable afterwards.
    """
    get_secret = ops.Model.get_secret

    def failing_get_secret(model, *, id=None, label=None):
        if label == GARM_PROVIDERS_LABEL:
            raise ops.ModelError("permission denied")
        return get_secret(model, id=id, label=label)

    with patch.object(ops.Model, "get_secret", failing_get_secret):
        with pytest.raises(UncaughtCharmError, match="cannot read the GARM provider record"):
            ctx.run(ctx.on.update_status(), _state())


def test_unwritable_record_fails_the_hook(ctx: Context, garm_api: _GarmApiMocks):
    """
    arrange: GARM has been reconciled, and the provider set cannot be recorded.
    act: Reconcile.
    assert: The error reaches Juju, which puts the unit in error state. A set GARM runs with
        but the record does not hold cannot be retained on the next restart, so the failure
        must be visible rather than logged and forgotten.
    """
    with patch.object(
        ops.Application, "add_secret", side_effect=ops.ModelError("secret limit reached")
    ):
        with pytest.raises(UncaughtCharmError, match="cannot record the GARM provider set"):
            ctx.run(ctx.on.update_status(), _state(secrets=_owned_secrets()))


# --- Scaleset replacement progress --------------------------------------------------------


@pytest.mark.parametrize(
    "progress, expected",
    [
        (
            ScalesetProgress("my-scaleset", "my-scaleset-1a2b3c4d", "my-scaleset-5e6f7a8b", 3),
            "Replacing scaleset my-scaleset -> my-scaleset-5e6f7a8b (draining 3 runners)",
        ),
        (
            ScalesetProgress("my-scaleset", "my-scaleset-1a2b3c4d", "my-scaleset-5e6f7a8b", 1),
            "Replacing scaleset my-scaleset -> my-scaleset-5e6f7a8b (draining 1 runner)",
        ),
        (
            ScalesetProgress(
                "my-scaleset",
                "my-scaleset-1a2b3c4d",
                "my-scaleset-5e6f7a8b",
                0,
                Handover.PENDING,
            ),
            "Replacing scaleset my-scaleset -> my-scaleset-5e6f7a8b (creating replacement)",
        ),
        (
            ScalesetProgress(
                "my-scaleset",
                "my-scaleset-1a2b3c4d",
                "my-scaleset-5e6f7a8b",
                0,
                Handover.FAILED,
            ),
            "Replacing scaleset my-scaleset -> my-scaleset-5e6f7a8b (retiring predecessor)",
        ),
        (
            ScalesetProgress("my-scaleset", "my-scaleset-1a2b3c4d", "my-scaleset-5e6f7a8b", 0),
            "Replacing scaleset my-scaleset -> my-scaleset-5e6f7a8b (awaiting deletion)",
        ),
    ],
    ids=[
        "draining",
        "single-runner",
        "before-handover",
        "failed-handover",
        "drained-not-yet-deleted",
    ],
)
def test_scaleset_being_replaced_is_reported_in_the_status(
    ctx: Context, garm_api: _GarmApiMocks, progress: ScalesetProgress, expected: str
):
    """
    arrange: A ready charm whose scaleset reconcile reports a replacement in flight, at each
        phase it can be in.
    act: Run update-status.
    assert: The unit names the scaleset by the name the operator configured and reports the
        phase, so a long drain can be told apart from a stuck charm — and a replacement that
        has not been created yet does not read as a finished drain. The status stays active
        throughout: every label is served during the drain, so nothing waiting on the model
        should block on it.
    """
    garm_api.scaleset.return_value.reconcile.return_value = ([progress], set())

    out = ctx.run(ctx.on.update_status(), _state())

    assert out.unit_status == ops.ActiveStatus(expected)


def test_many_scalesets_being_replaced_are_summarised(ctx: Context, garm_api: _GarmApiMocks):
    """
    arrange: A ready charm replacing four scalesets at once.
    act: Run update-status.
    assert: Only the first two are named and the rest are counted, so Juju does not truncate
        the status into uselessness.
    """
    garm_api.scaleset.return_value.reconcile.return_value = (
        [
            ScalesetProgress(f"scaleset-{index}", f"old-{index}", f"new-{index}", index)
            for index in range(1, 5)
        ],
        set(),
    )

    out = ctx.run(ctx.on.update_status(), _state())

    assert out.unit_status == ops.ActiveStatus(
        "Replacing scaleset scaleset-1 -> new-1 (draining 1 runner),"
        " scaleset-2 -> new-2 (draining 2 runners), +2 more"
    )


def test_two_generations_of_one_scaleset_are_reported_as_one_replacement(
    ctx: Context, garm_api: _GarmApiMocks
):
    """
    arrange: A ready charm where one scaleset is draining two predecessors at once (its labels
        changed again mid-drain) while a second scaleset is also being replaced.
    act: Run update-status.
    assert: The doubly-draining scaleset is named once, with its runner counts summed, so it
        cannot repeat itself and push the other scaleset behind "+N more".
    """
    garm_api.scaleset.return_value.reconcile.return_value = (
        [
            ScalesetProgress("scaleset-a", "old-a1", "new-a", 2),
            ScalesetProgress("scaleset-a", "old-a2", "new-a", 1),
            ScalesetProgress("scaleset-b", "old-b", "new-b", 1),
        ],
        set(),
    )

    out = ctx.run(ctx.on.update_status(), _state())

    assert out.unit_status == ops.ActiveStatus(
        "Replacing scaleset scaleset-a -> new-a (draining 3 runners),"
        " scaleset-b -> new-b (draining 1 runner)"
    )


def test_a_scaleset_reports_its_least_advanced_generation(ctx: Context, garm_api: _GarmApiMocks):
    """
    arrange: A ready charm where one scaleset has one drained predecessor and one whose
        hand-over has not happened yet.
    act: Run update-status.
    assert: The unfinished hand-over is what is reported: the changeover is only as far along
        as its least advanced generation, and a summed runner count of zero would otherwise
        read as fully drained.
    """
    garm_api.scaleset.return_value.reconcile.return_value = (
        [
            ScalesetProgress("scaleset-a", "old-a1", "new-a", 0),
            ScalesetProgress("scaleset-a", "old-a2", "new-a", 0, Handover.PENDING),
        ],
        set(),
    )

    out = ctx.run(ctx.on.update_status(), _state())

    assert out.unit_status == ops.ActiveStatus(
        "Replacing scaleset scaleset-a -> new-a (creating replacement)"
    )


def test_status_returns_to_active_once_the_replacement_is_complete(
    ctx: Context, garm_api: _GarmApiMocks
):
    """
    arrange: A ready charm whose scaleset reconcile reports nothing draining.
    act: Run update-status.
    assert: The unit is active — the replacement converged without operator intervention.
    """
    out = ctx.run(ctx.on.update_status(), _state())

    assert out.unit_status == ops.ActiveStatus()


# --- First-run initialisation -------------------------------------------------------------


def test_first_run_initialises_garm_with_the_stored_credentials(
    ctx: Context, garm_api: _GarmApiMocks
):
    """
    arrange: A leader whose GARM reports itself uninitialised.
    act: Run update-status.
    assert: first-run is called with the credentials the charm actually stored in the secret,
        so the operator can log in with what `juju secret-get` returns.
    """
    garm_api.client.return_value.is_initialized.return_value = False

    out = ctx.run(ctx.on.update_status(), _state())

    credentials = _secret_content(out, GARM_ADMIN_CREDENTIALS_LABEL)
    garm_api.client.return_value.first_run.assert_called_once_with(
        username=credentials["username"],
        password=credentials["password"],
        email=credentials["email"],
        full_name=credentials["full-name"],
    )


def test_first_run_treats_already_initialised_conflict_as_success(
    ctx: Context, garm_api: _GarmApiMocks
):
    """An idempotent GARM first-run conflict must not fail the Juju hook."""
    garm_api.client.return_value.is_initialized.return_value = False
    garm_api.client.return_value.first_run.side_effect = GarmApiError(
        'GARM first-run failed (409): {"error":"Conflict","details":"already initialized"}'
    )

    ctx.run(ctx.on.update_status(), _state())

    garm_api.client.return_value.first_run.assert_called_once()


def test_first_run_skipped_when_garm_is_already_initialised(ctx: Context, garm_api: _GarmApiMocks):
    """
    arrange: A leader whose GARM reports itself initialised.
    act: Run update-status.
    assert: first-run is not called again.
    """
    garm_api.client.return_value.is_initialized.return_value = True

    ctx.run(ctx.on.update_status(), _state())

    garm_api.client.return_value.first_run.assert_not_called()


def test_first_run_skipped_when_not_leader(ctx: Context, garm_api: _GarmApiMocks):
    """
    arrange: A non-leader unit that can already read the GARM secrets.
    act: Run update-status.
    assert: No GARM API call is made — only the leader initialises the shared controller.
    """
    ctx.run(ctx.on.update_status(), _state(leader=False, secrets=_owned_secrets()))

    garm_api.client.assert_not_called()


def test_first_run_skipped_when_credentials_are_incomplete(ctx: Context, garm_api: _GarmApiMocks):
    """
    arrange: A leader whose existing admin-credentials secret is missing the password. Secret
        creation skips labels that already exist, so an incomplete secret survives.
    act: Run update-status.
    assert: GARM is never contacted — a half-built admin account would lock the operator out.
    """
    secrets = _owned_secrets(admin_content={"username": "admin"})

    with patch.object(GarmCharm, "_reconcile_garm_state"):
        ctx.run(ctx.on.update_status(), _state(secrets=secrets))

    garm_api.client.assert_not_called()


@pytest.mark.parametrize(
    "error_message",
    ["refused", "GARM did not become ready within 30s"],
    ids=["connection-refused", "timeout"],
)
def test_first_run_connection_error_errors_out_for_retry(
    ctx: Context, garm_api: _GarmApiMocks, error_message: str
):
    """
    arrange: A GARM that never becomes reachable.
    act: Run update-status.
    assert: The error propagates so Juju retries the hook, and initialisation is not attempted
        against an unreachable GARM.
    """
    garm_api.client.return_value.wait_for_ready.side_effect = GarmConnectionError(error_message)

    with pytest.raises(UncaughtCharmError) as exc_info:
        ctx.run(ctx.on.update_status(), _state())

    assert isinstance(exc_info.value.__cause__, GarmConnectionError)
    garm_api.client.return_value.is_initialized.assert_not_called()


# --- The get-credentials action -----------------------------------------------------------


def test_get_credentials_action_returns_the_stored_credentials(
    ctx: Context, garm_api: _GarmApiMocks
):
    """
    arrange: A leader whose admin-credentials secret exists.
    act: Run the get-credentials action.
    assert: The results carry the credentials an operator needs to log into GARM, read from
        the secret rather than regenerated.
    """
    ctx.run(ctx.on.action("get-credentials"), _state(secrets=_owned_secrets()))

    assert ctx.action_results == _ADMIN_CREDENTIALS_CONTENT


def test_get_credentials_action_fails_before_the_credentials_exist(
    ctx: Context, garm_api: _GarmApiMocks
):
    """
    arrange: A charm that cannot read its admin-credentials secret.
    act: Run the get-credentials action.
    assert: The action fails rather than returning an empty result, so the operator can tell
        the credentials are not ready yet from a partial answer.
    """
    with patch.object(GarmCharm, "_get_admin_credentials", return_value=None):
        with pytest.raises(ActionFailed) as exc_info:
            ctx.run(ctx.on.action("get-credentials"), _state())

    assert "not yet available" in exc_info.value.message
    assert ctx.action_results is None


# --- Reconciling GARM ---------------------------------------------------------------------


def test_reconcilers_run_in_dependency_order(ctx: Context, garm_api: _GarmApiMocks):
    """
    arrange: A ready charm.
    act: Run update-status.
    assert: Controller URLs are configured first — GARM 409s every operational call until they
        are set — then credentials, the endpoint's runner tools source, entities and scalesets
        reconcile in that order, since entities reference a credential and scalesets are
        created under an entity, whose runners need the tools. The
        garm-agent binaries are published before the entities that switch agent mode on, so
        GARM never falls back to handing a runner a github.com download URL. All of them run
        against the one authenticated client.
    """
    ctx.run(ctx.on.update_status(), _state())

    assert [name for name, _, _ in garm_api.calls.mock_calls] == [
        "controller",
        "agent_tools",
        "github",
        "tools_metadata_url",
        "entity",
        "scaleset",
    ]
    garm_api.github.assert_called_once_with(garm_api.auth_client)
    garm_api.entity.assert_called_once_with(garm_api.auth_client, True)
    garm_api.scaleset.assert_called_once_with(garm_api.auth_client)


@pytest.mark.parametrize(
    "config, expected_url",
    [
        pytest.param(
            {},
            "https://api.github.com/repos/canonical/github-actions-runner/releases",
            id="default",
        ),
        pytest.param(
            {RUNNER_RELEASES_URL_CONFIG_NAME: " https://example.com/releases\n"},
            "https://example.com/releases",
            id="custom",
        ),
        pytest.param({RUNNER_RELEASES_URL_CONFIG_NAME: ""}, "", id="unset"),
    ],
)
def test_runner_releases_url_reaches_the_github_endpoint(
    ctx: Context, garm_api: _GarmApiMocks, config: dict[str, str], expected_url: str
):
    """
    arrange: A ready charm whose runner-releases-url is left at its default, set with
        stray whitespace, or emptied.
    act: Run update-status.
    assert: The github.com endpoint is reconciled to the stripped URL. The default points at
        releases that publish s390x and ppc64le runners; an empty value is passed through so
        GARM goes back to GitHub's own runner binaries.
    """
    out = ctx.run(ctx.on.update_status(), _state(config=config))

    garm_api.auth_client.set_tools_metadata_url.assert_called_once_with(
        DEFAULT_GITHUB_ENDPOINT, expected_url
    )
    assert out.unit_status == ops.ActiveStatus()


@pytest.mark.parametrize(
    "url",
    [
        "api.github.com/repos/canonical/github-actions-runner/releases",
        "ftp://example.com/r",
        "https://[::1/releases",
        "https://example.com:not-a-port/releases",
    ],
    ids=["no-scheme", "not-http", "malformed-host", "invalid-port"],
)
def test_invalid_runner_releases_url_blocks_the_update(
    ctx: Context, garm_api: _GarmApiMocks, url: str
):
    """
    arrange: A ready charm whose runner-releases-url is not an http(s) URL, which GARM
        would reject.
    act: Run update-status.
    assert: The unit blocks naming the option and nothing is applied, so the operator sees
        the mistake instead of a generic GARM sync failure.
    """
    out = ctx.run(
        ctx.on.update_status(), _state(config={RUNNER_RELEASES_URL_CONFIG_NAME: url})
    )

    assert isinstance(out.unit_status, ops.BlockedStatus)
    assert out.unit_status.message.startswith(f"Invalid {RUNNER_RELEASES_URL_CONFIG_NAME}:")
    assert "garm-command" not in out.get_container(CONTAINER_NAME).layers
    garm_api.auth.from_login.assert_not_called()


def test_reconcile_authenticates_against_the_local_garm_listener(
    ctx: Context, garm_api: _GarmApiMocks
):
    """
    arrange: A ready charm.
    act: Run update-status.
    assert: The charm logs in over GARM's fixed local listener with the stored admin
        credentials, rather than a config-derived URL that is unset for the local API.
    """
    out = ctx.run(ctx.on.update_status(), _state())

    credentials = _secret_content(out, GARM_ADMIN_CREDENTIALS_LABEL)
    garm_api.auth.from_login.assert_called_once_with(
        f"http://127.0.0.1:{GARM_PORT}/api/v1",
        credentials["username"],
        credentials["password"],
    )


def test_reconcile_skipped_when_admin_credentials_are_unavailable(
    ctx: Context, garm_api: _GarmApiMocks
):
    """
    arrange: A charm that cannot read its admin-credentials secret. A leader recreates that
        secret on every reconcile, so this models the secret store failing rather than a state
        the charm reaches on its own — hence the patch.
    act: Run update-status.
    assert: No GARM connection is attempted with credentials the charm does not have.
    """
    with patch.object(GarmCharm, "_get_admin_credentials", return_value=None):
        ctx.run(ctx.on.update_status(), _state())

    garm_api.auth.from_login.assert_not_called()


def test_successful_reconcile_refreshes_stale_app_status(ctx: Context, garm_api: _GarmApiMocks):
    """
    arrange: A stale unit and app status, and a reconcile that will succeed.
    act: Run update-status.
    assert: Both refresh to active, so the app status cannot freeze stale.
    """
    stale = ops.WaitingStatus("Waiting for pebble ready")

    out = ctx.run(ctx.on.update_status(), _state(unit_status=stale, app_status=stale))

    assert out.unit_status == ops.ActiveStatus()
    assert out.app_status == ops.ActiveStatus()


def test_charmed_template_error_degrades_to_waiting(ctx: Context, garm_api: _GarmApiMocks):
    """
    arrange: A charm whose charmed runner template cannot be applied, on the reconcile that
        also rewrites the workload config — the path where the framework's restart reports
        active unconditionally.
    act: Run update-status.
    assert: Unit and app wait carrying the error message rather than erroring or reporting a
        spurious active, and scalesets are not reconciled — each one references the template.
    """
    garm_api.apply_template.side_effect = garm_template.CharmedTemplateError(
        "base template missing"
    )

    out = ctx.run(ctx.on.update_status(), _state())

    assert SERVICE_NAME in out.get_container(CONTAINER_NAME).plan.services
    assert out.unit_status == ops.WaitingStatus("base template missing")
    assert out.app_status == ops.WaitingStatus("base template missing")
    garm_api.scaleset.return_value.reconcile.assert_not_called()


# --- Desired state from relation data -----------------------------------------------------


def _github_unit_data(secret_id: str, app_id: str = "12345", installation_id: str = "67890"):
    """Build the GitHub App fields a configurator unit publishes."""
    return {
        key: json.dumps(value)
        for key, value in {
            "github_app_id": app_id,
            "github_installation_id": installation_id,
            "github_private_key_secret_uri": secret_id,
        }.items()
    }


def test_github_credential_is_built_from_relation_data(ctx: Context, garm_api: _GarmApiMocks):
    """
    arrange: A configurator unit publishing a GitHub App id, installation id and a secret URI
        for the private key.
    act: Run update-status.
    assert: One credential is reconciled on GARM's built-in github.com endpoint, with the
        private key resolved from the Juju secret rather than the databag.
    """
    key_secret = Secret(tracked_content={"value": "PEMDATA"})
    state = _state(
        configurator_units_data={0: {**_PROVIDER_UNIT_DATA, **_github_unit_data(key_secret.id)}},
        secrets=[key_secret],
    )

    ctx.run(ctx.on.update_status(), state)

    garm_api.github.return_value.reconcile.assert_called_once_with(
        [
            CredentialSpec(
                name="app-12345-67890",
                endpoint=DEFAULT_GITHUB_ENDPOINT,
                app_id=12345,
                installation_id=67890,
                private_key="PEMDATA",
                description=MANAGED_CREDENTIAL_DESCRIPTION,
            )
        ]
    )


def test_github_credential_is_built_from_json_encoded_relation_data(
    ctx: Context, garm_api: _GarmApiMocks
):
    """
    arrange: A configurator unit whose provider fields are JSON-encoded, as ops.Relation.save
        writes them, including a quoted secret URI for the private key.
    act: Run update-status.
    assert: The credential is still built, so the writer's JSON wire format does not hide the
        secret URI or the provider fields from GARM.
    """
    key_secret = Secret(tracked_content={"value": "PEMDATA"})
    state = _state(
        configurator_units_data={
            0: {
                **_PROVIDER_UNIT_DATA,
                **_github_unit_data(key_secret.id),
                **_SCALESET_UNIT_DATA,
            }
        },
        secrets=[key_secret],
    )

    ctx.run(ctx.on.update_status(), state)

    garm_api.github.return_value.reconcile.assert_called_once_with(
        [
            CredentialSpec(
                name="app-12345-67890",
                endpoint=DEFAULT_GITHUB_ENDPOINT,
                app_id=12345,
                installation_id=67890,
                private_key="PEMDATA",
                description=MANAGED_CREDENTIAL_DESCRIPTION,
            )
        ]
    )


def test_applications_sharing_a_github_app_yield_one_credential(
    ctx: Context, garm_api: _GarmApiMocks
):
    """
    arrange: Two single-unit configurator applications share one GitHub App and installation.
    act: Run update-status.
    assert: They collapse to a single credential.
    """
    key_secret = Secret(tracked_content={"value": "PEMDATA"})
    unit_data = {**_PROVIDER_UNIT_DATA, **_github_unit_data(key_secret.id, "1", "2")}
    state = _state(
        configurator_relations=[
            Relation(
                endpoint=GARM_CONFIGURATOR_RELATION_NAME,
                remote_app_name="configurator-a",
                remote_units_data={0: dict(unit_data)},
            ),
            Relation(
                endpoint=GARM_CONFIGURATOR_RELATION_NAME,
                remote_app_name="configurator-b",
                remote_units_data={0: dict(unit_data)},
            ),
        ],
        secrets=[key_secret],
    )

    ctx.run(ctx.on.update_status(), state)

    (credentials,) = garm_api.github.return_value.reconcile.call_args.args
    assert len(credentials) == 1


@pytest.mark.parametrize(
    "github_data",
    [
        pytest.param({"github_app_id": json.dumps("1")}, id="missing-fields"),
        pytest.param(_github_unit_data("secret:unavailable"), id="unreadable-key-secret"),
    ],
)
def test_incomplete_github_config_yields_no_credential(
    ctx: Context, garm_api: _GarmApiMocks, github_data: dict
):
    """
    arrange: A configurator unit whose GitHub App fields are incomplete or name a
        private-key secret this unit cannot read.
    act: Run update-status.
    assert: No credential is built — GARM rejects a partial one.
    """
    state = _state(configurator_units_data={0: {**_PROVIDER_UNIT_DATA, **github_data}})

    ctx.run(ctx.on.update_status(), state)

    garm_api.github.return_value.reconcile.assert_called_once_with([])


def test_scaleset_is_built_from_relation_data(ctx: Context, garm_api: _GarmApiMocks):
    """
    arrange: A configurator unit publishing a full scaleset spec naming a repo.
    act: Run update-status.
    assert: The scaleset is reconciled against the repository entity and references the
        charmed template that was ensured before it.
    """
    ctx.run(ctx.on.update_status(), _state())

    (scalesets,) = garm_api.scaleset.return_value.reconcile.call_args.args
    assert len(scalesets) == 1
    scaleset = scalesets[0]
    assert scaleset.name == "my-scaleset"
    assert scaleset.entity_type == "repository"
    assert scaleset.entity_name == "myorg/myrepo"
    assert scaleset.max_runners == 5
    assert scaleset.min_idle_runners == 1
    assert scaleset.template_id == _TEMPLATE_ID


def test_stale_image_key_does_not_prevent_scaleset_removal(ctx: Context, garm_api: _GarmApiMocks):
    """
    arrange: A downgraded configurator withdraws image_id while a stale image key remains.
    act: Run update-status.
    assert: GARM ignores the stale key and removes the scale set.
    """
    scaleset_data = {**_SCALESET_UNIT_DATA, "image": "stable-image"}
    scaleset_data.pop("image_id")
    data = {**_PROVIDER_UNIT_DATA, **scaleset_data}

    ctx.run(ctx.on.update_status(), _state(configurator_units_data={0: data}))

    garm_api.scaleset.return_value.reconcile.assert_called_once_with([])


def test_missing_image_reconciles_existing_scaleset_away(ctx: Context, garm_api: _GarmApiMocks):
    """
    arrange: A configurator publishes complete provider data and a scale-set payload without an
        image, representing withdrawal of its previous image reference.
    act: Run update-status.
    assert: GARM remains provider-ready and reconciles an empty scale-set list, removing the old
        scale set instead of waiting for configurator data.
    """
    scaleset_data = {**_SCALESET_UNIT_DATA}
    scaleset_data.pop("image_id")

    out = ctx.run(
        ctx.on.update_status(),
        _state(configurator_units_data={0: {**_PROVIDER_UNIT_DATA, **scaleset_data}}),
    )

    garm_api.scaleset.return_value.reconcile.assert_called_once_with([])
    assert out.unit_status == ops.ActiveStatus()


# --- Controller URLs ----------------------------------------------------------------------


def test_controller_urls_default_to_the_kubernetes_service_url(
    ctx: Context, garm_api: _GarmApiMocks
):
    """
    arrange: A ready charm with no ingress.
    act: Run update-status.
    assert: The controller URLs point at the in-cluster service, which runners reach for
        metadata and callbacks, and agents are told to accept it despite it being plain
        http — without which every agent would refuse to connect.
    """
    ctx.run(ctx.on.update_status(), _state())

    base = f"http://garm.{MODEL_NAME}:{GARM_PORT}"
    garm_api.auth_client.update_controller.assert_called_once_with(
        metadata_url=f"{base}/api/v1/metadata",
        callback_url=f"{base}/api/v1/callbacks",
        webhook_url=f"{base}/webhooks",
        agent_url=f"{base}/agent",
        allow_insecure_agent=True,
    )


@pytest.mark.parametrize(
    "base_url",
    ["https://garm.example.com", "https://garm.example.com/"],
    ids=["plain", "trailing-slash"],
)
def test_controller_urls_derive_from_the_ingress_url(
    ctx: Context, garm_api: _GarmApiMocks, base_url: str
):
    """
    arrange: Ingress supplies the application's base URL, with and without a trailing slash.
    act: Run update-status.
    assert: The pushed URLs are the same either way, with no double slashes in their paths,
        and a TLS base URL leaves the insecure-agent escape hatch off.
    """
    with patch.object(GarmCharm, "_base_url", new_callable=PropertyMock, return_value=base_url):
        ctx.run(ctx.on.update_status(), _state())

    garm_api.auth_client.update_controller.assert_called_once_with(
        metadata_url="https://garm.example.com/api/v1/metadata",
        callback_url="https://garm.example.com/api/v1/callbacks",
        webhook_url="https://garm.example.com/webhooks",
        agent_url="https://garm.example.com/agent",
        allow_insecure_agent=False,
    )


def test_agent_tools_are_published_from_the_workload_container(
    ctx: Context, garm_api: _GarmApiMocks
):
    """
    arrange: A ready charm.
    act: Run update-status.
    assert: The agent binaries are published through the authenticated client and the workload
        container that carries them, and entities are then told agent mode is available.
    """
    ctx.run(ctx.on.update_status(), _state())

    assert garm_api.agent_tools.call_args[0][0] is garm_api.auth_client
    assert garm_api.agent_tools.call_args[0][1].name == "app"
    garm_api.entity.assert_called_once_with(garm_api.auth_client, True)


def test_agent_mode_is_left_unknown_when_the_binaries_are_unavailable(
    ctx: Context, garm_api: _GarmApiMocks
):
    """
    arrange: A ready charm whose workload rock ships no agent binaries, as it does when the
        charm is upgraded ahead of its resource.
    act: Run update-status.
    assert: The reconcile still completes and reports active, with agent mode left unknown
        rather than forced off — and the scalesets still converge.
    """
    garm_api.agent_tools.side_effect = AgentToolsError("no manifest")

    out = ctx.run(ctx.on.update_status(), _state())

    garm_api.entity.assert_called_once_with(garm_api.auth_client, None)
    garm_api.scaleset.return_value.reconcile.assert_called_once()
    assert out.unit_status == ops.ActiveStatus()


def test_a_failed_agent_tools_upload_stops_the_reconcile(ctx: Context, garm_api: _GarmApiMocks):
    """
    arrange: A ready charm whose agent-binary upload GARM rejects.
    act: Run update-status.
    assert: No entity is reconciled and the charm waits, so agent mode is never switched on
        against an object store that lacks a binary — which would have GARM hand runners a
        github.com download URL.
    """
    garm_api.agent_tools.side_effect = GarmApiError("upload rejected")

    out = ctx.run(ctx.on.update_status(), _state())

    garm_api.entity.assert_not_called()
    assert out.unit_status == ops.WaitingStatus("GARM sync failed")


@pytest.mark.parametrize(
    "databag_value, expected",
    [("true", True), ("false", False), (None, False)],
    ids=["enabled", "disabled", "absent"],
)
def test_remote_shell_follows_the_configurator_databag(
    ctx: Context, garm_api: _GarmApiMocks, databag_value: str | None, expected: bool
):
    """
    arrange: A configurator unit publishing enable_shell as true, as false, or not at all — the
        last being an older configurator that predates the option.
    act: Run update-status.
    assert: The scaleset spec carries the requested setting, defaulting to off.
    """
    data = {**_PROVIDER_UNIT_DATA, **_SCALESET_UNIT_DATA}
    if databag_value is not None:
        data["enable_shell"] = databag_value
    ctx.run(ctx.on.update_status(), _state(configurator_units_data={0: data}))

    specs = garm_api.scaleset.return_value.reconcile.call_args[0][0]
    assert [spec.enable_shell for spec in specs] == [expected]


@pytest.mark.parametrize(
    "databag_value, expected",
    [("true", True), ("false", False), (None, True), ("", True), ("nonsense", True)],
    ids=["enabled", "disabled", "absent", "empty", "unrecognised"],
)
def test_scaleset_enabled_follows_the_configurator_databag(
    ctx: Context, garm_api: _GarmApiMocks, databag_value: str | None, expected: bool
):
    """
    arrange: A configurator unit publishing enabled as true, as false, or not at all — the
        absent and empty cases being an older configurator that predates the option.
    act: Run update-status.
    assert: The scaleset spec carries the requested setting. Anything other than an explicit
        "false" leaves the scaleset enabled, because an accidental disable would stop CI job
        routing.
    """
    data = {**_PROVIDER_UNIT_DATA, **_SCALESET_UNIT_DATA}
    if databag_value is not None:
        data["enabled"] = databag_value
    ctx.run(ctx.on.update_status(), _state(configurator_units_data={0: data}))

    specs = garm_api.scaleset.return_value.reconcile.call_args[0][0]
    assert [spec.enabled for spec in specs] == [expected]


@pytest.mark.parametrize(
    "databag_value, expected",
    [("private", "private"), ("", ""), (None, "")],
    ids=["private", "empty", "absent"],
)
def test_image_visibility_follows_the_configurator_databag(
    ctx: Context, garm_api: _GarmApiMocks, databag_value: str | None, expected: str
):
    """
    arrange: A configurator unit publishing image_visibility, an empty value, or nothing — the
        last being an older configurator that predates the option.
    act: Run update-status.
    assert: The scaleset spec carries the visibility, or none so the provider default applies.
    """
    data = {**_PROVIDER_UNIT_DATA, **_SCALESET_UNIT_DATA}
    if databag_value is not None:
        data["image_visibility"] = databag_value
    ctx.run(ctx.on.update_status(), _state(configurator_units_data={0: data}))

    specs = garm_api.scaleset.return_value.reconcile.call_args[0][0]
    assert [spec.image_visibility for spec in specs] == [expected]


@pytest.mark.parametrize(
    "databag_value, expected",
    [("sg-runner", "sg-runner"), (None, "")],
    ids=["set", "absent"],
)
def test_security_group_follows_the_configurator_databag(
    ctx: Context, garm_api: _GarmApiMocks, databag_value: str | None, expected: str
):
    """
    arrange: A configurator unit publishing security_group, or nothing — the last being an
        older configurator that predates the option.
    act: Run update-status.
    assert: The scaleset spec carries the group, or none so the provider's default applies.
    """
    data = {**_PROVIDER_UNIT_DATA, **_SCALESET_UNIT_DATA}
    if databag_value is not None:
        data["security_group"] = databag_value
    ctx.run(ctx.on.update_status(), _state(configurator_units_data={0: data}))

    specs = garm_api.scaleset.return_value.reconcile.call_args[0][0]
    assert [spec.security_group for spec in specs] == [expected]


# --- Event wiring -------------------------------------------------------------------------


def _relation(state: State, endpoint: str) -> Relation:
    """Return the state's relation on the given endpoint."""
    return next(relation for relation in state.relations if relation.endpoint == endpoint)  # type: ignore[return-value]


_OBSERVED_EVENTS = [
    pytest.param(lambda ctx, _: ctx.on.install(), id="install"),
    pytest.param(lambda ctx, _: ctx.on.leader_elected(), id="leader-elected"),
    pytest.param(lambda ctx, _: ctx.on.update_status(), id="update-status"),
]
for _endpoint, _id in (
    (GARM_CONFIGURATOR_RELATION_NAME, "configurator"),
    (DEBUG_SSH_INTEGRATION_NAME, "debug-ssh"),
):
    _OBSERVED_EVENTS += [
        pytest.param(
            lambda ctx, state, endpoint=_endpoint: ctx.on.relation_joined(
                _relation(state, endpoint)
            ),
            id=f"{_id}-relation-joined",
        ),
        pytest.param(
            lambda ctx, state, endpoint=_endpoint: ctx.on.relation_changed(
                _relation(state, endpoint)
            ),
            id=f"{_id}-relation-changed",
        ),
        pytest.param(
            lambda ctx, state, endpoint=_endpoint: ctx.on.relation_departed(
                _relation(state, endpoint), remote_unit=0
            ),
            id=f"{_id}-relation-departed",
        ),
        pytest.param(
            lambda ctx, state, endpoint=_endpoint: ctx.on.relation_broken(
                _relation(state, endpoint)
            ),
            id=f"{_id}-relation-broken",
        ),
    ]


@pytest.mark.parametrize("event", _OBSERVED_EVENTS)
def test_every_observed_event_reconciles(
    ctx: Context, garm_api: _GarmApiMocks, event: typing.Callable
):
    """
    arrange: A ready charm related to garm-configurator and debug-ssh.
    act: Run each event the charm observes.
    assert: Every one drives a full reconcile. The charm holds no per-event delta logic, so an
        observer that is missed leaves GARM unsynced until the next hook happens to fire.
    """
    state = _state(debug_ssh_related=True)

    ctx.run(event(ctx, state), state)

    garm_api.auth.from_login.assert_called_once()


def test_maybe_first_run_emits_sys_startup(ctx: Context, garm_api: _GarmApiMocks):
    """
    arrange: A leader whose GARM reports itself uninitialised, with owasp_log patched.
    act: Run update-status so the first-run path completes.
    assert: sys_startup is emitted once, marking the one-time GARM initialisation.
    """
    garm_api.client.return_value.is_initialized.return_value = False
    with patch("charm.owasp_log") as mock_log:
        ctx.run(ctx.on.update_status(), _state())
    mock_log.sys_startup.assert_called_once()


def test_get_credentials_action_emits_authz_admin(ctx: Context, garm_api: _GarmApiMocks):
    """
    arrange: A leader whose admin-credentials secret exists, with owasp_log patched.
    act: Run the get-credentials action.
    assert: authz_admin is emitted for the privileged disclosure, so it is auditable.
    """
    with patch("charm.owasp_log") as mock_log:
        ctx.run(ctx.on.action("get-credentials"), _state(secrets=_owned_secrets()))
    mock_log.authz_admin.assert_called_once()
    assert mock_log.authz_admin.call_args.kwargs["admin_activity"] == "get_credentials"


def test_on_remove_emits_sys_shutdown(ctx: Context, garm_api: _GarmApiMocks):
    """
    arrange: A ready leader with zero planned units and an initialised GARM, owasp_log patched.
    act: Emit the application remove event.
    assert: sys_shutdown is emitted, marking application teardown.
    """
    with patch("charm.GarmResourceCleanup"), patch("charm.owasp_log") as mock_log:
        ctx.run(ctx.on.remove(), _state(secrets=_owned_secrets(), planned_units=0))
    mock_log.sys_shutdown.assert_called_once()


def test_log_forwarder_is_instantiated(ctx: Context, garm_api: _GarmApiMocks):
    """
    arrange: The go-framework-provided LogForwarder patched so we can observe its construction.
    act: Run any hook so the charm __init__ executes.
    assert: A LogForwarder is wired on the framework's 'logging' relation, so the security
        events the charm forwards can reach Loki without the charm declaring its own forwarder.
    """
    with patch("charms.loki_k8s.v1.loki_push_api.LogForwarder") as forwarder_cls:
        ctx.run(ctx.on.update_status(), _state())
    forwarder_cls.assert_called_once()
    assert forwarder_cls.call_args.kwargs["relation_name"] == "logging"
