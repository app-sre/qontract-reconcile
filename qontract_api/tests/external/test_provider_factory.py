"""Tests for the VCS provider factory TLS handling."""

from unittest.mock import MagicMock, patch

from qontract_utils.vcs.provider_registry import get_default_registry
from qontract_utils.vcs.providers.gitlab_provider import GitLabProvider

from qontract_api.config import Settings
from qontract_api.external.vcs.provider_factory import VCSProviderFactory


def test_gitlab_ssl_verify_reaches_provider_settings() -> None:
    """Test the per-client TLS setting is passed to the GitLab provider."""
    factory = VCSProviderFactory(
        token="token",
        registry=get_default_registry(),
        cache=MagicMock(),
        settings=Settings(),
    )

    with patch.object(
        GitLabProvider, "create_api_client", return_value=MagicMock()
    ) as create_api_client:
        factory.create_api_client(
            "https://gitlab.example.com/group/project", ssl_verify=False
        )

    provider_settings = create_api_client.call_args.kwargs["provider_settings"]
    assert provider_settings.ssl_verify is False
