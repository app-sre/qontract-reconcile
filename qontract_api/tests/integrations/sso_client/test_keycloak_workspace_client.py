"""Unit tests for KeycloakWorkspaceClient."""

from unittest.mock import MagicMock

import pytest
from qontract_utils.keycloak_api import KeycloakApi, ManagedKeycloakClient

from qontract_api.cache.base import CacheBackend
from qontract_api.integrations.sso_client.keycloak_workspace_client import (
    KeycloakWorkspaceClient,
)


@pytest.fixture
def mock_keycloak_api() -> MagicMock:
    api = MagicMock(spec=KeycloakApi)
    api.url = "https://issuer.example.com"
    return api


@pytest.fixture
def mock_cache() -> MagicMock:
    m = MagicMock(spec=CacheBackend)
    m.lock.return_value.__enter__ = MagicMock()
    m.lock.return_value.__exit__ = MagicMock(return_value=False)
    return m


@pytest.fixture
def client(
    mock_keycloak_api: MagicMock, mock_cache: MagicMock
) -> KeycloakWorkspaceClient:
    return KeycloakWorkspaceClient(keycloak_api=mock_keycloak_api, cache=mock_cache)


def test_register_client_acquires_lock_per_client_name(
    client: KeycloakWorkspaceClient,
    mock_keycloak_api: MagicMock,
    mock_cache: MagicMock,
) -> None:
    mock_keycloak_api.register_client.return_value = ManagedKeycloakClient(
        client_id="my-client",
        secret="secret",
        redirect_uris=["https://example.com/callback"],
        registration_access_token="rat",
    )

    result = client.register_client(
        client_name="my-client", redirect_uris=["https://example.com/callback"]
    )

    assert result.client_id == "my-client"
    assert result.client_secret == "secret"
    mock_cache.lock.assert_called_once_with(
        "keycloak:https://issuer.example.com:my-client"
    )
    mock_keycloak_api.register_client.assert_called_once()
    sent = mock_keycloak_api.register_client.call_args.args[0]
    assert sent.client_id == "my-client"
    assert sent.redirect_uris == ["https://example.com/callback"]
    assert sent.default_client_scopes == [
        "web-origins",
        "acr",
        "profile",
        "roles",
        "email",
        "basic",
    ]
    assert sent.extra_attributes == {}


def test_register_client_requests_confidential_client(
    client: KeycloakWorkspaceClient,
    mock_keycloak_api: MagicMock,
) -> None:
    """Verify rhidp always requests a confidential client explicitly.

    Keycloak's own create-time default for an omitted access type is public
    (no secret is issued) - rhidp SSO clients always need a secret and
    registration_access_token, so public_client/direct_access_grants_enabled
    must be sent explicitly rather than left to Keycloak's default.
    """
    mock_keycloak_api.register_client.return_value = ManagedKeycloakClient(
        client_id="my-client",
        secret="secret",
        redirect_uris=["https://example.com/callback"],
        registration_access_token="rat",
    )

    client.register_client(
        client_name="my-client", redirect_uris=["https://example.com/callback"]
    )

    sent = mock_keycloak_api.register_client.call_args.args[0]
    assert sent.public_client is False
    assert sent.direct_access_grants_enabled is False


def test_register_client_with_group_filter_regex(
    client: KeycloakWorkspaceClient,
    mock_keycloak_api: MagicMock,
) -> None:
    mock_keycloak_api.register_client.return_value = ManagedKeycloakClient(
        client_id="my-client",
        secret="secret",
        redirect_uris=["https://example.com/callback"],
        registration_access_token="rat",
    )

    client.register_client(
        client_name="my-client",
        redirect_uris=["https://example.com/callback"],
        group_filter_regex="^my-group-.*$",
    )

    sent = mock_keycloak_api.register_client.call_args.args[0]
    assert "regex-filtered-groups" in sent.default_client_scopes
    assert sent.extra_attributes == {"group-filter-regex": "^my-group-.*$"}


def test_register_client_raises_when_secret_missing(
    client: KeycloakWorkspaceClient,
    mock_keycloak_api: MagicMock,
) -> None:
    mock_keycloak_api.register_client.return_value = ManagedKeycloakClient(
        client_id="my-client", redirect_uris=["https://example.com/callback"]
    )

    with pytest.raises(ValueError, match="did not return"):
        client.register_client(
            client_name="my-client", redirect_uris=["https://example.com/callback"]
        )


def test_delete_client_acquires_lock_per_client_id(
    client: KeycloakWorkspaceClient,
    mock_keycloak_api: MagicMock,
    mock_cache: MagicMock,
) -> None:
    client.delete_client(client_id="my-client", registration_access_token="rat")

    mock_cache.lock.assert_called_once_with(
        "keycloak:https://issuer.example.com:my-client"
    )
    mock_keycloak_api.delete_client.assert_called_once_with(
        client_id="my-client", registration_access_token="rat"
    )


def test_close_delegates_to_keycloak_api(
    client: KeycloakWorkspaceClient, mock_keycloak_api: MagicMock
) -> None:
    client.close()

    mock_keycloak_api.close.assert_called_once_with()
