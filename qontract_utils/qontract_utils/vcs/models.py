"""Pydantic models for VCS data structures."""

from datetime import datetime
from enum import StrEnum

from pydantic import BaseModel, Field


class Provider(StrEnum):
    GITHUB = "github"
    GITLAB = "gitlab"


class RepoTreeItem(BaseModel, frozen=True):
    """Represents a file or directory in a Git repository tree.

    Immutable model for repository tree items (files/directories).
    """

    path: str = Field(..., description="File or directory path relative to repo root")
    type: str = Field(..., description="Type: 'blob' (file) or 'tree' (directory)")
    sha: str = Field(default="", description="Git object SHA hash")


class OwnersFileData(BaseModel, frozen=True):
    """Represents raw parsed OWNERS file YAML data.

    Intermediate model for OWNERS file content before alias resolution.
    Immutable model following ADR-012.
    """

    approvers: list[str] = Field(
        default_factory=list,
        description="List of approver usernames (may include aliases)",
    )
    reviewers: list[str] = Field(
        default_factory=list,
        description="List of reviewer usernames (may include aliases)",
    )


class RepoOwners(BaseModel, frozen=True):
    """Represents parsed OWNERS file data from a Git repository.

    Contains lists of approvers and reviewers extracted from OWNERS files.
    Immutable model for repository owners data.
    """

    approvers: list[str] = Field(
        default_factory=list,
        description="List of usernames with approval permissions",
    )
    reviewers: list[str] = Field(
        default_factory=list,
        description="List of usernames with review permissions (optional reviewers)",
    )


class RepoOwnersMap(BaseModel, frozen=True):
    """Resolved OWNERS data for every directory that defines an OWNERS file.

    Keys are directory paths relative to the repository root, using "." for the
    root directory, matching Kubernetes-style OWNERS semantics.
    """

    owners: dict[str, RepoOwners] = Field(
        default_factory=dict,
        description="OWNERS data keyed by the directory containing the file",
    )


class MergeRequestState(StrEnum):
    """Merge request states exposed by GitLab."""

    OPENED = "opened"
    CLOSED = "closed"
    LOCKED = "locked"
    MERGED = "merged"
    ALL = "all"


class MergeRequest(BaseModel, frozen=True):
    """A merge request summary as returned by the list endpoint."""

    iid: int = Field(..., description="Project-local merge request ID")
    title: str = Field(..., description="Merge request title")
    web_url: str = Field(..., description="Merge request web URL")
    labels: list[str] = Field(
        default_factory=list, description="Labels currently on the merge request"
    )
    author_username: str = Field(..., description="Username of the author")
    description: str = Field(default="", description="Merge request description")
    created_at: datetime = Field(..., description="Creation time in UTC")
    state: MergeRequestState = Field(..., description="Current merge request state")


class MergeRequestNote(BaseModel, frozen=True):
    """A non-system note on a merge request."""

    id: int = Field(..., description="Note ID")
    author_username: str = Field(..., description="Username of the note author")
    body: str = Field(..., description="Note body")
    created_at: datetime = Field(..., description="Creation time in UTC")
    system: bool = Field(
        default=False,
        description="Whether GitLab generated the note automatically",
    )


class MergeRequestCommit(BaseModel, frozen=True):
    """A commit belonging to a merge request."""

    id: str = Field(..., description="Commit SHA")
    created_at: datetime = Field(..., description="Commit time in UTC")


class RepoProjectMetadata(BaseModel, frozen=True):
    """Repository metadata needed to resolve OWNERS content."""

    id: int = Field(..., description="GitLab project ID")
    path_with_namespace: str = Field(
        ..., description="Project path including the namespace"
    )
    default_branch: str | None = Field(
        ...,
        description="Default branch name, or None for archived or empty projects",
    )
    web_url: str = Field(..., description="Project web URL")
