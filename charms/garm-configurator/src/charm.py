#!/usr/bin/env python3
# Copyright 2026 Canonical Ltd.
# See LICENSE file for licensing details.

"""Charm entrypoint for the GARM configurator charm."""

import json
import logging
import typing

import ops
from garm_configurator_relation import ProviderConfig as RelationProviderConfig
from garm_configurator_relation import ScalesetConfig as RelationScalesetConfig

from charm_state import (
    GARM_RELATION_NAME,
    IMAGE_RELATION_NAME,
    CharmConfigInvalidError,
    CharmState,
    ProviderType,
)

logger = logging.getLogger(__name__)

GITHUB_KEY_SECRET_LABEL: typing.Final[str] = "configurator-github-key"
OPENSTACK_PASSWORD_SECRET_LABEL: typing.Final[str] = "configurator-password"
LXD_CLIENT_CERTIFICATE_SECRET_LABEL: typing.Final[str] = "configurator-lxd-client-certificate"
LXD_CLIENT_KEY_SECRET_LABEL: typing.Final[str] = "configurator-lxd-client-key"
LXD_SERVER_CERTIFICATE_SECRET_LABEL: typing.Final[str] = "configurator-lxd-server-certificate"
_PROVIDER_SECRET_LABELS: typing.Final[frozenset[str]] = frozenset(
    {
        GITHUB_KEY_SECRET_LABEL,
        OPENSTACK_PASSWORD_SECRET_LABEL,
        LXD_CLIENT_CERTIFICATE_SECRET_LABEL,
        LXD_CLIENT_KEY_SECRET_LABEL,
        LXD_SERVER_CERTIFICATE_SECRET_LABEL,
    }
)
_IMAGE_RELATION_CREDENTIAL_FIELDS: typing.Final[tuple[str, ...]] = (
    "auth_url",
    "password",
    "project_domain_name",
    "project_name",
    "user_domain_name",
    "username",
)


class GarmConfiguratorCharm(ops.CharmBase):
    """GARM configurator charm."""

    def __init__(self, *args: typing.Any) -> None:
        """Initialize the instance.

        Args:
            args: passthrough to CharmBase.
        """
        super().__init__(*args)
        for event in [
            self.on.config_changed,
            self.on.secret_changed,
            self.on[GARM_RELATION_NAME].relation_joined,
            self.on[GARM_RELATION_NAME].relation_changed,
            self.on[IMAGE_RELATION_NAME].relation_joined,
            self.on[IMAGE_RELATION_NAME].relation_changed,
            self.on[IMAGE_RELATION_NAME].relation_broken,
        ]:
            self.framework.observe(event, self._reconcile)

    def _reconcile(self, event: ops.EventBase) -> None:
        """Handle all charm events by reconciling configuration and relation data.

        Blocks non-leader units, because only the leader may create the credential secrets and
        publish the complete payload. On the leader, reads the current charm state, forwards
        OpenStack credentials to the image-builder relation, publishes scaleset configuration
        (and secrets when the image reference is available) to all garm-configurator relations,
        then sets unit status to reflect readiness.

        Args:
            event: The triggering event.
        """
        if not self.unit.is_leader():
            self.unit.status = ops.BlockedStatus("Only the leader unit publishes relation data")
            return

        try:
            state = CharmState.from_charm(self)
        except CharmConfigInvalidError as e:
            # Juju shows only the first line of a status message, so log the full
            # detail (a pydantic error may span several lines) for debug-log.
            logger.warning("Invalid charm config:\n%s", e.msg)
            self.unit.status = ops.BlockedStatus(e.msg)
            return

        self._update_image_relation(state)
        self._configure_garm_relation(state)

        # Surface the requested disabled state in the unit status: an operator
        # should see it in `juju status` without reading the config, and the
        # note describes the published intent, not an acknowledgement by garm.
        disabled_note = (
            "; scaleset disabled (zero capacity)" if not state.scaleset_config.enabled else ""
        )

        if state.image_overrides_builder:
            self.unit.status = ops.ActiveStatus(
                "Ready; configured image overrides image builder" + disabled_note
            )
        elif state.image is not None:
            self.unit.status = ops.ActiveStatus("Ready" + disabled_note)
        elif state.image_relation is None:
            self.unit.status = ops.BlockedStatus("Missing image config or image builder relation")
        else:
            self.unit.status = ops.WaitingStatus("Waiting for image UUID from image builder")

    def _update_image_relation(self, state: CharmState) -> None:
        """Push OpenStack provider credentials to the image-builder relation.

        Does nothing if the image-builder relation is not yet joined. For the LXD provider,
        clears any credentials a previous OpenStack configuration published, so the image
        builder does not keep the old plaintext password and connection details.

        Args:
            state: Current resolved charm state.
        """
        relation = self.model.get_relation(IMAGE_RELATION_NAME)
        if relation is None:
            return
        if state.provider_config.provider_type == ProviderType.LXD:
            relation.data[self.unit].update(dict.fromkeys(_IMAGE_RELATION_CREDENTIAL_FIELDS, ""))
            return
        relation.data[self.unit].update(
            {
                "auth_url": state.provider_config.auth_url,
                "password": state.provider_config.password,
                "project_domain_name": state.provider_config.project_domain_name,
                "project_name": state.provider_config.project_name,
                "user_domain_name": state.provider_config.user_domain_name,
                "username": state.provider_config.username,
            }
        )

    def _ensure_relation_secret(
        self,
        relation: ops.Relation,
        secret_name: str,
        value: str,
    ) -> ops.Secret:
        """Ensure a Juju secret exists for the given value and grant it to the related app.

        Creates a new secret if none exists on this unit for ``secret_name``,
        updates its content if it exists, and grants read access to the
        related application so it can retrieve the secret via its URI.
        Callers run only on the leader, which is the only unit allowed to
        create secrets.

        Args:
            relation: The garm-configurator relation.
            secret_name: A per-unit name for the secret (used as Juju label).
            value: The secret value to store.

        Returns:
            The (possibly newly-created) Juju Secret object.
        """
        try:
            secret = self.model.get_secret(label=secret_name)
            secret.set_content({"value": value})
        except ops.SecretNotFoundError:
            secret = self.app.add_secret({"value": value}, label=secret_name)

        secret.grant(relation)

        return secret

    def _configure_garm_relation(self, state: CharmState) -> None:
        """Publish the complete configurator payload to the garm-configurator relation.

        Saves ``ScalesetConfig`` for the scaleset and runner fields (with ``encoder=str``, which
        preserves their raw-string wire form) and, on the leader, ``RelationProviderConfig`` for
        the provider and GitHub App credentials (JSON-encoded). ``Relation.save`` persists every
        model field, so an unset optional field is still published, as an empty string or
        JSON null; consumers treat both as "unset". The ``image_id`` field carries
        either an OpenStack image name or ID, or the LXD image alias or fingerprint.

        When this unit holds leadership, also provisions the Juju secrets GARM needs (the
        OpenStack password or the LXD client certificate and key, plus the GitHub App private
        key) and writes their secret URIs alongside the credential fields. This method only runs
        on the leader, because ``_reconcile`` blocks non-leader units: they cannot create the
        secrets.

        Does nothing when no garm-configurator relation is joined yet. Status reporting is
        handled by the caller (_reconcile).

        Args:
            state: Current resolved charm state.
        """
        garm_relation = self.model.get_relation(GARM_RELATION_NAME)
        if garm_relation is None:
            return

        pre_install = state.scaleset_config.pre_install_scripts
        rc = state.runner_config
        garm_relation.save(
            RelationScalesetConfig(
                name=state.scaleset_config.name,
                provider_name=state.provider_config.provider_name,
                image_id=state.image or "",
                image_visibility=state.scaleset_config.image_visibility or "",
                security_group=state.scaleset_config.security_group,
                flavor=state.scaleset_config.flavor,
                os_arch=state.scaleset_config.os_arch,
                min_idle_runner=str(state.scaleset_config.min_idle_runner),
                max_runner=str(state.scaleset_config.max_runner),
                labels=state.scaleset_config.labels,
                runner_group=state.scaleset_config.runner_group,
                enable_shell=str(state.scaleset_config.enable_shell).lower(),
                enabled=str(state.scaleset_config.enabled).lower(),
                pre_install_scripts=(
                    json.dumps({"pre_install.sh": pre_install}) if pre_install else ""
                ),
                org=state.scaleset_config.org or "",
                repo=state.scaleset_config.repo or "",
                dockerhub_mirror=rc.dockerhub_mirror or "",
                runner_http_proxy=rc.runner_http_proxy or "",
                aproxy_exclude_addresses=rc.aproxy_exclude_addresses or "",
                aproxy_redirect_ports=rc.aproxy_redirect_ports or "",
                otel_collector_endpoint=rc.otel_collector_endpoint or "",
                pre_job_script=rc.pre_job_script or "",
            ),
            self.unit,
            encoder=str,
        )

        self._publish_provider_credentials(garm_relation, state)

    def _publish_provider_credentials(self, relation: ops.Relation, state: CharmState) -> None:
        """Publish the provider payload and GitHub credentials to GARM.

        Builds the provider-specific part of the relation payload, provisions the
        Juju secrets GARM needs to read the credentials, and removes any secret left
        over from the previously configured provider.

        Args:
            relation: The garm-configurator relation.
            state: Current resolved charm state.
        """
        github_key_secret = self._ensure_relation_secret(
            relation,
            GITHUB_KEY_SECRET_LABEL,
            state.github_app_config.private_key,
        )

        if state.provider_config.provider_type == ProviderType.LXD:
            provider_config = self._lxd_relation_provider_config(relation, state)
        else:
            provider_config = self._openstack_relation_provider_config(relation, state)

        provider_config.github_app_id = state.github_app_config.app_id
        provider_config.github_installation_id = state.github_app_config.installation_id
        provider_config.github_private_key_secret_uri = str(github_key_secret.id)
        relation.save(provider_config, self.unit)
        self._prune_obsolete_provider_secrets(relation, state)

    def _openstack_relation_provider_config(
        self, relation: ops.Relation, state: CharmState
    ) -> RelationProviderConfig:
        """Build the OpenStack provider payload, provisioning its password secret.

        Args:
            relation: The garm-configurator relation.
            state: Current resolved charm state.

        Returns:
            The provider payload.
        """
        password_secret = self._ensure_relation_secret(
            relation,
            OPENSTACK_PASSWORD_SECRET_LABEL,
            state.provider_config.password,
        )
        return RelationProviderConfig(
            provider_type=state.provider_config.provider_type.value,
            openstack_auth_url=state.provider_config.auth_url,
            openstack_username=state.provider_config.username,
            openstack_password_secret_uri=str(password_secret.id),
            openstack_project_name=state.provider_config.project_name,
            openstack_user_domain_name=state.provider_config.user_domain_name,
            openstack_project_domain_name=state.provider_config.project_domain_name,
            openstack_region_name=state.provider_config.region_name,
            openstack_network=state.provider_config.network,
        )

    def _lxd_relation_provider_config(
        self, relation: ops.Relation, state: CharmState
    ) -> RelationProviderConfig:
        """Build the LXD provider payload, provisioning its certificate secrets.

        The server certificate is optional: when unset, GARM falls back to the
        system trust store for a server certificate signed by a public CA.

        Args:
            relation: The garm-configurator relation.
            state: Current resolved charm state.

        Returns:
            The provider payload.
        """
        client_certificate_secret = self._ensure_relation_secret(
            relation,
            LXD_CLIENT_CERTIFICATE_SECRET_LABEL,
            state.provider_config.lxd_client_certificate,
        )
        client_key_secret = self._ensure_relation_secret(
            relation,
            LXD_CLIENT_KEY_SECRET_LABEL,
            state.provider_config.lxd_client_key,
        )

        server_certificate_secret = None
        if state.provider_config.lxd_server_certificate:
            server_certificate_secret = self._ensure_relation_secret(
                relation,
                LXD_SERVER_CERTIFICATE_SECRET_LABEL,
                state.provider_config.lxd_server_certificate,
            )

        return RelationProviderConfig(
            provider_type=state.provider_config.provider_type.value,
            lxd_api_url=state.provider_config.lxd_api_url,
            lxd_project_name=state.provider_config.lxd_project_name,
            lxd_secure_boot=state.provider_config.lxd_secure_boot,
            lxd_client_certificate_secret_uri=str(client_certificate_secret.id),
            lxd_client_key_secret_uri=str(client_key_secret.id),
            lxd_server_certificate_secret_uri=(
                str(server_certificate_secret.id) if server_certificate_secret else None
            ),
        )

    def _prune_obsolete_provider_secrets(self, relation: ops.Relation, state: CharmState) -> None:
        """Remove secrets that belonged to a provider this unit no longer configures.

        GARM records the provider configuration it was started with, including the resolved
        credentials, so removing the configurator's copy does not strand an active runner
        drain. The GitHub App key is shared by both providers and is always retained.

        Args:
            relation: The garm-configurator relation the secrets were granted to.
            state: Current resolved charm state.
        """
        active_labels = self._active_provider_secret_labels(state)
        for label in _PROVIDER_SECRET_LABELS - active_labels:
            try:
                secret = self.model.get_secret(label=label)
            except ops.SecretNotFoundError:
                continue
            secret.revoke(relation)
            secret.remove_all_revisions()

    def _active_provider_secret_labels(self, state: CharmState) -> set[str]:
        """Return the labels of the secrets the current provider configuration uses.

        Args:
            state: Current resolved charm state.

        Returns:
            The labels of the secrets to keep.
        """
        labels = {GITHUB_KEY_SECRET_LABEL}
        if state.provider_config.provider_type == ProviderType.LXD:
            labels |= {LXD_CLIENT_CERTIFICATE_SECRET_LABEL, LXD_CLIENT_KEY_SECRET_LABEL}
            if state.provider_config.lxd_server_certificate:
                labels.add(LXD_SERVER_CERTIFICATE_SECRET_LABEL)
        else:
            labels.add(OPENSTACK_PASSWORD_SECRET_LABEL)
        return labels


if __name__ == "__main__":
    ops.main(GarmConfiguratorCharm)
