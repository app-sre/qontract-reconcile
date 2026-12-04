"""Tests for the GitLab VCS provider."""

from unittest.mock import patch

from qontract_utils.hooks import Hooks
from qontract_utils.vcs.providers.gitlab_provider import (
    GitLabProvider,
    GitLabProviderSettings,
)


def test_create_api_client_passes_ssl_verify() -> None:
    """Test the provider forwards the TLS setting to GitLabRepoApi."""
    hooks = Hooks()
    with patch(
        "qontract_utils.vcs.providers.gitlab_provider.GitLabRepoApi"
    ) as repo_api:
        GitLabProvider().create_api_client(
            url="https://gitlab.example.com/group/project",
            token="token",
            timeout=30,
            hooks=hooks,
            provider_settings=GitLabProviderSettings(ssl_verify=False),
        )

    repo_api.assert_called_once_with(
        project_id="group/project",
        token="token",
        gitlab_url="https://gitlab.example.com",
        timeout=30,
        hooks=hooks,
        ssl_verify=False,
    )


def test_create_api_client_defaults_ssl_verify() -> None:
    """Test the provider defaults TLS verification to enabled."""
    hooks = Hooks()
    with patch(
        "qontract_utils.vcs.providers.gitlab_provider.GitLabRepoApi"
    ) as repo_api:
        GitLabProvider().create_api_client(
            url="https://gitlab.example.com/group/project",
            token="token",
            timeout=30,
            hooks=hooks,
            provider_settings=GitLabProviderSettings(),
        )

    assert repo_api.call_args.kwargs["ssl_verify"] is True
