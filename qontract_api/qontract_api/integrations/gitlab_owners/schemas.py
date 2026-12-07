"""API schemas for the gitlab-owners integration."""

from typing import Annotated, Literal

from pydantic import BaseModel, Field, field_validator

from qontract_api.integrations.gitlab_owners.domain import (
    GitlabOwnersInstanceConfig,
    validate_supported_instance_count,
)
from qontract_api.models import TaskResult, TaskStatus


class GitlabOwnersReconcileRequest(BaseModel, frozen=True):
    """Request model for gitlab-owners reconciliation."""

    instances: list[GitlabOwnersInstanceConfig] = Field(
        ..., description="GitLab instances and repositories to reconcile"
    )
    dry_run: bool = Field(
        default=True,
        description="If True, only calculate actions without executing. Default: True.",
    )

    @field_validator("instances")
    @classmethod
    def validate_instance_count(
        cls, value: list[GitlabOwnersInstanceConfig]
    ) -> list[GitlabOwnersInstanceConfig]:
        validate_supported_instance_count(value)
        return value


class GitlabOwnersActionAddLabel(BaseModel, frozen=True):
    """Action: add the approved label to a merge request."""

    action_type: Literal["add_label"] = "add_label"
    repo_url: str
    merge_request_iid: int
    label: str


class GitlabOwnersActionRemoveLabel(BaseModel, frozen=True):
    """Action: remove the approved label from a merge request."""

    action_type: Literal["remove_label"] = "remove_label"
    repo_url: str
    merge_request_iid: int
    label: str


class GitlabOwnersActionCreateComment(BaseModel, frozen=True):
    """Action: post an approval report comment."""

    action_type: Literal["create_comment"] = "create_comment"
    repo_url: str
    merge_request_iid: int
    body: str


class GitlabOwnersActionDeleteComment(BaseModel, frozen=True):
    """Action: delete a stale approval report comment."""

    action_type: Literal["delete_comment"] = "delete_comment"
    repo_url: str
    merge_request_iid: int
    note_id: int


GitlabOwnersAction = Annotated[
    GitlabOwnersActionAddLabel
    | GitlabOwnersActionRemoveLabel
    | GitlabOwnersActionCreateComment
    | GitlabOwnersActionDeleteComment,
    Field(discriminator="action_type"),
]


class GitlabOwnersTaskResult(TaskResult, frozen=True):
    """Result of a completed gitlab-owners reconciliation task."""

    actions: list[GitlabOwnersAction] = Field(
        default_factory=list,
        description="All actions calculated, including any that failed to apply.",
    )
    applied_actions: list[GitlabOwnersAction] = Field(
        default_factory=list,
        description="Actions successfully applied (non-dry-run only).",
    )


class GitlabOwnersTaskResponse(BaseModel, frozen=True):
    """Immediate response returned when the reconciliation task is queued."""

    id: str = Field(..., description="Task ID")
    status: TaskStatus = Field(default=TaskStatus.PENDING)
    status_url: str = Field(..., description="URL to poll for task result")


class GitlabOwnersErrorEvent(BaseModel, frozen=True):
    """Payload published when a reconciliation error is recorded."""

    error: str = Field(..., description="The recorded error message")
