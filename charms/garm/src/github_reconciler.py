#!/usr/bin/env python3
# Copyright 2026 Canonical Ltd.
# See LICENSE file for licensing details.

"""GitHub reconciler: diffs desired vs observed GARM GitHub credentials."""

import base64
import logging
from dataclasses import dataclass

from garm_api import GarmApiError, GarmAuthenticatedClient
from garm_client.models.create_github_credentials_params import CreateGithubCredentialsParams
from garm_client.models.github_app import GithubApp
from garm_client.models.github_pat import GithubPAT
from garm_client.models.update_github_credentials_params import UpdateGithubCredentialsParams

logger = logging.getLogger(__name__)

# GARM's built-in GitHub endpoint that all managed credentials attach to. Only github.com is
# supported; custom (e.g. GitHub Enterprise) endpoints are not configurable by this charm.
DEFAULT_GITHUB_ENDPOINT = "github.com"

MANAGED_CREDENTIAL_DESCRIPTION = "Managed by garm"


@dataclass
class CredentialSpec:
    """Desired state for one GARM GitHub credential."""

    name: str
    endpoint: str
    app_id: int
    installation_id: int
    private_key: str = ""
    description: str = ""


class GithubReconciler:
    """Reconciles GARM GitHub credentials against a desired spec list."""

    def __init__(self, client: GarmAuthenticatedClient) -> None:
        """Initialise the reconciler.

        Args:
            client: Authenticated GarmAuthenticatedClient instance.
        """
        self._client = client

    def reconcile(self, credentials: list[CredentialSpec]) -> None:
        """Sync GARM GitHub credentials to match the desired state.

        Credentials attach to GARM's built-in github.com endpoint. Performs the minimum
        set of CREATE / UPDATE / DELETE operations.

        Args:
            credentials: The full desired set of GitHub credentials.
        """
        self._reconcile_credentials(credentials)

    def _reconcile_credentials(self, desired: list[CredentialSpec]) -> None:
        observed = {c.name: c for c in self._client.list_credentials() if c.name}
        desired_names = {spec.name for spec in desired}

        for spec in desired:
            if spec.name not in observed:
                self._create_credential(spec)
                continue
            cred = observed[spec.name]
            if not self._is_charm_managed(cred):
                logger.warning(
                    "Skipping GitHub credential record in GARM database: name='%s'; the name is "
                    "already used by a credential this charm does not manage",
                    spec.name,
                )
                continue
            self._maybe_update_credential(cred, spec)

        for name, cred in observed.items():
            if (
                name not in desired_names
                and cred.id is not None
                and cred.description == MANAGED_CREDENTIAL_DESCRIPTION
            ):
                logger.info(
                    "Deleting orphaned GitHub credential record from GARM database: "
                    "name='%s', id=%s",
                    name,
                    cred.id,
                )
                try:
                    self._client.delete_credentials(cred.id)
                except GarmApiError as exc:
                    # GARM rejects deleting a credential still referenced by an org/repo entity.
                    # The entity reconciler removes the orphaned entity in this same pass, so the
                    # credential becomes deletable on the next reconcile — don't abort this one.
                    logger.warning(
                        "Could not delete GitHub credential record from GARM database: "
                        "name='%s' (still referenced; will retry): %s",
                        name,
                        exc,
                    )

    def _create_credential(self, spec: CredentialSpec) -> None:
        # THROWAWAY (test/garm-riscv64): a "private key" that is not PEM is a PAT, so the
        # riscv64 e2e can run without a GitHub App. Never merge.
        if "-----BEGIN" not in spec.private_key:
            logger.info("Creating PAT GitHub credential (e2e hack): name='%s'", spec.name)
            self._client.create_credentials(
                CreateGithubCredentialsParams(
                    name=spec.name,
                    endpoint=spec.endpoint,
                    auth_type="pat",
                    description=spec.description or None,
                    pat=GithubPAT(oauth2_token=spec.private_key.strip()),
                )
            )
            return
        params = CreateGithubCredentialsParams(
            name=spec.name,
            endpoint=spec.endpoint,
            auth_type="app",
            description=spec.description or None,
            app=GithubApp(
                app_id=spec.app_id,
                installation_id=spec.installation_id,
                private_key_bytes=base64.b64encode(spec.private_key.encode()).decode("utf-8"),
            ),
        )
        logger.info("Creating GitHub credential record in GARM database: name='%s'", spec.name)
        self._client.create_credentials(params)

    def _maybe_update_credential(self, observed, spec: CredentialSpec) -> None:
        # Only description is observable from the REST response; the private key and
        # app secrets are not returned by the list API, so key rotation cannot be
        # detected from REST state — that is an accepted limitation.
        if not self._credential_needs_update(observed, spec):
            logger.debug(
                "GitHub credential record is up to date in GARM database: name='%s'", spec.name
            )
            return
        if observed.id is None:
            logger.warning(
                "Cannot update GitHub credential record in GARM database: name='%s'; observed id "
                "is missing",
                spec.name,
            )
            return
        params = UpdateGithubCredentialsParams(
            description=spec.description or None,
            app=GithubApp(
                app_id=spec.app_id,
                installation_id=spec.installation_id,
                private_key_bytes=base64.b64encode(spec.private_key.encode()).decode("utf-8"),
            ),
        )
        logger.info(
            "Updating GitHub credential record in GARM database: name='%s', id=%s",
            spec.name,
            observed.id,
        )
        self._client.update_credentials(observed.id, params)

    @staticmethod
    def _is_charm_managed(cred) -> bool:
        # A credential carrying the managed marker was created by this charm; one with no
        # description is unclaimed and safe to adopt. Any other description is operator-owned,
        # so we never update or overwrite it.
        return cred.description in (MANAGED_CREDENTIAL_DESCRIPTION, None, "")

    @staticmethod
    def _credential_needs_update(observed, spec: CredentialSpec) -> bool:
        # Only diff the description when the spec sets one, so an empty description does not
        # trigger no-op updates (UpdateGithubCredentialsParams omits None fields when serialized).
        return bool(spec.description) and observed.description != spec.description
