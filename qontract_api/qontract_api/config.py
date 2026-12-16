"""Configuration management using Pydantic Settings."""

from typing import Any

from pydantic import BaseModel, Field, field_validator
from pydantic_settings import (
    BaseSettings,
    JsonConfigSettingsSource,
    PydanticBaseSettingsSource,
    SettingsConfigDict,
    YamlConfigSettingsSource,
)
from qontract_utils.managed_sso_client import DEFAULT_OUTPUT_VAULT_PATH_PREFIX


class Secret(BaseModel):
    """Secret reference configuration."""

    path: str = Field(
        ...,
        description="Path to the secret",
    )
    field: str | None = Field(
        default=None,
        description="Field within the secret",
    )
    version: int | None = Field(
        default=None,
        description="Version of the secret (if applicable)",
    )


class OPASettings(BaseModel):
    """OPA sidecar authorization configuration."""

    enabled: bool = Field(
        default=True,
        description="Enable OPA authorization. Set to False for local development without OPA sidecar.",
    )
    host: str = Field(
        default="http://localhost:8181",
        description="OPA sidecar host URL",
    )
    package_name: str = Field(
        default="authz",
        description="OPA policy package name",
    )
    timeout: int = Field(
        default=5,
        description="OPA HTTP request timeout in seconds",
    )
    skip_endpoints: list[str] = Field(
        default_factory=lambda: [
            r"^/health/.*",
            r"^/docs.*",
            r"^/metrics$",
            r"^/$",
        ],
        description="Regex patterns for endpoints to skip OPA authorization",
    )


def _default_slack_api_method_configs() -> dict[str, dict[str, Any]]:
    return {
        "users.list": {"limit": 1000},
        # Public channels plus private channels this bot token is a member
        # of. Private channels the bot is not a member of remain invisible
        # -- there is no API to enumerate those. All callers of
        # create_slack_workspace_client() currently share the same bot
        # token, which already carries groups:read. A tenant that supplies
        # its own token for /external/slack/chat in the future is
        # responsible for provisioning that token with the scopes this
        # default requires.
        "conversations.list": {
            "limit": 1000,
            "types": "public_channel,private_channel",
        },
    }


class SlackSettings(BaseModel):
    """Slack API and integration configuration."""

    # Slack API Client Configuration
    api_url: str = Field(
        # use "https://slack-gov.com/api/" for Gov Slack workspaces
        default="https://slack.com/api/",
        description="Slack API base URL",
    )
    api_timeout: int = Field(
        default=30,
        description="Slack API timeout in seconds",
    )
    api_max_retries: int = Field(
        default=100,
        description="Slack API max retries for failed requests including rate limiting",
    )
    api_method_configs: dict[str, dict[str, Any]] = Field(
        default_factory=_default_slack_api_method_configs,
        description="Slack API method-specific configurations",
    )

    # Cache TTLs (seconds)
    usergroup_cache_ttl: int = Field(
        default=60 * 60,
        description="Slack usergroup cache TTL in seconds (one hour)",
    )
    users_cache_ttl: int = Field(
        default=60 * 60 * 12,
        description="Slack users list TTL in seconds (12 hours)",
    )
    channels_cache_ttl: int = Field(
        default=60 * 60 * 12,
        description="Slack channels list cache TTL in seconds (12 hours)",
    )


class SubscriberSettings(BaseModel):
    """Event subscriber configuration."""

    slack_channel: str = Field(
        default="dev-null",
        description="Slack channel name for event notifications",
    )
    slack_workspace: str = Field(
        default="redhat-internal",
        description="Slack workspace name",
    )
    slack_token: Secret | None = Field(
        default=None,
        description="Vault secret path for Slack bot token",
    )
    slack_username: str = Field(
        default="qontract-api-bot",
        description="Slack username for event notifications (optional)",
    )
    slack_icon_emoji: str = Field(
        default=":robot_face:",
        description="Slack icon emoji for event notifications (optional)",
    )
    qontract_api_url: str = Field(
        default="http://qontract-api:8080",
        description="qontract-api server URL",
    )
    qontract_api_token: str = Field(
        default="",
        description="Qontract-api auth token for subscriber to authenticate with qontract-api when posting events",
    )


class PagerDutySettings(BaseModel):
    """PagerDuty API configuration."""

    api_timeout: int = Field(
        default=30,
        description="PagerDuty API timeout in seconds",
    )
    schedule_cache_ttl: int = Field(
        default=60 * 5,
        description="PagerDuty schedule users cache TTL in seconds (5 minutes)",
    )
    escalation_policy_cache_ttl: int = Field(
        default=60 * 5,
        description="PagerDuty escalation policy users cache TTL in seconds (5 minutes)",
    )


class GitHubProviderSettings(BaseModel):
    """GitHub provider configuration."""

    api_url: str = Field(
        default="https://github-mirror.devshift.net",
        description="GitHub API URL (for GitHub Enterprise)",
    )
    api_timeout: int = Field(
        default=30,
        description="GitHub API timeout in seconds",
    )

    # Rate Limiting (Token Bucket)
    rate_limit_tier: str = Field(
        default="tier2",
        description="GitHub rate limit tier (tier1/tier2/tier3/tier4)",
    )
    rate_limit_tokens: int = Field(
        default=20,
        description="Token bucket capacity",
    )
    rate_limit_refill_rate: float = Field(
        default=1.0,
        description="Token bucket refill rate (tokens per second)",
    )


class GitLabProviderSettings(BaseModel):
    """GitLab provider configuration."""

    api_timeout: int = Field(
        default=30,
        description="GitLab API timeout in seconds",
    )

    # Rate Limiting (Token Bucket)
    rate_limit_tier: str = Field(
        default="tier2",
        description="GitLab rate limit tier (tier1/tier2/tier3/tier4)",
    )
    rate_limit_tokens: int = Field(
        default=20,
        description="Token bucket capacity",
    )
    rate_limit_refill_rate: float = Field(
        default=1.0,
        description="Token bucket refill rate (tokens per second)",
    )


class VCSProvidersSettings(BaseModel):
    """VCS providers configuration."""

    github: GitHubProviderSettings = Field(
        default_factory=GitHubProviderSettings,
        description="GitHub provider configuration",
    )
    gitlab: GitLabProviderSettings = Field(
        default_factory=GitLabProviderSettings,
        description="GitLab provider configuration",
    )


class VCSSettings(BaseModel):
    """VCS (Version Control System) API and integration configuration.

    Each provider has its own configuration namespace.
    """

    providers: VCSProvidersSettings = Field(
        default_factory=VCSProvidersSettings,
        description="Provider-specific configuration",
    )

    # Cache TTLs (seconds)
    owners_cache_ttl: int = Field(
        default=60 * 60 * 12,
        description="Repository OWNERS file cache TTL in seconds (12 hours)",
    )


class GithubOrgSettings(BaseModel):
    """GitHub organization membership integration configuration."""

    # Cache TTLs (seconds)
    members_cache_ttl: int = Field(
        default=60 * 60,
        description="GitHub org members (admins + pending invitations) cache TTL in seconds (one hour)",
    )
    user_cache_ttl: int = Field(
        default=12 * 60 * 60,
        description="GitHub user lookup cache TTL in seconds (twelve hours)",
    )
    user_not_found_cache_ttl: int = Field(
        default=5 * 60,
        description=(
            "GitHub user not-found (404) cache TTL in seconds (five minutes). "
            "Shorter than user_cache_ttl so a recently-created account isn't "
            "treated as non-existent for too long."
        ),
    )


class GlitchtipSettings(BaseModel):
    """Glitchtip API and integration configuration."""

    # Cache TTLs (seconds)
    organizations_cache_ttl: int = Field(
        default=60 * 60,
        description="Glitchtip organizations cache TTL in seconds (one hour)",
    )
    projects_cache_ttl: int = Field(
        default=60 * 60,
        description="Glitchtip projects cache TTL in seconds (one hour)",
    )
    alerts_cache_ttl: int = Field(
        default=60 * 60,
        description="Glitchtip project alerts cache TTL in seconds (one hour)",
    )
    teams_cache_ttl: int = Field(
        default=60 * 60,
        description="Glitchtip teams cache TTL in seconds (one hour)",
    )
    users_cache_ttl: int = Field(
        default=60 * 60,
        description="Glitchtip organization/team users cache TTL in seconds (one hour)",
    )


class KubernetesSettings(BaseModel):
    """Kubernetes namespace cache configuration."""

    namespace_cache_ttl: int = Field(
        default=60 * 60,
        description="Kubernetes namespace existence cache TTL in seconds (one hour)",
    )


class LdapSettings(BaseModel):
    """LDAP external integration configuration."""

    users_cache_ttl: int = Field(
        default=6 * 60 * 60,
        description="LDAP users check cache TTL in seconds (six hours)",
    )

    github_usernames_cache_ttl: int = Field(
        default=6 * 60 * 60,
        description="LDAP GitHub-username -> uid map cache TTL in seconds (six hours)",
    )

    groups_cache_ttl: int = Field(
        default=6 * 60 * 60,
        description="LDAP group membership cache TTL in seconds (six hours)",
    )

    max_group_size: int = Field(
        default=500,
        description=(
            "Maximum number of members a single LDAP group may resolve to. "
            "A group exceeding this is treated as an error (fail-closed), "
            "not truncated, so a role membership source never silently loses members."
        ),
    )

    quorum_count: int = Field(
        default=2,
        description=(
            "Number of LDAP replicas that must return identical results before a "
            "search is trusted. Guards against a replica that is reachable and "
            "returns a successful response that is nevertheless silently incomplete "
            "or stale due to a broken replication agreement - replica failover alone "
            "cannot detect this, since no error is raised. Falls back to 1 "
            "(quorum disabled) if fewer server URLs are configured than this."
        ),
    )


class InternalGroupsSettings(BaseModel):
    """Internal Groups API integration configuration."""

    group_cache_ttl: int = Field(
        default=60 * 60,
        description="Internal Groups GET group cache TTL in seconds (one hour)",
    )


class OcmSettings(BaseModel):
    """OCM API and integration configuration."""

    api_timeout: int = Field(
        default=60,
        description="OCM API timeout in seconds",
    )
    api_max_retries: int = Field(
        default=3,
        description="OCM API max transport-level retries for failed requests",
    )
    clusters_cache_ttl: int = Field(
        default=60 * 10,
        description="OCM cluster discovery cache TTL in seconds (10 minutes)",
    )
    identity_providers_cache_ttl: int = Field(
        default=60 * 10,
        description="OCM identity provider list cache TTL in seconds (10 minutes)",
    )
    identity_providers_fetch_concurrency: int = Field(
        default=10,
        description=(
            "Max concurrent OCM identity-provider fetches during a reconcile - each "
            "cluster's fetch is an independent HTTP round-trip, so fetching serially "
            "makes wall-clock time scale linearly with cluster count"
        ),
    )
    groups_cache_ttl: int = Field(
        default=60 * 10,
        description="OCM cluster group list cache TTL in seconds (10 minutes)",
    )
    machine_pools_cache_ttl: int = Field(
        default=60 * 10,
        description=("OCM machine/node pool list cache TTL in seconds (10 minutes)"),
    )
    machine_pools_fetch_concurrency: int = Field(
        default=10,
        ge=1,
        description=(
            "Max concurrent OCM machine/node pool fetches during a reconcile - "
            "each cluster's fetch is an independent HTTP round-trip, so fetching "
            "serially makes wall-clock time scale linearly with cluster count"
        ),
    )
    groups_fetch_concurrency: int = Field(
        default=10,
        description=(
            "Max concurrent OCM cluster-group fetches during a reconcile - each "
            "cluster's fetch is an independent HTTP round-trip, so fetching serially "
            "makes wall-clock time scale linearly with cluster count"
        ),
    )


class VaultSettings(BaseModel):
    # Vault-specific configuration
    backend_type: str = Field(
        default="vault",
        description="Secret backend type (e.g., vault)",
    )
    url: str = Field(
        ...,
        description="Vault server URL",
    )
    role_id: str | None = Field(
        None,
        description="Vault AppRole role_id (for AppRole auth)",
    )
    secret_id: str | None = Field(
        None,
        description="Vault AppRole secret_id (for AppRole auth)",
    )
    kube_auth_role: str | None = Field(
        None,
        description="Vault Kubernetes auth role (for Kubernetes auth)",
    )
    kube_auth_mount: str = Field(
        default="kubernetes",
        description="Vault Kubernetes auth mount point",
    )
    kube_sa_token_path: str = Field(
        default="/var/run/secrets/kubernetes.io/serviceaccount/token",
        description="Kubernetes service account token path",
    )
    auto_refresh: bool = Field(
        default=True,
        description="Auto-refresh Vault token in background thread",
    )


class SecretSettings(BaseModel):
    """Secret backend configuration.

    Supports HashiCorp Vault, AWS KMS, and Google Secret Manager.
    """

    providers: list[VaultSettings] = Field(
        default_factory=list,
        description="Secret providers configuration",
    )
    default_provider_url: str = Field(
        "please-set-in-environment",
        description="Default secret provider URL. Used when no provider/secret is specified in the API request.",
    )


class ManagedSsoClientSettings(BaseModel):
    """Managed SSO client (tenant-declared) integration configuration."""

    vault_path_prefix: str = Field(
        default="app-sre/integrations-throughput/managed-sso-client/management",
        min_length=1,
        description=(
            "Vault path prefix for the AppSRE-owned management secrets (full "
            "Keycloak registration response per client, keyed by client_id). "
            "Must stay within a prefix the qontract-api Vault AppRole is "
            "granted write access to; this mount must be KV v1 (Vault secret "
            "deletion is not implemented for KV v2)."
        ),
    )
    default_output_vault_path_prefix: str = Field(
        default=DEFAULT_OUTPUT_VAULT_PATH_PREFIX,
        min_length=1,
        description=(
            "Vault path prefix used for a client's tenant-facing credential "
            "secret when the data file does not set an explicit `output` path."
        ),
    )
    client_cache_ttl: int = Field(
        default=60 * 60,
        description="Managed SSO client representation cache TTL in seconds (1 hour)",
    )


class GitlabProjectsSettings(BaseModel):
    """GitLab projects API and integration configuration."""

    api_timeout: int = Field(
        default=30,
        description="GitLab API timeout in seconds",
    )
    group_projects_cache_ttl: int = Field(
        default=60 * 11,
        description="GitLab group project list cache TTL in seconds (11 minutes)",
    )
    group_members_cache_ttl: int = Field(
        default=60 * 60,
        description="GitLab group members list cache TTL in seconds (one hour)",
    )


class QuaySettings(BaseModel):
    """Quay API and integration configuration."""

    repos_cache_ttl: int = Field(
        default=60 * 5,
        description="Quay repos list cache TTL in seconds (5 minutes)",
    )
    robots_cache_ttl: int = Field(
        default=60 * 60,
        description="Quay robot account list and permission cache TTL in seconds (one hour)",
    )


class EventSettings(BaseModel):
    """Event publishing configuration."""

    enabled: bool = Field(
        default=True,
        description="Enable event publishing via Redis Streams",
    )
    stream: str = Field(
        default="main",
        description="Redis stream name for publishing events",
    )
    consumer_group: str = Field(
        default="qontract-api-subscriber",
        description="Redis consumer group name for stream subscribers",
    )


class Settings(BaseSettings):
    """Application settings from environment variables."""

    model_config = SettingsConfigDict(
        case_sensitive=False,
        extra="ignore",
        env_file=".env",
        env_file_encoding="utf-8",
        env_prefix="QAPI_",
        env_nested_delimiter="__",
        # for k8s secrets mounted as files
        json_file="/config/config.json",
        json_file_encoding="utf-8",
        yaml_file="/config/config.yml",
        yaml_file_encoding="utf-8",
    )

    @classmethod
    def settings_customise_sources(
        cls,
        settings_cls: type[BaseSettings],
        init_settings: PydanticBaseSettingsSource,
        env_settings: PydanticBaseSettingsSource,
        dotenv_settings: PydanticBaseSettingsSource,
        file_secret_settings: PydanticBaseSettingsSource,
    ) -> tuple[PydanticBaseSettingsSource, ...]:
        return (
            env_settings,
            file_secret_settings,
            init_settings,
            dotenv_settings,
            JsonConfigSettingsSource(settings_cls),
            YamlConfigSettingsSource(settings_cls),
        )

    # Application
    app_name: str = "qontract-api"
    version: str = "0.1.0"
    debug: bool = Field(default=False, description="Enable debug mode")
    root_path: str = ""

    # Logging
    log_level: str = Field(default="INFO", description="Logging level")
    log_format_json: bool = Field(
        default=True,
        description="Use JSON logging format (False for human-readable logs in development)",
    )
    log_exclude_loggers: str = Field(
        default="slack_sdk,httpcore,github.Requester",
        description="Comma-separated list of logger names to exclude from logging",
    )
    # Sentry/Glitchtip
    sentry_dsn: str = Field(
        default="",
        description="Sentry DSN for error tracking (Glitchtip compatible)",
    )
    sentry_event_level: str = Field(
        default="ERROR",
        description="Minimum log level to send events to Sentry",
    )

    # Keycloak
    keycloak_proxy_url: str | None = Field(
        default=None,
        description=(
            "HTTP proxy URL used only for Keycloak (RH-SSO) requests, e.g. "
            "http://squid.corp.redhat.com:3128. Unset connects directly."
        ),
    )

    # Cache Backend
    cache_backend: str = Field(
        default="redis",
        description="Cache backend type: redis (more backends: dynamodb, firestore coming later)",
    )
    cache_broker_url: str = Field(
        default="redis://localhost:6379/0",
        description="Cache and message broker URL (Redis or Redis-compatible Valkey)",
    )
    cache_memory_max_size: int = Field(
        default=1000,
        description="In-memory cache max items (LRU eviction). Set to 0 to disable memory cache.",
    )
    cache_memory_ttl: int = Field(
        default=60,
        description="In-memory cache TTL in seconds (time-based expiration)",
    )

    # Celery
    celery_broker_url: str = Field(
        default="",
        description="Celery broker URL (defaults to cache_broker_url if empty)",
    )
    celery_result_backend: str = Field(
        default="",
        description="Celery result backend URL (defaults to cache_broker_url if empty)",
    )
    # worker metrics config
    worker_metrics_port: int = Field(
        default=8000,
        description="Port for worker metrics HTTP server",
    )

    # OPA Authorization (nested)
    opa: OPASettings = Field(
        default_factory=OPASettings,
        description="OPA sidecar authorization configuration",
    )

    # JWT Authentication
    jwt_secret_key: str = Field(
        default="dev-secret-key-change-in-production",
        description="Secret key for JWT token signing",
    )
    jwt_algorithm: str = Field(default="HS256", description="JWT algorithm")
    jwt_expire_days: int = Field(
        default=180, description="JWT token expiration in days"
    )
    jwt_revoked_subjects: list[str] = Field(
        default_factory=list,
        description="List of revoked JWT subjects. Tokens with these subjects will be rejected.",
    )

    # API Task Execution
    api_task_max_timeout: int = Field(
        default=300,
        description="Maximum timeout in seconds for blocking GET requests (must align with OpenShift route timeout)",
    )
    api_task_default_timeout: int | None = Field(
        default=None,
        description="Default timeout for blocking GET requests. None = non-blocking by default.",
    )

    # Slack Configuration (nested)
    slack: SlackSettings = Field(
        default_factory=SlackSettings,
        description="Slack API and integration configuration",
    )

    # PagerDuty Configuration (nested)
    pagerduty: PagerDutySettings = Field(
        default_factory=PagerDutySettings,
        description="PagerDuty API and integration configuration",
    )

    # GitHub Org Configuration (nested)
    github_org: GithubOrgSettings = Field(
        default_factory=GithubOrgSettings,
        description="GitHub organization membership integration configuration",
    )

    # Glitchtip Configuration (nested)
    glitchtip: GlitchtipSettings = Field(
        default_factory=GlitchtipSettings,
        description="Glitchtip API and integration configuration",
    )

    # Kubernetes Configuration (nested)
    kubernetes: KubernetesSettings = Field(
        default_factory=KubernetesSettings,
        description="Kubernetes namespace cache configuration",
    )

    # LDAP Configuration (nested)
    ldap: LdapSettings = Field(
        default_factory=LdapSettings,
        description="LDAP external integration configuration",
    )

    # Internal Groups Configuration (nested)
    internal_groups: InternalGroupsSettings = Field(
        default_factory=InternalGroupsSettings,
        description="Internal Groups API integration configuration",
    )

    # OCM Configuration (nested)
    ocm: OcmSettings = Field(
        default_factory=OcmSettings,
        description="OCM API and integration configuration",
    )

    # VCS Configuration (nested)
    vcs: VCSSettings = Field(
        default_factory=VCSSettings,
        description="VCS (Version Control System) API and integration configuration",
    )

    # Secret Backend Configuration (nested)
    secrets: SecretSettings = Field(
        default_factory=SecretSettings,
        description="Secret backend configuration (Vault, AWS KMS, Google)",
    )

    # Event Publishing Configuration (nested)
    events: EventSettings = Field(
        default_factory=EventSettings,
        description="Event publishing configuration",
    )

    # Quay Configuration (nested)
    quay: QuaySettings = Field(
        default_factory=QuaySettings,
        description="Quay API and integration configuration",
    )

    # Managed SSO Client (tenant-declared) Configuration (nested)
    managed_sso_client: ManagedSsoClientSettings = Field(
        default_factory=ManagedSsoClientSettings,
        description="Managed SSO client integration configuration",
    )

    # GitLab Projects Configuration (nested)
    gitlab_projects: GitlabProjectsSettings = Field(
        default_factory=GitlabProjectsSettings,
        description="GitLab projects API and integration configuration",
    )

    # Event Subscriber Configuration (nested)
    subscriber: SubscriberSettings = Field(
        default_factory=SubscriberSettings,
        description="Event subscriber configuration",
    )

    @field_validator("sentry_event_level", mode="after")
    @classmethod
    def validate_sentry_event_level(cls, value: str) -> str:
        """Validate sentry_event_level is a valid logging level."""
        valid_levels = {"ERROR", "CRITICAL"}
        value = value.upper()
        if value not in valid_levels:
            raise ValueError(
                f"sentry_event_level must be one of {valid_levels}, got {value}"
            )
        return value

    def get_celery_broker_url(self) -> str:
        """Get Celery broker URL, defaulting to cache_broker_url."""
        return self.celery_broker_url or self.cache_broker_url

    def get_celery_result_backend(self) -> str:
        """Get Celery result backend URL, defaulting to cache_broker_url."""
        return self.celery_result_backend or self.cache_broker_url


settings = Settings()
