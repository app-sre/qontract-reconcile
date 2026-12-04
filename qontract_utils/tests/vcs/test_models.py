"""Tests for VCS Pydantic models."""

from datetime import UTC, datetime

import pytest
from pydantic import ValidationError
from qontract_utils.vcs.models import (
    MergeRequest,
    MergeRequestCommit,
    MergeRequestNote,
    MergeRequestState,
    RepoOwners,
    RepoOwnersMap,
    RepoProjectMetadata,
    RepoTreeItem,
)


def test_repo_tree_item_creation() -> None:
    """Test creating RepoTreeItem with required fields."""
    item = RepoTreeItem(path="src/main.py", type="blob", sha="abc123")
    assert item.path == "src/main.py"
    assert item.type == "blob"
    assert item.sha == "abc123"


def test_repo_tree_item_default_sha() -> None:
    """Test RepoTreeItem with default empty SHA."""
    item = RepoTreeItem(path="docs/", type="tree")
    assert item.path == "docs/"
    assert item.type == "tree"
    assert not item.sha


def test_repo_tree_item_immutable() -> None:
    """Test that RepoTreeItem is immutable (frozen)."""
    item = RepoTreeItem(path="src/main.py", type="blob")
    with pytest.raises(ValidationError):
        item.path = "different/path.py"  # type: ignore[misc]


def test_repo_owners_creation() -> None:
    """Test creating RepoOwners with approvers and reviewers."""
    owners = RepoOwners(
        approvers=["alice", "bob"],
        reviewers=["charlie"],
    )
    assert owners.approvers == ["alice", "bob"]
    assert owners.reviewers == ["charlie"]


def test_repo_owners_empty_lists() -> None:
    """Test RepoOwners with default empty lists."""
    owners = RepoOwners()
    assert owners.approvers == []
    assert owners.reviewers == []


def test_repo_owners_immutable() -> None:
    """Test that RepoOwners is immutable (frozen)."""
    owners = RepoOwners(approvers=["alice"])
    with pytest.raises(ValidationError):
        owners.approvers = ["bob"]  # type: ignore[misc]


def test_repo_owners_list_immutability() -> None:
    """Test that RepoOwners is frozen and cannot be modified."""
    owners = RepoOwners(approvers=["alice"])
    # Frozen models cannot have attributes reassigned
    with pytest.raises(ValidationError):
        owners.approvers = ["bob"]  # type: ignore[misc]


def test_merge_request_state_values() -> None:
    """Test MergeRequestState mirrors GitLab merge request states."""
    assert MergeRequestState.OPENED == "opened"
    assert MergeRequestState.CLOSED == "closed"
    assert MergeRequestState.LOCKED == "locked"
    assert MergeRequestState.MERGED == "merged"
    assert MergeRequestState.ALL == "all"


def test_merge_request_creation() -> None:
    """Test creating a MergeRequest model."""
    created_at = datetime(2026, 1, 2, 3, 4, 5, tzinfo=UTC)
    merge_request = MergeRequest(
        iid=7,
        title="Update config",
        web_url="https://gitlab.example.com/group/project/-/merge_requests/7",
        labels=["bot/approved"],
        author_username="alice",
        description="body",
        created_at=created_at,
        state=MergeRequestState.OPENED,
    )

    assert merge_request.iid == 7
    assert merge_request.labels == ["bot/approved"]
    assert merge_request.created_at == created_at


def test_merge_request_immutable() -> None:
    """Test that MergeRequest is frozen."""
    merge_request = MergeRequest(
        iid=1,
        title="t",
        web_url="u",
        author_username="alice",
        created_at=datetime(2026, 1, 2, tzinfo=UTC),
        state=MergeRequestState.OPENED,
    )
    with pytest.raises(ValidationError):
        merge_request.iid = 2  # type: ignore[misc]


def test_merge_request_note_creation() -> None:
    """Test creating a MergeRequestNote model."""
    note = MergeRequestNote(
        id=11,
        author_username="bob",
        body="/lgtm",
        created_at=datetime(2026, 1, 2, tzinfo=UTC),
    )
    assert note.id == 11
    assert note.author_username == "bob"
    assert note.system is False


def test_merge_request_commit_creation() -> None:
    """Test creating a MergeRequestCommit model."""
    commit = MergeRequestCommit(
        id="abc123",
        created_at=datetime(2026, 1, 2, tzinfo=UTC),
    )
    assert commit.id == "abc123"


def test_repo_project_metadata_creation() -> None:
    """Test creating RepoProjectMetadata."""
    metadata = RepoProjectMetadata(
        id=42,
        path_with_namespace="group/project",
        default_branch="main",
        web_url="https://gitlab.example.com/group/project",
    )
    assert metadata.id == 42
    assert metadata.default_branch == "main"


def test_repo_owners_map_creation() -> None:
    """Test creating a RepoOwnersMap keyed by directory path."""
    owners_map = RepoOwnersMap(
        owners={
            ".": RepoOwners(approvers=["root"]),
            "src": RepoOwners(approvers=["alice"], reviewers=["bob"]),
        }
    )
    assert owners_map.owners["."].approvers == ["root"]
    assert owners_map.owners["src"].reviewers == ["bob"]
