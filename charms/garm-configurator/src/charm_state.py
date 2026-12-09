# Copyright 2026 Canonical Ltd.
# See LICENSE file for licensing details.

"""State of the GARM configurator charm."""

import ipaddress
import typing
import urllib.parse

import ops
from garm_configurator_relation import (
    LXD_PROVIDER_FIELDS,
    LXD_REQUIRED_PROVIDER_FIELDS,
    OPENSTACK_PROVIDER_FIELDS,
    OPENSTACK_REQUIRED_PROVIDER_FIELDS,
    PROVIDER_TYPE_OPENSTACK,
    PROVIDER_TYPES,
    ProviderType,
    provider_field_is_set,
)
from pydantic import (
    BaseModel,
    HttpUrl,
    TypeAdapter,
    ValidationError,
    ValidationInfo,
    field_validator,
    model_validator,
)

PROVIDER_TYPE_CONFIG_NAME = "provider-type"

OPENSTACK_AUTH_URL_CONFIG_NAME = "openstack-auth-url"
OPENSTACK_USERNAME_CONFIG_NAME = "openstack-username"
OPENSTACK_PASSWORD_CONFIG_NAME = "openstack-password"  # nosec
OPENSTACK_PROJECT_NAME_CONFIG_NAME = "openstack-project-name"
OPENSTACK_USER_DOMAIN_NAME_CONFIG_NAME = "openstack-user-domain-name"
OPENSTACK_PROJECT_DOMAIN_NAME_CONFIG_NAME = "openstack-project-domain-name"
OPENSTACK_REGION_NAME_CONFIG_NAME = "openstack-region-name"
OPENSTACK_NETWORK_CONFIG_NAME = "openstack-network"
SECURITY_GROUP_CONFIG_NAME = "security-group"

LXD_API_URL_CONFIG_NAME = "lxd-api-url"
LXD_PROJECT_NAME_CONFIG_NAME = "lxd-project-name"
LXD_SECURE_BOOT_CONFIG_NAME = "lxd-secure-boot"
LXD_CLIENT_CERTIFICATE_CONFIG_NAME = "lxd-client-certificate"  # nosec
LXD_CLIENT_KEY_CONFIG_NAME = "lxd-client-key"  # nosec
LXD_SERVER_CERTIFICATE_CONFIG_NAME = "lxd-server-certificate"

GITHUB_APP_ID_CONFIG_NAME = "github-app-id"
GITHUB_APP_INSTALLATION_ID_CONFIG_NAME = "github-app-installation-id"
GITHUB_APP_PRIVATE_KEY_CONFIG_NAME = "github-app-private-key"  # nosec

SCALESET_NAME_CONFIG_NAME = "name"
SCALESET_FLAVOR_CONFIG_NAME = "flavor"
SCALESET_OS_ARCH_CONFIG_NAME = "os-arch"
SCALESET_IMAGE_CONFIG_NAME = "image"
SCALESET_IMAGE_VISIBILITY_CONFIG_NAME = "image-visibility"
SCALESET_MIN_IDLE_RUNNER_CONFIG_NAME = "min-idle-runner"
SCALESET_MAX_RUNNER_CONFIG_NAME = "max-runner"
SCALESET_LABELS_CONFIG_NAME = "labels"
SCALESET_REPO_CONFIG_NAME = "repo"
SCALESET_ORG_CONFIG_NAME = "org"
SCALESET_RUNNER_GROUP_CONFIG_NAME = "runner-group"
SCALESET_ENABLE_SHELL_CONFIG_NAME = "enable-shell"
SCALESET_ENABLED_CONFIG_NAME = "enabled"
SCALESET_PRE_INSTALL_SCRIPTS_CONFIG_NAME = "pre-install-scripts"

DOCKERHUB_MIRROR_CONFIG_NAME = "dockerhub-mirror"
RUNNER_HTTP_PROXY_CONFIG_NAME = "runner-http-proxy"
APROXY_EXCLUDE_ADDRESSES_CONFIG_NAME = "aproxy-exclude-addresses"
APROXY_REDIRECT_PORTS_CONFIG_NAME = "aproxy-redirect-ports"
OTEL_COLLECTOR_ENDPOINT_CONFIG_NAME = "otel-collector-endpoint"
PRE_JOB_SCRIPT_CONFIG_NAME = "pre-job-script"

_HTTP_URL_ADAPTER = TypeAdapter(HttpUrl)

DEFAULT_LXD_PROJECT_NAME = "default"

# The visibilities garm-provider-openstack accepts for an image lookup.
IMAGE_VISIBILITIES = ("public", "private", "shared", "community", "all")

IMAGE_RELATION_NAME = "image"
GARM_RELATION_NAME = "garm-configurator"

# Map each relation provider field to the charm-state model field and config option it
# represents, so provider validation reuses the relation contract's field lists instead of
# keeping a second copy that could drift from what the configurator publishes.
_OPENSTACK_PROVIDER_FIELD_MAP: typing.Final[dict[str, tuple[str, str]]] = {
    "openstack_auth_url": ("auth_url", OPENSTACK_AUTH_URL_CONFIG_NAME),
    "openstack_username": ("username", OPENSTACK_USERNAME_CONFIG_NAME),
    "openstack_password": ("password", OPENSTACK_PASSWORD_CONFIG_NAME),
    "openstack_password_secret_uri": ("password", OPENSTACK_PASSWORD_CONFIG_NAME),
    "openstack_project_name": ("project_name", OPENSTACK_PROJECT_NAME_CONFIG_NAME),
    "openstack_user_domain_name": ("user_domain_name", OPENSTACK_USER_DOMAIN_NAME_CONFIG_NAME),
    "openstack_project_domain_name": (
        "project_domain_name",
        OPENSTACK_PROJECT_DOMAIN_NAME_CONFIG_NAME,
    ),
    "openstack_region_name": ("region_name", OPENSTACK_REGION_NAME_CONFIG_NAME),
    "openstack_network": ("network", OPENSTACK_NETWORK_CONFIG_NAME),
}
_LXD_PROVIDER_FIELD_MAP: typing.Final[dict[str, tuple[str, str]]] = {
    "lxd_api_url": ("lxd_api_url", LXD_API_URL_CONFIG_NAME),
    "lxd_project_name": ("lxd_project_name", LXD_PROJECT_NAME_CONFIG_NAME),
    "lxd_secure_boot": ("lxd_secure_boot", LXD_SECURE_BOOT_CONFIG_NAME),
    "lxd_client_certificate_secret_uri": (
        "lxd_client_certificate",
        LXD_CLIENT_CERTIFICATE_CONFIG_NAME,
    ),
    "lxd_client_key_secret_uri": ("lxd_client_key", LXD_CLIENT_KEY_CONFIG_NAME),
    "lxd_server_certificate_secret_uri": (
        "lxd_server_certificate",
        LXD_SERVER_CERTIFICATE_CONFIG_NAME,
    ),
}
# The relation model treats the password as optional so an older payload without it still
# loads; the charm itself cannot configure a provider without one.
_OPENSTACK_REQUIRED_CONFIG_FIELDS: typing.Final[tuple[str, ...]] = (
    *OPENSTACK_REQUIRED_PROVIDER_FIELDS,
    "openstack_password",
)


class CharmConfigInvalidError(Exception):
    """Raised when charm configuration is invalid.

    Attributes:
        msg: Explanation of the error.
    """

    def __init__(self, msg: str):
        """Initialize a new instance of the CharmConfigInvalidError exception.

        Args:
            msg: Explanation of the error.
        """
        super().__init__(msg)
        self.msg = msg


class ProviderConfig(BaseModel):
    """Provider configuration for a GARM configurator unit.

    The selected provider owns the configuration: its required fields must be set and the
    other provider's fields must stay unset, so a unit cannot mix OpenStack and LXD settings.

    Attributes:
        provider_type: Provider type, either "openstack" or "lxd".
        auth_url: OpenStack Keystone authentication URL.
        username: OpenStack username.
        password: OpenStack password (resolved from secret).
        project_name: OpenStack project name.
        user_domain_name: OpenStack user domain name.
        project_domain_name: OpenStack project domain name.
        region_name: OpenStack region name.
        network: OpenStack network name or ID.
        lxd_api_url: LXD API URL.
        lxd_project_name: LXD project to create runner instances in.
        lxd_secure_boot: Whether LXD virtual machines use secure boot.
        lxd_client_certificate: LXD client certificate (resolved from secret).
        lxd_client_key: LXD client key (resolved from secret).
        lxd_server_certificate: LXD server certificate (resolved from secret), or
            "" when the server certificate is publicly trusted.
        provider_name: GARM provider name. Defaults to the Juju unit name with "/" replaced by "-".
    """

    provider_type: ProviderType = ProviderType.OPENSTACK
    auth_url: str = ""
    username: str = ""
    password: str = ""
    project_name: str = ""
    user_domain_name: str = ""
    project_domain_name: str = ""
    region_name: str = ""
    network: str = ""
    lxd_api_url: str = ""
    lxd_project_name: str = DEFAULT_LXD_PROJECT_NAME
    lxd_secure_boot: bool = False
    lxd_client_certificate: str = ""
    lxd_client_key: str = ""
    lxd_server_certificate: str = ""
    provider_name: str

    @field_validator("provider_type", mode="before")
    @classmethod
    def _normalize_provider_type(cls, value: object) -> str:
        """Normalize and validate the configured provider type."""
        normalized = str(value or "").strip().lower()
        if not normalized:
            return PROVIDER_TYPE_OPENSTACK
        if normalized not in PROVIDER_TYPES:
            raise ValueError(
                f"{PROVIDER_TYPE_CONFIG_NAME} must be one of: {', '.join(PROVIDER_TYPES)}"
            )
        return normalized

    @field_validator(
        "auth_url",
        "username",
        "project_name",
        "user_domain_name",
        "project_domain_name",
        "region_name",
        "network",
        "lxd_api_url",
        "lxd_project_name",
        mode="before",
    )
    @classmethod
    def _normalize_optional_string(cls, value: object, info: ValidationInfo) -> str:
        """Treat an unset or whitespace-only option as an empty string."""
        normalized = str(value).strip() if value else ""
        if info.field_name == "lxd_project_name" and not normalized:
            return DEFAULT_LXD_PROJECT_NAME
        return normalized

    @field_validator("auth_url")
    @classmethod
    def _validate_openstack_auth_url(cls, value: str) -> str:
        """Require the OpenStack auth URL to be a well-formed HTTP(S) URL when set."""
        return _validate_provider_url(
            value,
            schemes=("http", "https"),
            config_name=OPENSTACK_AUTH_URL_CONFIG_NAME,
        )

    @field_validator("lxd_api_url")
    @classmethod
    def _validate_lxd_api_url(cls, value: str) -> str:
        """Require the LXD API URL to be a well-formed HTTPS URL when set."""
        return _validate_provider_url(
            value,
            schemes=("https",),
            config_name=LXD_API_URL_CONFIG_NAME,
        )

    @model_validator(mode="after")
    def _validate_provider_fields(self) -> "ProviderConfig":
        """Require the selected provider's fields and reject the other provider's fields."""
        if self.provider_type == ProviderType.LXD:
            required_fields = LXD_REQUIRED_PROVIDER_FIELDS
            required_map = _LXD_PROVIDER_FIELD_MAP
            forbidden_fields = OPENSTACK_PROVIDER_FIELDS
            forbidden_map = _OPENSTACK_PROVIDER_FIELD_MAP
        else:
            required_fields = _OPENSTACK_REQUIRED_CONFIG_FIELDS
            required_map = _OPENSTACK_PROVIDER_FIELD_MAP
            forbidden_fields = LXD_PROVIDER_FIELDS
            forbidden_map = _LXD_PROVIDER_FIELD_MAP

        missing: list[str] = []
        for field_name in required_fields:
            model_field, config_name = required_map[field_name]
            if not getattr(self, model_field):
                missing.append(config_name)
        if missing:
            raise ValueError(f"Missing required configuration: {', '.join(missing)}")

        conflicting: list[str] = []
        seen: set[str] = set()
        for field_name in forbidden_fields:
            model_field, config_name = forbidden_map[field_name]
            if model_field in seen:
                continue
            if provider_field_is_set(field_name, getattr(self, model_field)):
                conflicting.append(config_name)
                seen.add(model_field)
        if conflicting:
            raise ValueError(
                f"{', '.join(conflicting)} cannot be set when "
                f"{PROVIDER_TYPE_CONFIG_NAME} is {self.provider_type.value}"
            )
        return self

    @classmethod
    def from_charm(cls, charm: ops.CharmBase) -> "ProviderConfig":
        """Initialize the provider config from charm.

        Builds both provider field sets and lets the validators enforce that the selected
        provider is complete and does not overlap with the other provider's fields.

        Args:
            charm: The charm instance.

        Raises:
            CharmConfigInvalidError: If any configuration is missing or invalid.

        Returns:
            The parsed provider configuration.
        """
        try:
            return cls(
                provider_type=typing.cast(
                    str,
                    charm.config.get(PROVIDER_TYPE_CONFIG_NAME, PROVIDER_TYPE_OPENSTACK),
                ),
                auth_url=typing.cast(str, charm.config.get(OPENSTACK_AUTH_URL_CONFIG_NAME, "")),
                username=typing.cast(str, charm.config.get(OPENSTACK_USERNAME_CONFIG_NAME, "")),
                password=_get_secret_value(charm, OPENSTACK_PASSWORD_CONFIG_NAME, required=False),
                project_name=typing.cast(
                    str, charm.config.get(OPENSTACK_PROJECT_NAME_CONFIG_NAME, "")
                ),
                user_domain_name=typing.cast(
                    str, charm.config.get(OPENSTACK_USER_DOMAIN_NAME_CONFIG_NAME, "")
                ),
                project_domain_name=typing.cast(
                    str, charm.config.get(OPENSTACK_PROJECT_DOMAIN_NAME_CONFIG_NAME, "")
                ),
                region_name=typing.cast(
                    str, charm.config.get(OPENSTACK_REGION_NAME_CONFIG_NAME, "")
                ),
                network=typing.cast(str, charm.config.get(OPENSTACK_NETWORK_CONFIG_NAME, "")),
                lxd_api_url=typing.cast(str, charm.config.get(LXD_API_URL_CONFIG_NAME, "")),
                lxd_project_name=typing.cast(
                    str,
                    charm.config.get(LXD_PROJECT_NAME_CONFIG_NAME, DEFAULT_LXD_PROJECT_NAME),
                ),
                lxd_secure_boot=bool(charm.config.get(LXD_SECURE_BOOT_CONFIG_NAME, False)),
                lxd_client_certificate=_get_secret_value(
                    charm, LXD_CLIENT_CERTIFICATE_CONFIG_NAME, required=False
                ),
                lxd_client_key=_get_secret_value(
                    charm, LXD_CLIENT_KEY_CONFIG_NAME, required=False
                ),
                lxd_server_certificate=_get_secret_value(
                    charm, LXD_SERVER_CERTIFICATE_CONFIG_NAME, required=False
                ),
                provider_name=charm.unit.name.replace("/", "-"),
            )
        except ValidationError as exc:
            raise CharmConfigInvalidError(_validation_error_message(exc)) from exc


def _validate_provider_url(value: str, *, schemes: tuple[str, ...], config_name: str) -> str:
    """Require a set provider URL to be well-formed with a valid host and port.

    Args:
        value: The configured URL.
        schemes: The URL schemes the provider accepts.
        config_name: The config option name, for the error message.

    Raises:
        ValueError: If the URL is malformed, uses another scheme, or has no host.

    Returns:
        The stripped URL.
    """
    value = value.strip()
    if not value:
        return value
    allowed = " or ".join(f"{scheme}://" for scheme in schemes)
    message = f"{config_name} must be a valid {allowed} URL with a host and port"
    try:
        parsed = urllib.parse.urlparse(value)
        port = parsed.port
        hostname = parsed.hostname
    except ValueError as exc:
        raise ValueError(message) from exc
    if parsed.scheme not in schemes or not hostname:
        raise ValueError(message)
    if port is not None and not 1 <= port <= 65535:
        raise ValueError(message)
    return value


def _validation_error_message(exc: ValidationError) -> str:
    """Return a concise message for a pydantic validation error.

    Args:
        exc: The validation error.

    Returns:
        The error messages joined into one line, without pydantic's "Value error, " prefix.
    """
    messages = []
    for error in exc.errors():
        message = str(error["msg"])
        message = message.removeprefix("Value error, ")
        messages.append(message)
    return "; ".join(messages)


def _get_secret_value(charm: ops.CharmBase, config_name: str, *, required: bool = True) -> str:
    """Resolve an operator-supplied secret config value.

    Args:
        charm: The charm instance.
        config_name: The secret config option name.
        required: Whether a missing option is an error.

    Raises:
        CharmConfigInvalidError: If a required option is missing, or the secret is
            missing or has no "value" key.

    Returns:
        The secret's "value" content, or "" when the option is unset and optional.
    """
    secret_id = charm.config.get(config_name)
    if not secret_id:
        if required:
            raise CharmConfigInvalidError(f"Missing required configuration: {config_name}")
        return ""
    try:
        secret = charm.model.get_secret(id=str(secret_id))
        return secret.get_content(refresh=True)["value"]
    except (ops.SecretNotFoundError, KeyError) as e:
        raise CharmConfigInvalidError(
            f"{config_name} secret is invalid or missing 'value' key"
        ) from e


class GithubAppConfig(BaseModel):
    """GitHub App configuration.

    Attributes:
        app_id: GitHub App ID (numeric).
        installation_id: GitHub App installation ID.
        private_key: GitHub App private key (resolved from secret).
    """

    app_id: int
    installation_id: int
    private_key: str

    @classmethod
    def from_charm(cls, charm: ops.CharmBase) -> "GithubAppConfig":
        """Initialize the GitHub App config from charm.

        Args:
            charm: The charm instance.

        Raises:
            CharmConfigInvalidError: If any configuration is missing or invalid.

        Returns:
            The parsed GitHub App configuration.
        """
        app_id = charm.config.get(GITHUB_APP_ID_CONFIG_NAME)
        if app_id is None:
            raise CharmConfigInvalidError(
                f"Missing required configuration: {GITHUB_APP_ID_CONFIG_NAME}"
            )

        installation_id = charm.config.get(GITHUB_APP_INSTALLATION_ID_CONFIG_NAME)
        if installation_id is None:
            raise CharmConfigInvalidError(
                f"Missing required configuration: {GITHUB_APP_INSTALLATION_ID_CONFIG_NAME}"
            )

        private_key_secret_id = charm.config.get(GITHUB_APP_PRIVATE_KEY_CONFIG_NAME)
        if not private_key_secret_id:
            raise CharmConfigInvalidError(
                f"Missing required configuration: {GITHUB_APP_PRIVATE_KEY_CONFIG_NAME}"
            )
        try:
            secret = charm.model.get_secret(id=str(private_key_secret_id))
            private_key = secret.get_content(refresh=True)["value"]
        except (ops.SecretNotFoundError, KeyError) as e:
            raise CharmConfigInvalidError(
                f"{GITHUB_APP_PRIVATE_KEY_CONFIG_NAME} secret is invalid or missing 'value' key"
            ) from e

        return cls(
            app_id=int(app_id),
            installation_id=int(installation_id),
            private_key=private_key,
        )


class ScalesetConfig(BaseModel):
    """Scaleset configuration.

    Attributes:
        name: The name of the scaleset.
        flavor: The resource flavor for runners.
        os_arch: The CPU architecture for runners.
        min_idle_runner: Minimum number of idle runners.
        max_runner: Maximum number of runners.
        labels: Comma-separated list of labels for runners.
        repo: Repository to register runners to.
        org: Organization to register runners to.
        runner_group: Runner group for org registration.
        enable_shell: Whether GARM's remote shell is enabled on the scaleset.
        enabled: Whether the scaleset is enabled. When False, the garm charm disables the
            scaleset in GARM, so GitHub Actions stops routing new jobs to it.
        pre_install_scripts: Script name to bash script pairs for pre-installation.
        image_visibility: Glance visibility the provider searches when resolving an image name.
        security_group: OpenStack security group name or ID to attach to runners.
    """

    name: str
    flavor: str
    os_arch: str
    min_idle_runner: int
    max_runner: int
    labels: str = ""
    repo: str | None = None
    org: str | None = None
    runner_group: str = "Default"
    enable_shell: bool = False
    enabled: bool = True
    pre_install_scripts: str | None = None
    image_visibility: str | None = None
    security_group: str = ""

    @classmethod
    def from_charm(cls, charm: ops.CharmBase) -> "ScalesetConfig":
        """Initialize the scaleset config from charm.

        Args:
            charm: The charm instance.

        Raises:
            CharmConfigInvalidError: If any configuration is missing or invalid.

        Returns:
            The parsed scaleset configuration.
        """
        required_string_configs = (
            SCALESET_NAME_CONFIG_NAME,
            SCALESET_FLAVOR_CONFIG_NAME,
            SCALESET_OS_ARCH_CONFIG_NAME,
        )
        for key in required_string_configs:
            value = charm.config.get(key)
            if not value or not str(value).strip():
                raise CharmConfigInvalidError(f"Missing required configuration: {key}")

        min_idle_runner = int(charm.config.get(SCALESET_MIN_IDLE_RUNNER_CONFIG_NAME, 0))
        if min_idle_runner < 0:
            raise CharmConfigInvalidError(
                f"{SCALESET_MIN_IDLE_RUNNER_CONFIG_NAME} must be non-negative"
            )

        max_runner = int(charm.config.get(SCALESET_MAX_RUNNER_CONFIG_NAME, 0))
        if max_runner <= 0:
            raise CharmConfigInvalidError(
                f"{SCALESET_MAX_RUNNER_CONFIG_NAME} must be greater than 0"
            )
        if max_runner < min_idle_runner:
            raise CharmConfigInvalidError(
                f"{SCALESET_MAX_RUNNER_CONFIG_NAME} must be greater than or equal to "
                f"{SCALESET_MIN_IDLE_RUNNER_CONFIG_NAME}"
            )

        repo = _get_optional_string_config(charm, SCALESET_REPO_CONFIG_NAME)
        org = _get_optional_string_config(charm, SCALESET_ORG_CONFIG_NAME)
        runner_group = str(charm.config.get(SCALESET_RUNNER_GROUP_CONFIG_NAME, "Default")).strip()

        if repo and org:
            raise CharmConfigInvalidError(
                f"{SCALESET_REPO_CONFIG_NAME} and {SCALESET_ORG_CONFIG_NAME} "
                f"are mutually exclusive"
            )
        if not repo and not org:
            raise CharmConfigInvalidError(
                f"At least one of {SCALESET_REPO_CONFIG_NAME} or "
                f"{SCALESET_ORG_CONFIG_NAME} must be provided"
            )

        labels = charm.config.get(SCALESET_LABELS_CONFIG_NAME)
        labels = str(labels).strip() if labels else ""
        pre_install_scripts = charm.config.get(SCALESET_PRE_INSTALL_SCRIPTS_CONFIG_NAME)
        pre_install_scripts = str(pre_install_scripts) if pre_install_scripts else None
        image_visibility = _get_optional_string_config(
            charm, SCALESET_IMAGE_VISIBILITY_CONFIG_NAME
        )
        if image_visibility is not None and image_visibility not in IMAGE_VISIBILITIES:
            raise CharmConfigInvalidError(
                f"{SCALESET_IMAGE_VISIBILITY_CONFIG_NAME} must be one of: "
                f"{', '.join(IMAGE_VISIBILITIES)}"
            )
        return cls(
            name=str(charm.config.get(SCALESET_NAME_CONFIG_NAME)).strip(),
            flavor=str(charm.config.get(SCALESET_FLAVOR_CONFIG_NAME)).strip(),
            os_arch=str(charm.config.get(SCALESET_OS_ARCH_CONFIG_NAME)).strip(),
            min_idle_runner=min_idle_runner,
            max_runner=max_runner,
            labels=labels,
            repo=repo,
            org=org,
            runner_group=runner_group,
            enable_shell=bool(charm.config.get(SCALESET_ENABLE_SHELL_CONFIG_NAME, False)),
            enabled=bool(charm.config.get(SCALESET_ENABLED_CONFIG_NAME, True)),
            pre_install_scripts=pre_install_scripts,
            image_visibility=image_visibility,
            security_group=str(charm.config.get(SECURITY_GROUP_CONFIG_NAME, "")).strip(),
        )


def _get_optional_string_config(charm: ops.CharmBase, key: str) -> str | None:
    """Return a stripped optional string configuration value."""
    value = charm.config.get(key)
    return (str(value).strip() if value else "") or None


def _ipv4_exclude_token_error(token: str) -> str | None:
    """Return the validation error category for an aproxy exclusion token."""
    endpoints = token.split("-")
    if len(endpoints) == 1:
        try:
            network = ipaddress.ip_network(token, strict=False)
        except ValueError:
            return "invalid"
        return None if network.version == 4 else "ipv4"
    if len(endpoints) != 2:
        return "invalid"
    try:
        start, end = (ipaddress.ip_address(endpoint) for endpoint in endpoints)
    except ValueError:
        return "invalid"
    if start.version != 4 or end.version != 4:
        return "ipv4"
    return None if int(start) <= int(end) else "range"


class RunnerConfig(BaseModel):
    """Optional runner-level configuration forwarded to the GARM scaleset.

    Attributes:
        dockerhub_mirror: Optional Docker registry mirror URL.
        runner_http_proxy: HTTP proxy address for aproxy to forward to.
        aproxy_exclude_addresses: Comma-separated IPv4 addresses, CIDRs, or ranges excluded from aproxy forwarding.
        aproxy_redirect_ports: Comma-separated ports or N-M ranges forwarded to aproxy.
        otel_collector_endpoint: OTEL exporter address for the otel-collector.
        pre_job_script: Bash snippet appended to the runner pre-job script.
    """

    dockerhub_mirror: str | None = None
    runner_http_proxy: str | None = None
    aproxy_exclude_addresses: str | None = None
    aproxy_redirect_ports: str | None = None
    otel_collector_endpoint: str | None = None
    pre_job_script: str | None = None

    @model_validator(mode="before")
    @classmethod
    def _strip_to_none(cls, data: object) -> object:
        """Strip whitespace and treat empty/whitespace-only values as unset."""
        if not isinstance(data, dict):
            return data
        return {
            key: (str(value).strip() or None) if value is not None else None
            for key, value in data.items()
        }

    @field_validator("dockerhub_mirror", "runner_http_proxy", "otel_collector_endpoint")
    @classmethod
    def _validate_http_url(cls, value: str | None, info: ValidationInfo) -> str | None:
        """Require a set option to be a well-formed http(s) URL."""
        if value is None:
            return None
        # Field names are the snake_case form of the kebab-case config option.
        msg = f"{(info.field_name or '').replace('_', '-')} must be a valid http(s) URL"
        # Reject whitespace: the value is rendered into scripts and env files,
        # where a newline could inject extra lines.
        if any(char.isspace() for char in value):
            raise ValueError(msg)
        try:
            parsed = _HTTP_URL_ADAPTER.validate_python(value)
        except ValidationError as exc:
            raise ValueError(msg) from exc
        if parsed.port == 0:
            raise ValueError(msg)
        return value

    @field_validator("aproxy_exclude_addresses")
    @classmethod
    def _validate_ipv4_list(cls, value: str | None) -> str | None:
        """Require comma-separated IPv4 addresses, CIDRs, or address ranges."""
        if value is None:
            return None
        tokens = [token.strip() for token in value.split(",")]
        for token in tokens:
            error = _ipv4_exclude_token_error(token)
            if error:
                messages = {
                    "ipv4": (
                        f"{APROXY_EXCLUDE_ADDRESSES_CONFIG_NAME} only supports IPv4 addresses, "
                        f"CIDRs, or ranges (the aproxy nft ruleset is IPv4-only); got: {token!r}"
                    ),
                    "range": (
                        f"{APROXY_EXCLUDE_ADDRESSES_CONFIG_NAME} must use ascending address "
                        f"ranges; got: {token!r}"
                    ),
                    "invalid": (
                        f"{APROXY_EXCLUDE_ADDRESSES_CONFIG_NAME} must be a comma-separated list "
                        f"of IPv4 addresses, CIDRs, or ranges; got invalid token: {token!r}"
                    ),
                }
                raise ValueError(messages[error])
        return ",".join(tokens)

    @field_validator("aproxy_redirect_ports")
    @classmethod
    def _validate_port_list(cls, value: str | None) -> str | None:
        """Require a comma-separated list of ports or N-M ranges in 1..65535."""
        if value is None:
            return None
        msg = (
            f"{APROXY_REDIRECT_PORTS_CONFIG_NAME} must be a comma-separated list of "
            "ports or N-M ranges in 1..65535"
        )
        tokens = [token.strip() for token in value.split(",")]
        for token in tokens:
            bounds = token.split("-")
            if len(bounds) > 2:
                raise ValueError(msg)
            try:
                ports = [int(part) for part in bounds]
            except ValueError as exc:
                raise ValueError(msg) from exc
            if not all(1 <= port <= 65535 for port in ports) or ports != sorted(ports):
                raise ValueError(msg)
        return ",".join(tokens)

    @model_validator(mode="after")
    def _aproxy_requires_proxy(self) -> "RunnerConfig":
        """The aproxy options only take effect alongside a proxy.

        The runner template renders the aproxy block solely when runner-http-proxy
        is set, so reject these options on their own rather than letting them no-op.
        """
        if (self.aproxy_exclude_addresses or self.aproxy_redirect_ports) and (
            not self.runner_http_proxy
        ):
            raise ValueError(
                f"{APROXY_EXCLUDE_ADDRESSES_CONFIG_NAME} and {APROXY_REDIRECT_PORTS_CONFIG_NAME} "
                f"require {RUNNER_HTTP_PROXY_CONFIG_NAME} to be set"
            )
        return self

    @classmethod
    def from_charm(cls, charm: ops.CharmBase) -> "RunnerConfig":
        """Build and validate the runner config from charm configuration.

        All options are optional; unset, empty, or whitespace-only values become None.

        Args:
            charm: The charm instance.

        Raises:
            CharmConfigInvalidError: If a set option fails validation.

        Returns:
            The parsed runner configuration.
        """

        def config_str(name: str) -> str | None:
            """Return a string config value, or None when unset."""
            value = charm.config.get(name)
            return None if value is None else str(value)

        try:
            return cls(
                dockerhub_mirror=config_str(DOCKERHUB_MIRROR_CONFIG_NAME),
                runner_http_proxy=config_str(RUNNER_HTTP_PROXY_CONFIG_NAME),
                aproxy_exclude_addresses=config_str(APROXY_EXCLUDE_ADDRESSES_CONFIG_NAME),
                aproxy_redirect_ports=config_str(APROXY_REDIRECT_PORTS_CONFIG_NAME),
                otel_collector_endpoint=config_str(OTEL_COLLECTOR_ENDPOINT_CONFIG_NAME),
                pre_job_script=config_str(PRE_JOB_SCRIPT_CONFIG_NAME),
            )
        except ValidationError as exc:
            raise CharmConfigInvalidError(str(exc)) from exc


class CharmState:
    """The charm state.

    Attributes:
        provider_config: Provider configuration.
        github_app_config: GitHub App configuration.
        scaleset_config: Scaleset configuration.
        runner_config: Optional runner-level configuration.
        image_relation: The image builder relation, when connected and applicable.
        image_configuration: The configured image name or ID, if any.
    """

    def __init__(
        self,
        *,
        provider_config: ProviderConfig,
        github_app_config: GithubAppConfig,
        scaleset_config: ScalesetConfig,
        runner_config: RunnerConfig,
        image_relation: ops.Relation | None,
        image_configuration: str | None,
    ) -> None:
        """Initialize the charm state.

        Args:
            provider_config: The provider configuration.
            github_app_config: The GitHub App configuration.
            scaleset_config: The scaleset configuration.
            runner_config: The optional runner configuration.
            image_relation: The image builder relation, when connected and applicable.
            image_configuration: The configured image name or ID, if any.
        """
        self.provider_config = provider_config
        self.github_app_config = github_app_config
        self.scaleset_config = scaleset_config
        self.runner_config = runner_config
        self.image_relation = image_relation
        self.image_configuration = image_configuration

    @property
    def image(self) -> str | None:
        """Return the configured image, or the image published by the builder."""
        return self.image_configuration or _get_image_id_from_relation(self.image_relation)

    @property
    def image_overrides_builder(self) -> bool:
        """Return whether a configured image takes precedence over the builder."""
        return bool(self.image_configuration and self.image_relation)

    @classmethod
    def from_charm(cls, charm: ops.CharmBase) -> "CharmState":
        """Initialize the state from charm.

        Args:
            charm: The charm instance.

        Raises:
            CharmConfigInvalidError: If an invalid configuration was set.

        Returns:
            Current state of the charm.
        """
        provider_config = ProviderConfig.from_charm(charm)
        github_app_config = GithubAppConfig.from_charm(charm)
        scaleset_config = ScalesetConfig.from_charm(charm)
        runner_config = RunnerConfig.from_charm(charm)
        if provider_config.provider_type == ProviderType.LXD:
            # LXD pulls images from configured remotes, not the Glance image builder.
            image_relation = None
        else:
            image_relation = charm.model.get_relation(IMAGE_RELATION_NAME)
        image_configuration = _get_optional_string_config(charm, SCALESET_IMAGE_CONFIG_NAME)
        return cls(
            provider_config=provider_config,
            github_app_config=github_app_config,
            scaleset_config=scaleset_config,
            runner_config=runner_config,
            image_relation=image_relation,
            image_configuration=image_configuration,
        )


def _get_image_id_from_relation(relation: ops.Relation | None) -> str | None:
    """Return the OpenStack image UUID from the image builder relation, if available.

    Args:
        relation: The image builder relation, when connected.

    Returns:
        The related image UUID, or None if the relation has not published one.
    """
    if relation is None:
        return None
    for unit in relation.units:
        image_id = relation.data[unit].get("id")
        if image_id:
            return image_id
    return None
