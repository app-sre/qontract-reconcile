"""Tests for gitlab-owners domain models."""

from __future__ import annotations

import pytest
from pydantic import ValidationError

from qontract_api.integrations.gitlab_owners.domain import (
    GitlabOwnersInstanceConfig,
)
from qontract_api.models import Secret


def _instance(**overrides: object) -> GitlabOwnersInstanceConfig:
    values: dict[str, object] = {
        "name": "gitlab",
        "url": "https://gitlab.example.com",
        "token": Secret(
            secret_manager_url="https://vault.example.com",
            path="secret/gitlab/token",
        ),
    }
    values.update(overrides)
    return GitlabOwnersInstanceConfig(**values)


def test_instance_url_rejects_non_loopback_http() -> None:
    """An instance URL must not send the token over plain HTTP."""
    with pytest.raises(ValidationError):
        _instance(url="http://gitlab.example.com")


def test_instance_url_allows_loopback_http() -> None:
    """Local GitLab instances may use HTTP on a loopback host."""
    assert _instance(url="http://127.0.0.1:8080").url == "http://127.0.0.1:8080"


def test_omitted_repos_normalizes_to_empty_list() -> None:
    """An omitted or null repository list is treated as empty."""
    assert _instance(repos=None).repos == []
