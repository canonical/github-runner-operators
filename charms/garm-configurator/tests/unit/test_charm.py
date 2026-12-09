# Copyright 2026 Canonical Ltd.
# See LICENSE file for licensing details.

"""Unit tests for GarmConfiguratorCharm."""

import dataclasses
import json

import ops
import pytest
from scenario import Context, Relation, Secret, State

from charm import GarmConfiguratorCharm


def _make_secret():
    return Secret(tracked_content={"value": "s3cr3t"})


def _make_private_key_secret():
    return Secret(tracked_content={"value": "random-secret"})


def _make_garm_configurator_relation():
    return Relation(endpoint="garm-configurator")


def _relation_value(relation: Relation, key: str):
    """Return a JSON-encoded provider relation value, failing if the key is absent."""
    return json.loads(relation.local_unit_data[key])


def _scaleset_value(relation: Relation, key: str):
    """Return a raw-string scaleset relation value, failing if the key is absent."""
    return relation.local_unit_data[key]


def _scaleset_value_or_empty(relation: Relation, key: str):
    """Return a scaleset relation value, treating an omitted empty value as "".

    Juju and ops-scenario drop relation keys whose value is an empty string, so an unset field
    is indistinguishable from a key that was never written. Non-empty fields use
    ``_scaleset_value`` so a dropped key still fails the assertion.
    """
    return relation.local_unit_data.get(key, "")


def _valid_config(secret: Secret, private_key_secret: Secret) -> dict:
    return {
        "openstack-auth-url": "https://keystone.example.com:5000/v3",
        "openstack-username": "admin",
        "openstack-password": secret.id,
        "openstack-project-name": "myproject",
        "openstack-user-domain-name": "Default",
        "openstack-project-domain-name": "Default",
        "openstack-region-name": "RegionOne",
        "openstack-network": "external-net",
        "github-app-id": 99999,
        "github-app-installation-id": 67890,
        "github-app-private-key": private_key_secret.id,
        "name": "my-scaleset",
        "flavor": "m1.large",
        "os-arch": "amd64",
        "min-idle-runner": 0,
        "max-runner": 5,
        "repo": "myorg/myrepo",
    }


def test_charm_blocked_with_valid_config_no_image_source():
    """
    arrange: All configs are valid but no image builder relation.
    act: Run config-changed.
    assert: Unit is blocked until an image is configured or an image builder is integrated.
    """
    ctx = Context(GarmConfiguratorCharm)
    secret = _make_secret()
    pk_secret = _make_private_key_secret()
    state = State(
        config=_valid_config(secret, pk_secret), secrets=[secret, pk_secret], leader=True
    )
    out = ctx.run(ctx.on.config_changed(), state)
    assert out.unit_status == ops.BlockedStatus("Missing image config or image builder relation")


def test_configured_image_is_published_without_image_relation():
    """
    arrange: A stable image name is configured and only the GARM relation is joined.
    act: Run config-changed.
    assert: The charm is ready and publishes the complete payload with the stable image name.
    """
    ctx = Context(GarmConfiguratorCharm)
    secret = _make_secret()
    pk_secret = _make_private_key_secret()
    config = _valid_config(secret, pk_secret)
    config["image"] = "runner-noble-amd64"
    garm_relation = _make_garm_configurator_relation()
    state = State(
        config=config,
        secrets=[secret, pk_secret],
        relations=[garm_relation],
        leader=True,
    )

    out = ctx.run(ctx.on.config_changed(), state)

    garm_out = out.get_relation(garm_relation.id)
    assert out.unit_status == ops.ActiveStatus("Ready")
    assert "image" not in garm_out.local_unit_data
    assert _scaleset_value(garm_out, "image_id") == "runner-noble-amd64"
    assert _relation_value(garm_out, "openstack_auth_url") == (
        "https://keystone.example.com:5000/v3"
    )
    assert _relation_value(garm_out, "github_app_id") == 99999


def test_configured_image_takes_precedence_without_disabling_image_relation():
    """
    arrange: A stable image is configured and the legacy image relation provides a UUID.
    act: Run config-changed.
    assert: GARM receives the stable name, the relation receives credentials, and status reports
        that the configured image overrides the builder.
    """
    ctx = Context(GarmConfiguratorCharm)
    secret = _make_secret()
    pk_secret = _make_private_key_secret()
    config = _valid_config(secret, pk_secret)
    config["image"] = "runner-noble-amd64"
    image_relation = Relation(endpoint="image", remote_units_data={0: {"id": "legacy-uuid"}})
    garm_relation = _make_garm_configurator_relation()
    state = State(
        config=config,
        secrets=[secret, pk_secret],
        relations=[image_relation, garm_relation],
        leader=True,
    )

    out = ctx.run(ctx.on.config_changed(), state)

    assert out.unit_status == ops.ActiveStatus("Ready; configured image overrides image builder")
    assert _scaleset_value(out.get_relation(garm_relation.id), "image_id") == (
        "runner-noble-amd64"
    )
    assert out.get_relation(image_relation.id).local_unit_data["project_name"] == "myproject"


def test_blank_configured_image_falls_back_to_image_relation():
    """
    arrange: The image config is blank and the legacy image relation provides a UUID.
    act: Run config-changed.
    assert: GARM receives the related UUID, preserving existing deployments.
    """
    ctx = Context(GarmConfiguratorCharm)
    secret = _make_secret()
    pk_secret = _make_private_key_secret()
    config = _valid_config(secret, pk_secret)
    config["image"] = "   "
    image_relation = Relation(endpoint="image", remote_units_data={0: {"id": "legacy-uuid"}})
    garm_relation = _make_garm_configurator_relation()
    state = State(
        config=config,
        secrets=[secret, pk_secret],
        relations=[image_relation, garm_relation],
        leader=True,
    )

    out = ctx.run(ctx.on.config_changed(), state)

    assert out.unit_status == ops.ActiveStatus("Ready")
    assert _scaleset_value(out.get_relation(garm_relation.id), "image_id") == "legacy-uuid"


def test_clearing_configured_image_falls_back_to_image_relation():
    """
    arrange: A configured image takes precedence over a related legacy image UUID.
    act: Clear the image config while the image builder relation remains.
    assert: The charm stays ready and republishes the related UUID to GARM.
    """
    ctx = Context(GarmConfiguratorCharm)
    secret = _make_secret()
    pk_secret = _make_private_key_secret()
    config = _valid_config(secret, pk_secret)
    config["image"] = "runner-noble-amd64"
    image_relation = Relation(endpoint="image", remote_units_data={0: {"id": "legacy-uuid"}})
    garm_relation = _make_garm_configurator_relation()
    state = State(
        config=config,
        secrets=[secret, pk_secret],
        relations=[image_relation, garm_relation],
        leader=True,
    )
    configured = ctx.run(ctx.on.config_changed(), state)
    cleared_config = dict(config)
    cleared_config["image"] = ""

    cleared = ctx.run(
        ctx.on.config_changed(),
        dataclasses.replace(configured, config=cleared_config),
    )

    assert cleared.unit_status == ops.ActiveStatus("Ready")
    assert _scaleset_value(cleared.get_relation(garm_relation.id), "image_id") == "legacy-uuid"


def test_clearing_configured_image_without_relation_withdraws_only_image():
    """
    arrange: A configured image has published a complete GARM relation payload.
    act: Clear the image config while no image builder relation exists.
    assert: The charm blocks and withdraws only the image, retaining credentials so GARM
        can remove the old scale set.
    """
    ctx = Context(GarmConfiguratorCharm)
    secret = _make_secret()
    pk_secret = _make_private_key_secret()
    config = _valid_config(secret, pk_secret)
    config["image"] = "runner-noble-amd64"
    garm_relation = _make_garm_configurator_relation()
    state = State(
        config=config,
        secrets=[secret, pk_secret],
        relations=[garm_relation],
        leader=True,
    )
    configured = ctx.run(ctx.on.config_changed(), state)
    cleared_config = dict(config)
    cleared_config["image"] = ""

    cleared = ctx.run(
        ctx.on.config_changed(),
        dataclasses.replace(configured, config=cleared_config),
    )

    garm_out = cleared.get_relation(garm_relation.id)
    assert cleared.unit_status == ops.BlockedStatus(
        "Missing image config or image builder relation"
    )
    assert _scaleset_value_or_empty(garm_out, "image_id") == ""
    assert _relation_value(garm_out, "openstack_auth_url") == (
        "https://keystone.example.com:5000/v3"
    )
    assert "openstack_password_secret_uri" in garm_out.local_unit_data
    assert _relation_value(garm_out, "github_private_key_secret_uri")
    relation_id = garm_relation.id
    relation_secrets = {
        secret.label: secret for secret in cleared.secrets if secret.label is not None
    }
    assert relation_id in relation_secrets["configurator-password"].remote_grants
    assert relation_id in relation_secrets["configurator-github-key"].remote_grants


# Represents a missing config value in parameterized tests below
_MISSING_CONFIG_SENTINEL = object()


@pytest.mark.parametrize(
    "config_mutations, expected_message",
    [
        pytest.param(
            {"openstack-auth-url": _MISSING_CONFIG_SENTINEL},
            "Missing required configuration: openstack-auth-url",
            id="missing-auth-url",
        ),
        pytest.param(
            {"openstack-username": ""},
            "Missing required configuration: openstack-username",
            id="empty-username",
        ),
        pytest.param(
            {"openstack-password": _MISSING_CONFIG_SENTINEL},
            "Missing required configuration: openstack-password",
            id="missing-password",
        ),
        pytest.param(
            {"openstack-network": "   "},
            "Missing required configuration: openstack-network",
            id="whitespace-only-network",
        ),
        pytest.param(
            {"github-app-id": _MISSING_CONFIG_SENTINEL},
            "Missing required configuration: github-app-id",
            id="missing-github-app-id",
        ),
        pytest.param(
            {"github-app-installation-id": _MISSING_CONFIG_SENTINEL},
            "Missing required configuration: github-app-installation-id",
            id="missing-github-app-installation-id",
        ),
        pytest.param(
            {"github-app-private-key": _MISSING_CONFIG_SENTINEL},
            "Missing required configuration: github-app-private-key",
            id="missing-github-app-private-key",
        ),
        pytest.param(
            {"name": _MISSING_CONFIG_SENTINEL},
            "Missing required configuration: name",
            id="missing-name",
        ),
        pytest.param(
            {"flavor": ""},
            "Missing required configuration: flavor",
            id="empty-flavor",
        ),
        pytest.param(
            {"os-arch": "   "},
            "Missing required configuration: os-arch",
            id="whitespace-only-os-arch",
        ),
        pytest.param(
            {"openstack-auth-url": "ftp://invalid.example.com"},
            "openstack-auth-url must be a valid http:// or https:// URL with a host and port",
            id="invalid-auth-url",
        ),
        pytest.param(
            {"min-idle-runner": -1},
            "min-idle-runner must be non-negative",
            id="negative-min-idle-runner",
        ),
        pytest.param(
            {"max-runner": -5},
            "max-runner must be greater than 0",
            id="negative-max-runner",
        ),
        pytest.param(
            {"max-runner": 0},
            "max-runner must be greater than 0",
            id="zero-max-runner",
        ),
        pytest.param(
            {"min-idle-runner": 5, "max-runner": 3},
            "max-runner must be greater than or equal to min-idle-runner",
            id="max-runner-less-than-min-idle-runner",
        ),
        pytest.param(
            {"repo": _MISSING_CONFIG_SENTINEL},
            "At least one of repo or org must be provided",
            id="neither-repo-nor-org",
        ),
        pytest.param(
            {"org": "myorg"},
            "repo and org are mutually exclusive",
            id="repo-and-org-both-set",
        ),
        pytest.param(
            {"image-visibility": "everyone"},
            "image-visibility must be one of: public, private, shared, community, all",
            id="invalid-image-visibility",
        ),
    ],
)
def test_charm_blocked_invalid_config(config_mutations: dict, expected_message: str):
    """
    arrange: Config is invalid (missing, empty, or has an invalid value).
    act: Run config-changed.
    assert: Unit status is Blocked with the expected message.
    """
    ctx = Context(GarmConfiguratorCharm)
    secret = _make_secret()
    pk_secret = _make_private_key_secret()
    config = _valid_config(secret, pk_secret)
    for key, value in config_mutations.items():
        if value is _MISSING_CONFIG_SENTINEL:
            del config[key]
        else:
            config[key] = value
    state = State(config=config, secrets=[secret, pk_secret], leader=True)
    out = ctx.run(ctx.on.config_changed(), state)
    assert out.unit_status == ops.BlockedStatus(expected_message)


def test_charm_logs_invalid_config_detail(caplog: pytest.LogCaptureFixture):
    """
    arrange: A required config value is missing.
    act: Run config-changed.
    assert: The full validation detail is logged at WARNING level, so it is
        discoverable in juju debug-log even when Juju truncates the status.
    """
    ctx = Context(GarmConfiguratorCharm)
    secret = _make_secret()
    pk_secret = _make_private_key_secret()
    config = _valid_config(secret, pk_secret)
    del config["openstack-auth-url"]
    state = State(config=config, secrets=[secret, pk_secret], leader=True)
    ctx.run(ctx.on.config_changed(), state)
    assert any(
        record.levelname == "WARNING"
        and "Missing required configuration: openstack-auth-url" in record.message
        for record in caplog.records
    )


def test_charm_blocked_password_secret_missing_value_key():
    """
    arrange: openstack-password secret exists but lacks 'value' key.
    act: Run config-changed.
    assert: Unit status is Blocked.
    """
    ctx = Context(GarmConfiguratorCharm)
    secret = Secret(tracked_content={"wrong-key": "data"})
    pk_secret = _make_private_key_secret()
    config = _valid_config(secret, pk_secret)
    state = State(config=config, secrets=[secret, pk_secret], leader=True)
    out = ctx.run(ctx.on.config_changed(), state)
    assert out.unit_status == ops.BlockedStatus(
        "openstack-password secret is invalid or missing 'value' key"
    )


def test_charm_blocked_password_secret_not_found():
    """
    arrange: openstack-password references a secret that doesn't exist in state.
    act: Run config-changed.
    assert: Unit status is Blocked.
    """
    ctx = Context(GarmConfiguratorCharm)
    secret = _make_secret()
    pk_secret = _make_private_key_secret()
    config = _valid_config(secret, pk_secret)
    state = State(config=config, secrets=[pk_secret], leader=True)
    out = ctx.run(ctx.on.config_changed(), state)
    assert out.unit_status == ops.BlockedStatus(
        "openstack-password secret is invalid or missing 'value' key"
    )


def test_charm_not_blocked_with_http_auth_url():
    """
    arrange: openstack-auth-url uses http:// (not https://).
    act: Run config-changed.
    assert: Unit is ready because http:// is a valid scheme.
    """
    ctx = Context(GarmConfiguratorCharm)
    secret = _make_secret()
    pk_secret = _make_private_key_secret()
    config = _valid_config(secret, pk_secret)
    config["openstack-auth-url"] = "http://keystone.local:5000/v3"
    config["image"] = "runner-noble-amd64"
    state = State(config=config, secrets=[secret, pk_secret], leader=True)
    out = ctx.run(ctx.on.config_changed(), state)
    assert out.unit_status == ops.ActiveStatus("Ready")


def test_charm_blocked_github_app_private_key_secret_missing_value_key():
    """
    arrange: github-app-private-key secret exists but lacks 'value' key.
    act: Run config-changed.
    assert: Unit status is Blocked.
    """
    ctx = Context(GarmConfiguratorCharm)
    secret = _make_secret()
    bad_pk_secret = Secret(tracked_content={"wrong-key": "data"})
    config = _valid_config(secret, bad_pk_secret)
    state = State(config=config, secrets=[secret, bad_pk_secret], leader=True)
    out = ctx.run(ctx.on.config_changed(), state)
    assert out.unit_status == ops.BlockedStatus(
        "github-app-private-key secret is invalid or missing 'value' key"
    )


def test_charm_blocked_github_app_private_key_secret_not_found():
    """
    arrange: github-app-private-key references a secret not in state.
    act: Run config-changed.
    assert: Unit status is Blocked.
    """
    ctx = Context(GarmConfiguratorCharm)
    secret = _make_secret()
    pk_secret = _make_private_key_secret()
    config = _valid_config(secret, pk_secret)
    state = State(config=config, secrets=[secret], leader=True)
    out = ctx.run(ctx.on.config_changed(), state)
    assert out.unit_status == ops.BlockedStatus(
        "github-app-private-key secret is invalid or missing 'value' key"
    )


def test_charm_active_with_org_and_runner_group():
    """
    arrange: org and runner-group are set (no repo).
    act: Run config-changed.
    assert: Unit status is Active.
    """
    ctx = Context(GarmConfiguratorCharm)
    secret = _make_secret()
    pk_secret = _make_private_key_secret()
    config = _valid_config(secret, pk_secret)
    del config["repo"]
    config["org"] = "myorg"
    config["runner-group"] = "my-group"
    image_relation = Relation(endpoint="image", remote_units_data={0: {"id": "abc-image-uuid"}})
    state = State(
        config=config, secrets=[secret, pk_secret], relations=[image_relation], leader=True
    )
    out = ctx.run(ctx.on.config_changed(), state)
    assert out.unit_status == ops.ActiveStatus("Ready")


def test_charm_active_with_org_only():
    """
    arrange: Only org is set (no repo, no runner-group).
    act: Run config-changed.
    assert: Unit status is Active.
    """
    ctx = Context(GarmConfiguratorCharm)
    secret = _make_secret()
    pk_secret = _make_private_key_secret()
    config = _valid_config(secret, pk_secret)
    del config["repo"]
    config["org"] = "myorg"
    image_relation = Relation(endpoint="image", remote_units_data={0: {"id": "abc-image-uuid"}})
    state = State(
        config=config, secrets=[secret, pk_secret], relations=[image_relation], leader=True
    )
    out = ctx.run(ctx.on.config_changed(), state)
    assert out.unit_status == ops.ActiveStatus("Ready")


def test_reconcile_writes_openstack_credentials_to_image_relation():
    """
    arrange: Valid config and an image relation with no existing data.
    act: relation_joined fires (holistic reconcile).
    assert: All six OpenStack credential fields are written to local unit data.
    """
    ctx = Context(GarmConfiguratorCharm)
    secret = _make_secret()
    pk_secret = _make_private_key_secret()
    image_relation = Relation(endpoint="image")
    state = State(
        config=_valid_config(secret, pk_secret),
        secrets=[secret, pk_secret],
        relations=[image_relation],
        leader=True,
    )
    out = ctx.run(ctx.on.relation_joined(image_relation), state)
    rel_out = out.get_relation(image_relation.id)
    assert rel_out.local_unit_data["auth_url"] == "https://keystone.example.com:5000/v3"
    assert rel_out.local_unit_data["username"] == "admin"
    assert rel_out.local_unit_data["password"] == "s3cr3t"
    assert rel_out.local_unit_data["project_name"] == "myproject"
    assert rel_out.local_unit_data["user_domain_name"] == "Default"
    assert rel_out.local_unit_data["project_domain_name"] == "Default"


def test_reconcile_writes_credentials_on_secret_changed():
    """
    arrange: Valid config, existing image relation, OpenStack password secret has a new revision.
    act: secret_changed fires for the password secret.
    assert: The rotated password (latest revision) is pushed to the relation databag.
    """
    ctx = Context(GarmConfiguratorCharm)
    secret = Secret(
        tracked_content={"value": "old-password"}, latest_content={"value": "new-password"}
    )
    pk_secret = _make_private_key_secret()
    image_relation = Relation(endpoint="image")
    state = State(
        config=_valid_config(secret, pk_secret),
        secrets=[secret, pk_secret],
        relations=[image_relation],
        leader=True,
    )
    out = ctx.run(ctx.on.secret_changed(secret), state)
    rel_out = out.get_relation(image_relation.id)
    assert rel_out.local_unit_data["password"] == "new-password"


def test_reconcile_writes_credentials_on_config_changed_with_existing_relation():
    """
    arrange: Valid config and an existing image relation.
    act: config-changed fires (holistic reconcile).
    assert: Credentials are written to the relation even outside relation_joined.
    """
    ctx = Context(GarmConfiguratorCharm)
    secret = _make_secret()
    pk_secret = _make_private_key_secret()
    image_relation = Relation(endpoint="image")
    state = State(
        config=_valid_config(secret, pk_secret),
        secrets=[secret, pk_secret],
        relations=[image_relation],
        leader=True,
    )
    out = ctx.run(ctx.on.config_changed(), state)
    rel_out = out.get_relation(image_relation.id)
    assert rel_out.local_unit_data["auth_url"] == "https://keystone.example.com:5000/v3"
    assert rel_out.local_unit_data["project_name"] == "myproject"


def test_reconcile_does_not_write_credentials_when_config_invalid():
    """
    arrange: Missing openstack-auth-url and an image relation joined.
    act: relation_joined fires.
    assert: Local unit data remains empty (no credentials forwarded).
    """
    ctx = Context(GarmConfiguratorCharm)
    secret = _make_secret()
    pk_secret = _make_private_key_secret()
    config = _valid_config(secret, pk_secret)
    del config["openstack-auth-url"]
    image_relation = Relation(endpoint="image")
    state = State(
        config=config,
        secrets=[secret, pk_secret],
        relations=[image_relation],
        leader=True,
    )
    out = ctx.run(ctx.on.relation_joined(image_relation), state)
    rel_out = out.get_relation(image_relation.id)
    assert "auth_url" not in rel_out.local_unit_data


def test_status_waiting_when_image_relation_has_no_uuid():
    """
    arrange: Valid config, image relation joined, but provider has not set an image UUID yet.
    act: relation_changed fires (no UUID in remote data).
    assert: Unit waits specifically for the connected image builder.
    """
    ctx = Context(GarmConfiguratorCharm)
    secret = _make_secret()
    pk_secret = _make_private_key_secret()
    image_relation = Relation(endpoint="image")
    state = State(
        config=_valid_config(secret, pk_secret),
        secrets=[secret, pk_secret],
        relations=[image_relation],
        leader=True,
    )
    out = ctx.run(ctx.on.relation_changed(image_relation), state)
    assert out.unit_status == ops.WaitingStatus("Waiting for image UUID from image builder")


def test_status_active_when_image_uuid_is_present():
    """
    arrange: Valid config, image relation joined, provider has set a UUID.
    act: relation_changed fires with UUID in remote data.
    assert: Unit status is Active.
    """
    ctx = Context(GarmConfiguratorCharm)
    secret = _make_secret()
    pk_secret = _make_private_key_secret()
    image_relation = Relation(endpoint="image", remote_units_data={0: {"id": "abc-image-uuid"}})
    state = State(
        config=_valid_config(secret, pk_secret),
        secrets=[secret, pk_secret],
        relations=[image_relation],
        leader=True,
    )
    out = ctx.run(ctx.on.relation_changed(image_relation), state)
    assert out.unit_status == ops.ActiveStatus("Ready")


def test_status_blocked_on_relation_broken():
    """
    arrange: Valid config and the image relation being torn down.
    act: relation_broken fires.
    assert: Unit is blocked because ops excludes the breaking relation from model.relations,
        leaving no configured or related image source.
    """
    ctx = Context(GarmConfiguratorCharm)
    secret = _make_secret()
    pk_secret = _make_private_key_secret()
    image_relation = Relation(endpoint="image")
    state = State(
        config=_valid_config(secret, pk_secret),
        secrets=[secret, pk_secret],
        relations=[image_relation],
        leader=True,
    )
    out = ctx.run(ctx.on.relation_broken(image_relation), state)
    assert out.unit_status == ops.BlockedStatus("Missing image config or image builder relation")


def test_garm_configurator_relation_data_reflects_charm_state():
    """
    arrange: Valid config and an active garm-configurator relation.
    act: Run config-changed.
    assert: The charm writes all expected scaleset fields to local unit relation data.
    """
    ctx = Context(GarmConfiguratorCharm)
    secret = _make_secret()
    pk_secret = _make_private_key_secret()
    config = _valid_config(secret, pk_secret)
    config["labels"] = "self-hosted,linux"
    config["pre-install-scripts"] = "echo hello"
    garm_relation = _make_garm_configurator_relation()
    state = State(
        config=config,
        secrets=[secret, pk_secret],
        relations=[garm_relation],
        leader=True,
    )

    out = ctx.run(ctx.on.config_changed(), state)

    rel_out = out.get_relation(garm_relation.id)
    expected_relation_data = {
        "name": "my-scaleset",
        "provider_name": "garm-configurator-0",
        "flavor": "m1.large",
        "os_arch": "amd64",
        "min_idle_runner": "0",
        "max_runner": "5",
        "labels": "self-hosted,linux",
        "runner_group": "Default",
        "pre_install_scripts": '{"pre_install.sh": "echo hello"}',
        "repo": "myorg/myrepo",
    }
    for key, value in expected_relation_data.items():
        assert _scaleset_value(rel_out, key) == value


def test_reconcile_writes_full_config_to_garm_relation():
    """
    arrange: All configs valid, image relation has a UUID, garm relation is joined.
    act: config-changed fires (holistic reconcile).
    assert: The full config payload (provider, github, scaleset, image_id) is written
        to the garm-configurator relation's local unit data.
    """
    ctx = Context(GarmConfiguratorCharm)
    secret = _make_secret()
    pk_secret = _make_private_key_secret()
    image_relation = Relation(endpoint="image", remote_units_data={0: {"id": "abc-image-uuid"}})
    garm_relation = Relation(endpoint="garm-configurator")
    state = State(
        config=_valid_config(secret, pk_secret),
        secrets=[secret, pk_secret],
        relations=[image_relation, garm_relation],
        leader=True,
    )
    out = ctx.run(ctx.on.config_changed(), state)
    garm_out = out.get_relation(garm_relation.id)

    # Provider config
    assert _relation_value(garm_out, "openstack_auth_url") == (
        "https://keystone.example.com:5000/v3"
    )
    assert _relation_value(garm_out, "openstack_username") == "admin"
    assert _relation_value(garm_out, "openstack_password") is None
    assert _relation_value(garm_out, "openstack_password_secret_uri")
    assert _relation_value(garm_out, "openstack_project_name") == "myproject"
    assert _relation_value(garm_out, "openstack_user_domain_name") == "Default"
    assert _relation_value(garm_out, "openstack_project_domain_name") == "Default"
    assert _relation_value(garm_out, "openstack_region_name") == "RegionOne"
    assert _relation_value(garm_out, "openstack_network") == "external-net"

    # GitHub config
    assert _relation_value(garm_out, "github_app_id") == 99999
    assert _relation_value(garm_out, "github_installation_id") == 67890
    assert "github_private_key" not in garm_out.local_unit_data
    assert _relation_value(garm_out, "github_private_key_secret_uri")

    # Scaleset config
    assert _scaleset_value(garm_out, "name") == "my-scaleset"
    assert _scaleset_value(garm_out, "flavor") == "m1.large"
    assert _scaleset_value(garm_out, "os_arch") == "amd64"
    assert _scaleset_value(garm_out, "min_idle_runner") == "0"
    assert _scaleset_value(garm_out, "max_runner") == "5"
    assert _scaleset_value(garm_out, "repo") == "myorg/myrepo"
    assert _scaleset_value(garm_out, "runner_group") == "Default"
    assert _scaleset_value_or_empty(garm_out, "org") == ""

    # Image UUID
    assert _scaleset_value(garm_out, "image_id") == "abc-image-uuid"


def test_reconcile_writes_garm_data_without_image_uuid():
    """
    arrange: All configs valid, garm relation joined, but image relation has NO UUID.
    act: config-changed fires.
    assert: The model-based saves write the scaleset fields and the provider payload with an
        empty image ID, so GARM can still resolve the provider while no scaleset is created.
    """
    ctx = Context(GarmConfiguratorCharm)
    secret = _make_secret()
    pk_secret = _make_private_key_secret()
    image_relation = Relation(endpoint="image")  # No remote units data
    garm_relation = Relation(endpoint="garm-configurator")
    state = State(
        config=_valid_config(secret, pk_secret),
        secrets=[secret, pk_secret],
        relations=[image_relation, garm_relation],
        leader=True,
    )
    out = ctx.run(ctx.on.config_changed(), state)
    garm_out = out.get_relation(garm_relation.id)
    assert _scaleset_value(garm_out, "name") == "my-scaleset"
    assert _scaleset_value_or_empty(garm_out, "image_id") == ""
    assert _relation_value(garm_out, "github_app_id") == 99999
    assert _relation_value(garm_out, "openstack_auth_url") == (
        "https://keystone.example.com:5000/v3"
    )
    assert _relation_value(garm_out, "openstack_password_secret_uri")


def test_non_leader_is_blocked_and_publishes_nothing():
    """
    arrange: All configs valid, image has a UUID, garm relation joined, unit is not the leader.
    act: config-changed fires.
    assert: The unit is blocked with a leadership message and writes nothing to the relation, so
        only the leader publishes the payload and provisions the credential secrets.
    """
    ctx = Context(GarmConfiguratorCharm)
    secret = _make_secret()
    pk_secret = _make_private_key_secret()
    image_relation = Relation(endpoint="image", remote_units_data={0: {"id": "abc-image-uuid"}})
    garm_relation = Relation(endpoint="garm-configurator")
    state = State(
        config=_valid_config(secret, pk_secret),
        secrets=[secret, pk_secret],
        relations=[image_relation, garm_relation],
        leader=False,
    )
    out = ctx.run(ctx.on.config_changed(), state)
    garm_out = out.get_relation(garm_relation.id)
    assert out.unit_status == ops.BlockedStatus("Only the leader unit publishes relation data")
    assert "name" not in garm_out.local_unit_data
    assert "openstack_auth_url" not in garm_out.local_unit_data


def test_reconcile_writes_garm_data_on_relation_joined():
    """
    arrange: All configs valid, image has UUID, garm relation just joined.
    act: relation_joined fires.
    assert: Config payload is written to the garm relation's local unit data.
    """
    ctx = Context(GarmConfiguratorCharm)
    secret = _make_secret()
    pk_secret = _make_private_key_secret()
    image_relation = Relation(endpoint="image", remote_units_data={0: {"id": "abc-image-uuid"}})
    garm_relation = Relation(endpoint="garm-configurator")
    state = State(
        config=_valid_config(secret, pk_secret),
        secrets=[secret, pk_secret],
        relations=[image_relation, garm_relation],
        leader=True,
    )
    out = ctx.run(ctx.on.relation_joined(garm_relation), state)
    garm_out = out.get_relation(garm_relation.id)
    assert _scaleset_value(garm_out, "image_id") == "abc-image-uuid"
    assert _scaleset_value(garm_out, "name") == "my-scaleset"
    assert _relation_value(garm_out, "github_app_id") == 99999
    assert _relation_value(garm_out, "openstack_username") == "admin"


def test_reconcile_writes_optional_scaleset_fields_to_garm_relation():
    """
    arrange: Config uses org instead of repo, with runner_group and pre_install_scripts.
        Image UUID is present, garm relation is joined.
    act: config-changed fires.
    assert: org, runner_group, and pre_install_scripts are present in the
        garm relation data. repo is published as an empty string.
    """
    ctx = Context(GarmConfiguratorCharm)
    secret = _make_secret()
    pk_secret = _make_private_key_secret()
    config = _valid_config(secret, pk_secret)
    del config["repo"]
    config["org"] = "myorg"
    config["runner-group"] = "my-group"
    config["pre-install-scripts"] = '{"setup.sh": "#!/bin/bash\\necho hello"}'
    image_relation = Relation(endpoint="image", remote_units_data={0: {"id": "abc-image-uuid"}})
    garm_relation = Relation(endpoint="garm-configurator")
    state = State(
        config=config,
        secrets=[secret, pk_secret],
        relations=[image_relation, garm_relation],
        leader=True,
    )
    out = ctx.run(ctx.on.config_changed(), state)
    garm_out = out.get_relation(garm_relation.id)

    assert _scaleset_value(garm_out, "org") == "myorg"
    assert _scaleset_value(garm_out, "runner_group") == "my-group"
    assert _scaleset_value(garm_out, "pre_install_scripts") == json.dumps(
        {"pre_install.sh": '{"setup.sh": "#!/bin/bash\\necho hello"}'}
    )
    assert _scaleset_value_or_empty(garm_out, "repo") == ""


@pytest.mark.parametrize(
    "config_key, bad_value, expected_fragment",
    [
        pytest.param(
            "dockerhub-mirror",
            "ftp://registry.example.com",
            "dockerhub-mirror must be a valid http(s) URL",
            id="dockerhub-mirror-bad-scheme",
        ),
        pytest.param(
            "runner-http-proxy",
            "not-a-url",
            "runner-http-proxy must be a valid http(s) URL",
            id="runner-http-proxy-no-scheme",
        ),
        pytest.param(
            "otel-collector-endpoint",
            "://missing-host",
            "otel-collector-endpoint must be a valid http(s) URL",
            id="otel-collector-endpoint-missing-host",
        ),
        pytest.param(
            "aproxy-redirect-ports",
            "80,not-a-port",
            "aproxy-redirect-ports must be a comma-separated list of ports or N-M ranges in 1..65535",
            id="aproxy-redirect-ports-non-numeric",
        ),
        pytest.param(
            "aproxy-redirect-ports",
            "0",
            "aproxy-redirect-ports must be a comma-separated list of ports or N-M ranges in 1..65535",
            id="aproxy-redirect-ports-out-of-range",
        ),
        pytest.param(
            "aproxy-redirect-ports",
            "443-80",
            "aproxy-redirect-ports must be a comma-separated list of ports or N-M ranges in 1..65535",
            id="aproxy-redirect-ports-inverted-range",
        ),
        pytest.param(
            "aproxy-exclude-addresses",
            "10.0.0.1,not-an-ip",
            "aproxy-exclude-addresses must be a comma-separated list of IPv4 addresses, CIDRs, or ranges",
            id="aproxy-exclude-addresses-non-ip",
        ),
        pytest.param(
            "aproxy-exclude-addresses",
            "2001:db8::1",
            "aproxy-exclude-addresses only supports IPv4",
            id="aproxy-exclude-addresses-ipv6",
        ),
        pytest.param(
            "aproxy-exclude-addresses",
            "10.0.0.8-10.0.0.1",
            "aproxy-exclude-addresses must use ascending address ranges",
            id="aproxy-exclude-addresses-inverted-range",
        ),
        pytest.param(
            "runner-http-proxy",
            "http://pro xy.example.com",
            "runner-http-proxy must be a valid http(s) URL",
            id="runner-http-proxy-embedded-whitespace",
        ),
        pytest.param(
            "runner-http-proxy",
            "http://proxy.example.com:bad",
            "runner-http-proxy must be a valid http(s) URL",
            id="runner-http-proxy-invalid-port",
        ),
    ],
)
def test_charm_blocked_invalid_runner_config(
    config_key: str, bad_value: str, expected_fragment: str
):
    """
    arrange: A single runner config option is set to an invalid value.
    act: Run config-changed.
    assert: Unit status is Blocked with a message matching the expected fragment.
    """
    ctx = Context(GarmConfiguratorCharm)
    secret = _make_secret()
    pk_secret = _make_private_key_secret()
    config = _valid_config(secret, pk_secret)
    config[config_key] = bad_value
    state = State(config=config, secrets=[secret, pk_secret], leader=True)
    out = ctx.run(ctx.on.config_changed(), state)
    assert isinstance(out.unit_status, ops.BlockedStatus)
    assert expected_fragment in out.unit_status.message


def test_runner_config_aproxy_options_require_proxy():
    """
    arrange: aproxy options set without runner-http-proxy.
    act: Run config-changed.
    assert: Unit is Blocked — the aproxy options would otherwise silently no-op.
    """
    ctx = Context(GarmConfiguratorCharm)
    secret = _make_secret()
    pk_secret = _make_private_key_secret()
    config = _valid_config(secret, pk_secret)
    config["aproxy-redirect-ports"] = "80,443"
    state = State(config=config, secrets=[secret, pk_secret], leader=True)
    out = ctx.run(ctx.on.config_changed(), state)
    assert isinstance(out.unit_status, ops.BlockedStatus)
    assert "require runner-http-proxy to be set" in out.unit_status.message


def test_runner_config_fields_written_to_garm_configurator_relation():
    """
    arrange: Valid config with all six runner config options set.
    act: Run config-changed with a garm-configurator relation present.
    assert: All six runner config keys appear in the relation databag with correct values.
    """
    ctx = Context(GarmConfiguratorCharm)
    secret = _make_secret()
    pk_secret = _make_private_key_secret()
    config = _valid_config(secret, pk_secret)
    config["dockerhub-mirror"] = "https://mirror.example.com"
    config["runner-http-proxy"] = "http://proxy.example.com:3128"
    config["aproxy-exclude-addresses"] = (
        "10.0.0.1,10.0.1.42/16,10.0.0.0-10.141.167.255,192.168.0.0/16"
    )
    config["aproxy-redirect-ports"] = "80,443,8000-9000"
    config["otel-collector-endpoint"] = "http://otel.example.com:4317"
    config["pre-job-script"] = "  echo start  "
    garm_relation = _make_garm_configurator_relation()
    state = State(
        config=config,
        secrets=[secret, pk_secret],
        relations=[garm_relation],
        leader=True,
    )

    out = ctx.run(ctx.on.config_changed(), state)

    rel_out = out.get_relation(garm_relation.id)
    assert _scaleset_value(rel_out, "dockerhub_mirror") == "https://mirror.example.com"
    assert _scaleset_value(rel_out, "runner_http_proxy") == "http://proxy.example.com:3128"
    assert (
        _scaleset_value(rel_out, "aproxy_exclude_addresses")
        == "10.0.0.1,10.0.1.42/16,10.0.0.0-10.141.167.255,192.168.0.0/16"
    )
    assert _scaleset_value(rel_out, "aproxy_redirect_ports") == "80,443,8000-9000"
    assert _scaleset_value(rel_out, "otel_collector_endpoint") == "http://otel.example.com:4317"
    assert _scaleset_value(rel_out, "pre_job_script") == "echo start"


def test_runner_config_fields_empty_when_unset():
    """
    arrange: Valid config with no runner config options set.
    act: Run config-changed with a garm-configurator relation present.
    assert: The six runner config keys are published as empty strings.
    """
    ctx = Context(GarmConfiguratorCharm)
    secret = _make_secret()
    pk_secret = _make_private_key_secret()
    garm_relation = _make_garm_configurator_relation()
    state = State(
        config=_valid_config(secret, pk_secret),
        secrets=[secret, pk_secret],
        relations=[garm_relation],
        leader=True,
    )

    out = ctx.run(ctx.on.config_changed(), state)

    rel_out = out.get_relation(garm_relation.id)
    for key in (
        "dockerhub_mirror",
        "runner_http_proxy",
        "aproxy_exclude_addresses",
        "aproxy_redirect_ports",
        "otel_collector_endpoint",
        "pre_job_script",
    ):
        assert _scaleset_value_or_empty(rel_out, key) == ""


@pytest.mark.parametrize(
    "configured, expected",
    [(True, "true"), (False, "false"), (None, "true")],
    ids=["enabled", "disabled", "default"],
)
def test_enable_shell_written_to_garm_configurator_relation(configured, expected):
    """
    arrange: Valid config with enable-shell set on, off, or left at its default.
    act: Run config-changed with a garm-configurator relation present.
    assert: The databag carries the setting as a lowercase boolean string, which is how the
        garm charm parses it onto the scaleset; the default is on, so an operator gets a
        usable shell without extra configuration, and setting it false is what turns it off.
    """
    ctx = Context(GarmConfiguratorCharm)
    secret = _make_secret()
    pk_secret = _make_private_key_secret()
    config = _valid_config(secret, pk_secret)
    if configured is not None:
        config["enable-shell"] = configured
    garm_relation = _make_garm_configurator_relation()
    state = State(
        config=config, secrets=[secret, pk_secret], relations=[garm_relation], leader=True
    )

    out = ctx.run(ctx.on.config_changed(), state)

    assert _scaleset_value(out.get_relation(garm_relation.id), "enable_shell") == expected


@pytest.mark.parametrize(
    "configured, expected",
    [(True, "true"), (False, "false"), (None, "true")],
    ids=["enabled", "disabled", "default"],
)
def test_enabled_written_to_garm_configurator_relation(configured, expected):
    """
    arrange: Valid config with enabled set on, off, or left at its default.
    act: Run config-changed with a garm-configurator relation present.
    assert: The databag carries the setting as a lowercase boolean string, which is how the
        garm charm maps it onto the scaleset; the default is on, so an operator disables a
        scaleset with one config change and re-enables it by flipping the option back.
    """
    ctx = Context(GarmConfiguratorCharm)
    secret = _make_secret()
    pk_secret = _make_private_key_secret()
    config = _valid_config(secret, pk_secret)
    if configured is not None:
        config["enabled"] = configured
    garm_relation = _make_garm_configurator_relation()
    state = State(
        config=config, secrets=[secret, pk_secret], relations=[garm_relation], leader=True
    )

    out = ctx.run(ctx.on.config_changed(), state)

    assert _scaleset_value(out.get_relation(garm_relation.id), "enabled") == expected


def test_disabled_scaleset_reported_in_unit_status():
    """
    arrange: Valid config with the enabled option set to false and an image configured.
    act: Run config-changed.
    assert: Unit status is Active and names the disabled scaleset, so an operator sees the
        published intent in `juju status` instead of a bare "Ready". The note describes the
        intent the charm published, not an acknowledgement by garm.
    """
    ctx = Context(GarmConfiguratorCharm)
    secret = _make_secret()
    pk_secret = _make_private_key_secret()
    config = _valid_config(secret, pk_secret)
    config["enabled"] = False
    config["image"] = "runner-noble-amd64"
    state = State(config=config, secrets=[secret, pk_secret], leader=True)

    out = ctx.run(ctx.on.config_changed(), state)

    assert out.unit_status == ops.ActiveStatus("Ready; scaleset disabled (zero capacity)")


@pytest.mark.parametrize(
    "configured, expected",
    [("private", "private"), (" all ", "all"), (None, "")],
    ids=["private", "stripped", "unset"],
)
def test_image_visibility_written_to_garm_configurator_relation(configured, expected):
    """
    arrange: Valid config with image-visibility set, padded with whitespace, or unset.
    act: Run config-changed with a garm-configurator relation present.
    assert: The databag carries the stripped visibility, or an empty string when unset so
        the garm charm leaves the provider's default (public) in place.
    """
    ctx = Context(GarmConfiguratorCharm)
    secret = _make_secret()
    pk_secret = _make_private_key_secret()
    config = _valid_config(secret, pk_secret)
    if configured is not None:
        config["image-visibility"] = configured
    garm_relation = _make_garm_configurator_relation()
    state = State(
        config=config, secrets=[secret, pk_secret], relations=[garm_relation], leader=True
    )

    out = ctx.run(ctx.on.config_changed(), state)

    assert (
        _scaleset_value_or_empty(out.get_relation(garm_relation.id), "image_visibility")
        == expected
    )


@pytest.mark.parametrize(
    "configured, expected",
    [("sg-runner", "sg-runner"), (None, "")],
    ids=["set", "unset"],
)
def test_security_group_written_to_garm_configurator_relation(configured, expected):
    """
    arrange: Valid config with security-group set or unset.
    act: Run config-changed with a garm-configurator relation present.
    assert: The databag carries the group, or an empty string when unset so the provider
        attaches the project's default group.
    """
    ctx = Context(GarmConfiguratorCharm)
    secret = _make_secret()
    pk_secret = _make_private_key_secret()
    config = _valid_config(secret, pk_secret)
    if configured is not None:
        config["security-group"] = configured
    garm_relation = _make_garm_configurator_relation()
    state = State(
        config=config, secrets=[secret, pk_secret], relations=[garm_relation], leader=True
    )

    out = ctx.run(ctx.on.config_changed(), state)

    assert (
        _scaleset_value_or_empty(out.get_relation(garm_relation.id), "security_group") == expected
    )


def _make_secret_with_value(value: str) -> Secret:
    """Return a scenario secret holding the given value."""
    return Secret(tracked_content={"value": value})


def _valid_lxd_config(
    private_key_secret: Secret,
    client_certificate_secret: Secret,
    client_key_secret: Secret,
    server_certificate_secret: Secret | None = None,
) -> dict:
    """Return a valid LXD config that uses the given secrets."""
    config = {
        "provider-type": "lxd",
        "lxd-api-url": "https://lxd.example.com:8443",
        "lxd-project-name": "runners",
        "lxd-secure-boot": True,
        "lxd-client-certificate": client_certificate_secret.id,
        "lxd-client-key": client_key_secret.id,
        "github-app-id": 99999,
        "github-app-installation-id": 67890,
        "github-app-private-key": private_key_secret.id,
        "name": "lxd-scaleset",
        "flavor": "default",
        "os-arch": "amd64",
        "image": "ubuntu:24.04",
        "min-idle-runner": 1,
        "max-runner": 3,
        "repo": "myorg/myrepo",
        "labels": "lxd,ubuntu",
    }
    if server_certificate_secret is not None:
        config["lxd-server-certificate"] = server_certificate_secret.id
    return config


def test_lxd_provider_publishes_config_and_secret_uris_to_garm_relation():
    """
    arrange: A complete LXD config with operator-supplied certificate secrets.
    act: Run config-changed with a garm-configurator relation.
    assert: The relation carries the LXD provider settings and secret URIs, and no
        OpenStack credentials are required to reach Active.
    """
    ctx = Context(GarmConfiguratorCharm)
    pk_secret = _make_private_key_secret()
    certificate_secret = _make_secret_with_value("client-certificate")
    key_secret = _make_secret_with_value("client-key")
    garm_relation = _make_garm_configurator_relation()
    state = State(
        config=_valid_lxd_config(pk_secret, certificate_secret, key_secret),
        secrets=[pk_secret, certificate_secret, key_secret],
        relations=[garm_relation],
        leader=True,
    )

    out = ctx.run(ctx.on.config_changed(), state)

    garm_out = out.get_relation(garm_relation.id)
    assert out.unit_status == ops.ActiveStatus("Ready")
    assert _relation_value(garm_out, "provider_type") == "lxd"
    assert _relation_value(garm_out, "lxd_api_url") == "https://lxd.example.com:8443"
    assert _relation_value(garm_out, "lxd_project_name") == "runners"
    assert _relation_value(garm_out, "lxd_secure_boot") is True
    assert _relation_value(garm_out, "openstack_auth_url") is None

    secrets_by_label = {secret.label: secret for secret in out.secrets if secret.label is not None}
    certificate_id = _relation_value(garm_out, "lxd_client_certificate_secret_uri")
    key_id = _relation_value(garm_out, "lxd_client_key_secret_uri")
    assert certificate_id == str(secrets_by_label["configurator-lxd-client-certificate"].id)
    assert key_id == str(secrets_by_label["configurator-lxd-client-key"].id)
    assert (
        garm_relation.id in secrets_by_label["configurator-lxd-client-certificate"].remote_grants
    )


def test_lxd_provider_without_server_certificate_skips_its_secret():
    """
    arrange: An LXD config that leaves the optional server certificate unset.
    act: Run config-changed with a garm-configurator relation.
    assert: The relation carries an empty server certificate URI, so GARM can fall back to
        the system trust store, and no server certificate secret is created.
    """
    ctx = Context(GarmConfiguratorCharm)
    pk_secret = _make_private_key_secret()
    certificate_secret = _make_secret_with_value("client-certificate")
    key_secret = _make_secret_with_value("client-key")
    garm_relation = _make_garm_configurator_relation()
    state = State(
        config=_valid_lxd_config(pk_secret, certificate_secret, key_secret),
        secrets=[pk_secret, certificate_secret, key_secret],
        relations=[garm_relation],
        leader=True,
    )

    out = ctx.run(ctx.on.config_changed(), state)

    garm_out = out.get_relation(garm_relation.id)
    assert _relation_value(garm_out, "lxd_server_certificate_secret_uri") is None
    labels = {secret.label for secret in out.secrets if secret.label is not None}
    assert "configurator-lxd-server-certificate" not in labels


def test_switching_to_lxd_clears_openstack_credentials_and_secret():
    """
    arrange: An OpenStack deployment has published credentials to the image builder and the
        GARM relation.
    act: Switch provider-type to lxd and reconcile.
    assert: The image builder databag no longer holds the OpenStack password or connection
        details, and the obsolete password secret is removed so GARM keeps no access to it.
    """
    ctx = Context(GarmConfiguratorCharm)
    secret = _make_secret()
    pk_secret = _make_private_key_secret()
    image_relation = Relation(endpoint="image")
    garm_relation = _make_garm_configurator_relation()
    openstack_out = ctx.run(
        ctx.on.config_changed(),
        State(
            config=_valid_config(secret, pk_secret),
            secrets=[secret, pk_secret],
            relations=[image_relation, garm_relation],
            leader=True,
        ),
    )
    assert openstack_out.get_relation(image_relation.id).local_unit_data["password"] == "s3cr3t"

    certificate_secret = _make_secret_with_value("client-certificate")
    key_secret = _make_secret_with_value("client-key")
    out = ctx.run(
        ctx.on.config_changed(),
        dataclasses.replace(
            openstack_out,
            config=_valid_lxd_config(pk_secret, certificate_secret, key_secret),
            secrets=[*openstack_out.secrets, certificate_secret, key_secret],
        ),
    )

    image_out = out.get_relation(image_relation.id)
    for key in (
        "auth_url",
        "password",
        "project_domain_name",
        "project_name",
        "user_domain_name",
        "username",
    ):
        assert key not in image_out.local_unit_data
    labels = {secret.label for secret in out.secrets if secret.label is not None}
    assert "configurator-password" not in labels
    assert "configurator-lxd-client-certificate" in labels
    assert "configurator-lxd-client-key" in labels


def test_switching_to_openstack_removes_lxd_secrets():
    """
    arrange: An LXD deployment has published its client and server certificate secrets.
    act: Switch provider-type to openstack and reconcile.
    assert: The obsolete LXD secrets are removed, while the OpenStack password secret is
        created, so GARM only retains access to the selected provider's credentials.
    """
    ctx = Context(GarmConfiguratorCharm)
    secret = _make_secret()
    pk_secret = _make_private_key_secret()
    certificate_secret = _make_secret_with_value("client-certificate")
    key_secret = _make_secret_with_value("client-key")
    server_secret = _make_secret_with_value("server-certificate")
    garm_relation = _make_garm_configurator_relation()
    lxd_out = ctx.run(
        ctx.on.config_changed(),
        State(
            config=_valid_lxd_config(pk_secret, certificate_secret, key_secret, server_secret),
            secrets=[pk_secret, certificate_secret, key_secret, server_secret],
            relations=[garm_relation],
            leader=True,
        ),
    )
    lxd_labels = {secret.label for secret in lxd_out.secrets if secret.label is not None}
    assert "configurator-lxd-server-certificate" in lxd_labels

    openstack_config = _valid_config(secret, pk_secret)
    openstack_config["image"] = "runner-noble-amd64"
    out = ctx.run(
        ctx.on.config_changed(),
        dataclasses.replace(
            lxd_out,
            config=openstack_config,
            secrets=[*lxd_out.secrets, secret],
        ),
    )

    labels = {secret.label for secret in out.secrets if secret.label is not None}
    assert "configurator-lxd-client-certificate" not in labels
    assert "configurator-lxd-client-key" not in labels
    assert "configurator-lxd-server-certificate" not in labels
    assert "configurator-password" in labels


def test_removing_lxd_server_certificate_removes_its_secret():
    """
    arrange: An LXD deployment has published an optional server certificate secret.
    act: Clear lxd-server-certificate and reconcile.
    assert: The server certificate secret is removed and the relation publishes no URI, so
        GARM falls back to the system trust store without retaining the old secret.
    """
    ctx = Context(GarmConfiguratorCharm)
    pk_secret = _make_private_key_secret()
    certificate_secret = _make_secret_with_value("client-certificate")
    key_secret = _make_secret_with_value("client-key")
    server_secret = _make_secret_with_value("server-certificate")
    garm_relation = _make_garm_configurator_relation()
    with_server_out = ctx.run(
        ctx.on.config_changed(),
        State(
            config=_valid_lxd_config(pk_secret, certificate_secret, key_secret, server_secret),
            secrets=[pk_secret, certificate_secret, key_secret, server_secret],
            relations=[garm_relation],
            leader=True,
        ),
    )
    with_server_labels = {
        secret.label for secret in with_server_out.secrets if secret.label is not None
    }
    assert "configurator-lxd-server-certificate" in with_server_labels

    out = ctx.run(
        ctx.on.config_changed(),
        dataclasses.replace(
            with_server_out,
            config=_valid_lxd_config(pk_secret, certificate_secret, key_secret),
        ),
    )

    garm_out = out.get_relation(garm_relation.id)
    assert _relation_value(garm_out, "lxd_server_certificate_secret_uri") is None
    labels = {secret.label for secret in out.secrets if secret.label is not None}
    assert "configurator-lxd-server-certificate" not in labels
    assert "configurator-lxd-client-certificate" in labels
    assert "configurator-lxd-client-key" in labels


def test_lxd_provider_ignores_image_builder_relation():
    """
    arrange: An LXD config with a configured image and a connected image builder relation.
    act: Run config-changed.
    assert: The charm is ready, publishes the configured image to GARM, and does not push
        OpenStack credentials to the image builder, which LXD does not use.
    """
    ctx = Context(GarmConfiguratorCharm)
    pk_secret = _make_private_key_secret()
    certificate_secret = _make_secret_with_value("client-certificate")
    key_secret = _make_secret_with_value("client-key")
    image_relation = Relation(endpoint="image", remote_units_data={0: {"id": "legacy-uuid"}})
    garm_relation = _make_garm_configurator_relation()
    state = State(
        config=_valid_lxd_config(pk_secret, certificate_secret, key_secret),
        secrets=[pk_secret, certificate_secret, key_secret],
        relations=[image_relation, garm_relation],
        leader=True,
    )

    out = ctx.run(ctx.on.config_changed(), state)

    image_out = out.get_relation(image_relation.id)
    garm_out = out.get_relation(garm_relation.id)
    assert out.unit_status == ops.ActiveStatus("Ready")
    assert "auth_url" not in image_out.local_unit_data
    assert "password" not in image_out.local_unit_data
    assert _scaleset_value(garm_out, "image_id") == "ubuntu:24.04"


def test_lxd_provider_without_image_blocks():
    """
    arrange: An otherwise valid LXD config with no image configured.
    act: Run config-changed.
    assert: The unit blocks because LXD needs an image name or fingerprint.
    """
    ctx = Context(GarmConfiguratorCharm)
    pk_secret = _make_private_key_secret()
    certificate_secret = _make_secret_with_value("client-certificate")
    key_secret = _make_secret_with_value("client-key")
    config = _valid_lxd_config(pk_secret, certificate_secret, key_secret)
    del config["image"]
    state = State(
        config=config,
        secrets=[pk_secret, certificate_secret, key_secret],
        relations=[_make_garm_configurator_relation()],
        leader=True,
    )

    out = ctx.run(ctx.on.config_changed(), state)

    assert out.unit_status == ops.BlockedStatus("Missing image config or image builder relation")


@pytest.mark.parametrize(
    "config_mutations, expected_fragment",
    [
        pytest.param(
            {"lxd-api-url": "http://lxd.example.com:8443"},
            "lxd-api-url must be a valid https:// URL with a host and port",
            id="non-https-api-url",
        ),
        pytest.param(
            {"lxd-client-key": _MISSING_CONFIG_SENTINEL},
            "Missing required configuration: lxd-client-key",
            id="missing-client-key",
        ),
    ],
)
def test_lxd_provider_invalid_config_blocks(config_mutations, expected_fragment):
    """
    arrange: An LXD config with one invalid or missing value.
    act: Run config-changed.
    assert: The unit blocks with a message naming the offending option.
    """
    ctx = Context(GarmConfiguratorCharm)
    pk_secret = _make_private_key_secret()
    certificate_secret = _make_secret_with_value("client-certificate")
    key_secret = _make_secret_with_value("client-key")
    config = _valid_lxd_config(pk_secret, certificate_secret, key_secret)
    for key, value in config_mutations.items():
        if value is _MISSING_CONFIG_SENTINEL:
            del config[key]
        else:
            config[key] = value
    state = State(
        config=config,
        secrets=[pk_secret, certificate_secret, key_secret],
        relations=[_make_garm_configurator_relation()],
        leader=True,
    )

    out = ctx.run(ctx.on.config_changed(), state)

    assert isinstance(out.unit_status, ops.BlockedStatus)
    assert expected_fragment in out.unit_status.message


def test_lxd_provider_rejects_openstack_config():
    """
    arrange: An LXD config that also leaves an OpenStack connection option set.
    act: Run config-changed.
    assert: The unit blocks, so a mix of provider settings is never published.
    """
    ctx = Context(GarmConfiguratorCharm)
    pk_secret = _make_private_key_secret()
    certificate_secret = _make_secret_with_value("client-certificate")
    key_secret = _make_secret_with_value("client-key")
    config = _valid_lxd_config(pk_secret, certificate_secret, key_secret)
    config["openstack-auth-url"] = "https://keystone.example.com:5000/v3"
    state = State(
        config=config,
        secrets=[pk_secret, certificate_secret, key_secret],
        relations=[_make_garm_configurator_relation()],
        leader=True,
    )

    out = ctx.run(ctx.on.config_changed(), state)

    assert isinstance(out.unit_status, ops.BlockedStatus)
    assert "cannot be set when provider-type is lxd" in out.unit_status.message


def test_openstack_provider_rejects_lxd_config():
    """
    arrange: An OpenStack config that also sets the LXD API URL.
    act: Run config-changed.
    assert: The unit blocks, so a mix of provider settings is never published.
    """
    ctx = Context(GarmConfiguratorCharm)
    secret = _make_secret()
    pk_secret = _make_private_key_secret()
    config = _valid_config(secret, pk_secret)
    config["image"] = "runner-noble-amd64"
    config["lxd-api-url"] = "https://lxd.example.com:8443"
    state = State(
        config=config,
        secrets=[secret, pk_secret],
        relations=[_make_garm_configurator_relation()],
        leader=True,
    )

    out = ctx.run(ctx.on.config_changed(), state)

    assert isinstance(out.unit_status, ops.BlockedStatus)
    assert "cannot be set when provider-type is openstack" in out.unit_status.message
