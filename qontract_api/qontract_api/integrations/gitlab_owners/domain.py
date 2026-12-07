"""Desired-state and report models for the gitlab-owners integration."""

from ipaddress import ip_address
from urllib.parse import urlparse

from pydantic import BaseModel, Field, field_validator

from qontract_api.models import Secret


def _is_loopback_host(hostname: str | None) -> bool:
    if not hostname:
        return False
    if hostname == "localhost":
        return True
    try:
        return ip_address(hostname).is_loopback
    except ValueError:
        return False


class ChangeReport(BaseModel, frozen=True):
    """Approval gaps for one changed path.

    ``None`` means the section does not apply, matching the legacy report
    formatter's use of missing dictionary keys. Empty lists mean the section
    applies but contributes no names.
    """

    approvers: list[str] | None = None
    closest_approvers: list[str] | None = None
    reviewers: list[str] | None = None
    closest_reviewers: list[str] | None = None


class GitlabOwnersRepoConfig(BaseModel, frozen=True):
    """A repository whose merge requests are evaluated against OWNERS."""

    url: str = Field(..., description="Repository URL")
    persistent_lgtm: bool = Field(
        default=False,
        description="Accept LGTMs made before the merge request's latest commit",
    )


class GitlabOwnersInstanceConfig(BaseModel, frozen=True):
    """A GitLab instance and the repositories managed on it."""

    name: str = Field(..., description="GitLab instance name")
    url: str = Field(..., description="GitLab instance URL")
    ssl_verify: bool = Field(
        default=True, description="Whether to verify TLS certificates"
    )
    token: Secret = Field(..., description="Secret reference for the instance token")
    repos: list[GitlabOwnersRepoConfig] = Field(
        default_factory=list, description="Repositories to reconcile"
    )

    @field_validator("url")
    @classmethod
    def validate_url(cls, value: str) -> str:
        parsed = urlparse(value)
        if parsed.scheme == "https":
            return value
        if parsed.scheme == "http" and _is_loopback_host(parsed.hostname):
            return value
        raise ValueError("GitLab instance URL must use HTTPS or loopback HTTP")

    @field_validator("repos", mode="before")
    @classmethod
    def normalize_repos(cls, value: object) -> object:
        return [] if value is None else value

    def lock_key(self) -> str:
        return self.name


# The task lock currently supports one lock key. Increase this only together
# with per-instance lock acquisition.
SUPPORTED_INSTANCE_COUNT = 1


def validate_supported_instance_count(
    instances: list[GitlabOwnersInstanceConfig],
) -> None:
    """Enforce the current single-instance execution model."""
    if len(instances) != SUPPORTED_INSTANCE_COUNT:
        expected = (
            "one instance"
            if SUPPORTED_INSTANCE_COUNT == 1
            else f"{SUPPORTED_INSTANCE_COUNT} instances"
        )
        raise ValueError(f"gitlab-owners currently supports exactly {expected}")
