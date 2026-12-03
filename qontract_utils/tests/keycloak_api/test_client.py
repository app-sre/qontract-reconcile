"""Tests for qontract_utils.keycloak_api.client."""

from unittest.mock import MagicMock

import httpx2
import pytest
from pytest_httpserver import HTTPServer
from qontract_utils.hooks import Hooks
from qontract_utils.keycloak_api import KeycloakApi
from qontract_utils.keycloak_api.client import (
    KeycloakBadRequestError,
    KeycloakDeleteUnauthorizedError,
)
from qontract_utils.keycloak_api.models import (
    ManagedKeycloakClient,
    ManagedKeycloakProtocolMapper,
)

REGISTER_PATH = "/clients-registrations/default"
AUTHORIZE_PATH = "/protocol/openid-connect/auth"

# Keycloak's browser error pages, as served by RHBK 26 (auth.redhat.com).
KEYCLOAK_CLIENT_NOT_FOUND_PAGE = "<html><body>Client not found</body></html>"
KEYCLOAK_REDIRECT_URI_ERROR_PAGE = (
    "<html><body>Invalid parameter: redirect_uri</body></html>"
)


def _make_api(httpserver: HTTPServer, initial_access_token: str) -> KeycloakApi:
    return KeycloakApi(
        url=httpserver.url_for(""),
        initial_access_token=initial_access_token,
        timeout=5,
    )


def _managed_client(**overrides: object) -> ManagedKeycloakClient:
    defaults: dict[str, object] = {
        "client_id": "my-app-my-client",
        "redirect_uris": ["https://example.com/callback"],
    }
    return ManagedKeycloakClient.model_validate({**defaults, **overrides})


#
# register_client
#


def test_register_client_sends_correct_body_and_auth(httpserver: HTTPServer) -> None:
    api = _make_api(httpserver, initial_access_token="initial-token")
    httpserver.expect_request(REGISTER_PATH, method="POST").respond_with_json(
        {
            "clientId": "my-client",
            "secret": "s3cr3t",
            "redirectUris": ["https://example.com/callback"],
            "registrationAccessToken": "reg-token",
        }
    )

    api.register_client(
        ManagedKeycloakClient(
            client_id="my-client", redirect_uris=["https://example.com/callback"]
        )
    )

    requests = [req for req, _ in httpserver.log if req.path == REGISTER_PATH]
    assert len(requests) == 1
    request = requests[0]
    assert request.headers["Authorization"] == "Bearer initial-token"
    body = request.get_json()
    assert body["clientId"] == "my-client"
    assert body["redirectUris"] == ["https://example.com/callback"]


def test_register_client_sends_audience_mapper_and_attributes(
    httpserver: HTTPServer,
) -> None:
    api = _make_api(httpserver, initial_access_token="initial-token")
    httpserver.expect_request(REGISTER_PATH, method="POST").respond_with_json(
        {"clientId": "my-client", "secret": "s3cr3t", "registrationAccessToken": "reg"}
    )
    api.register_client(
        _managed_client(
            client_id="my-client",
            protocol_mappers=[
                ManagedKeycloakProtocolMapper(
                    name="my-api-audience",
                    protocol_mapper="oidc-audience-mapper",
                    config={
                        "included.custom.audience": "my-api",
                        "access.token.claim": "true",
                        "id.token.claim": "false",
                    },
                )
            ],
            extra_attributes={"pkce.code.challenge.method": "S256"},
        )
    )

    request = next(req for req, _ in httpserver.log if req.path == REGISTER_PATH)
    body = request.get_json()
    assert body["protocolMappers"][0]["protocolMapper"] == "oidc-audience-mapper"
    assert body["protocolMappers"][0]["config"]["included.custom.audience"] == (
        "my-api"
    )
    assert body["attributes"] == {"pkce.code.challenge.method": "S256"}


def test_default_user_agent_identifies_qontract_utils(httpserver: HTTPServer) -> None:
    api = _make_api(httpserver, initial_access_token="initial-token")
    httpserver.expect_request(REGISTER_PATH, method="POST").respond_with_json(
        {
            "clientId": "my-client",
            "secret": "s3cr3t",
            "registrationAccessToken": "reg-token",
        }
    )

    api.register_client(_managed_client())

    request = next(req for req, _ in httpserver.log if req.path == REGISTER_PATH)
    assert request.headers["User-Agent"].startswith("qontract-utils/")


def test_proxy_routes_requests_through_proxy(httpserver: HTTPServer) -> None:
    api = KeycloakApi(
        url="http://keycloak.invalid/auth/realms/x",
        initial_access_token="initial-token",
        timeout=5,
        max_retries=0,
        proxy=httpserver.url_for(""),
    )
    httpserver.expect_request(
        "/auth/realms/x/clients-registrations/default", method="POST"
    ).respond_with_json(
        {
            "clientId": "my-client",
            "secret": "s3cr3t",
            "registrationAccessToken": "reg-token",
        }
    )

    result = api.register_client(_managed_client())

    assert result.registration_access_token == "reg-token"


def test_custom_user_agent_overrides_default(httpserver: HTTPServer) -> None:
    api = KeycloakApi(
        url=httpserver.url_for(""),
        initial_access_token="initial-token",
        timeout=5,
        user_agent="qontract-api/1.2.3",
    )
    httpserver.expect_request(REGISTER_PATH, method="POST").respond_with_json(
        {
            "clientId": "my-client",
            "secret": "s3cr3t",
            "registrationAccessToken": "reg-token",
        }
    )

    api.register_client(_managed_client())

    request = next(req for req, _ in httpserver.log if req.path == REGISTER_PATH)
    assert request.headers["User-Agent"] == "qontract-api/1.2.3"


def test_register_client_maps_response_to_domain_model(httpserver: HTTPServer) -> None:
    api = _make_api(httpserver, initial_access_token="initial-token")
    httpserver.expect_request(REGISTER_PATH, method="POST").respond_with_json(
        {
            "clientId": "my-client",
            "secret": "s3cr3t",
            "redirectUris": ["https://example.com/callback"],
            "registrationAccessToken": "reg-token",
        }
    )

    result = api.register_client(_managed_client(client_id="my-client"))

    assert result.client_id == "my-client"
    assert result.secret == "s3cr3t"
    assert result.redirect_uris == ["https://example.com/callback"]
    assert result.registration_access_token == "reg-token"


def test_register_client_folds_and_sends_extra_attributes(
    httpserver: HTTPServer,
) -> None:
    api = _make_api(httpserver, initial_access_token="initial-token")
    httpserver.expect_request(REGISTER_PATH, method="POST").respond_with_json(
        {
            "clientId": "my-client",
            "secret": "s3cr3t",
            "registrationAccessToken": "reg-token",
        }
    )

    api.register_client(
        _managed_client(
            default_client_scopes=["web-origins", "regex-filtered-groups"],
            extra_attributes={"group-filter-regex": "^my-group-.*$"},
        )
    )

    request = next(req for req, _ in httpserver.log if req.path == REGISTER_PATH)
    body = request.get_json()
    assert "regex-filtered-groups" in body["defaultClientScopes"]
    assert body["attributes"] == {"group-filter-regex": "^my-group-.*$"}


def test_register_client_400_raises_bad_request_error_with_client_id_hint(
    httpserver: HTTPServer,
) -> None:
    """A 400 on registration is opaque by default.

    The most common cause is a clientId collision with a client Keycloak
    already knows about (created manually, by another integration, or by
    another team). Surface that as an actionable hint instead of a bare
    HTTP error.
    """
    api = _make_api(httpserver, initial_access_token="initial-token")
    httpserver.expect_request(REGISTER_PATH, method="POST").respond_with_json(
        {
            "error": "invalid_client_metadata",
            "error_description": "Client Already Exists",
            "registrationAccessToken": "fake-registration-token",
            "secret": "fake-client-secret",
        },
        status=400,
    )

    with pytest.raises(KeycloakBadRequestError) as exc_info:
        api.register_client(_managed_client(client_id="my-client"))

    message = str(exc_info.value)
    assert "my-client" in message
    assert "already registered" in message
    assert "Client Already Exists" in message
    assert "fake-registration-token" not in message
    assert "fake-client-secret" not in message


def test_register_client_non_400_error_passes_through_unchanged(
    httpserver: HTTPServer,
) -> None:
    api = _make_api(httpserver, initial_access_token="initial-token")
    httpserver.expect_request(REGISTER_PATH, method="POST").respond_with_data(
        status=500
    )

    with pytest.raises(httpx2.HTTPStatusError) as exc_info:
        api.register_client(_managed_client())
    assert exc_info.value.response.status_code == 500


#
# delete_client
#


def test_delete_client_uses_registration_access_token(httpserver: HTTPServer) -> None:
    api = _make_api(httpserver, initial_access_token="initial-token")
    delete_path = f"{REGISTER_PATH}/my-client"
    httpserver.expect_request(delete_path, method="DELETE").respond_with_data(
        status=204
    )

    api.delete_client(client_id="my-client", registration_access_token="reg-token")

    requests = [req for req, _ in httpserver.log if req.path == delete_path]
    assert len(requests) == 1
    # The per-client registration token is used, NOT the realm's initial_access_token -
    # proves clientele's per-call `headers=` override actually overrides.
    assert requests[0].headers["Authorization"] == "Bearer reg-token"


def test_delete_client_404_is_treated_as_already_gone(httpserver: HTTPServer) -> None:
    api = _make_api(httpserver, initial_access_token="initial-token")
    httpserver.expect_request(
        f"{REGISTER_PATH}/missing-client", method="DELETE"
    ).respond_with_data(status=404)

    api.delete_client(client_id="missing-client", registration_access_token="reg-token")

    # A 404 is proof enough - no authorize-endpoint probe is made.
    assert not any(req.path == AUTHORIZE_PATH for req, _ in httpserver.log)


def test_delete_client_401_with_gone_client_is_treated_as_already_gone(
    httpserver: HTTPServer,
) -> None:
    """A 401 alone is ambiguous - Keycloak also answers it for deleted clients.

    A deleted client's registration access token can never validate, so
    Keycloak never reaches a 404 for it. Only the authorize-endpoint probe
    ('Client not found' page) proves the client is gone.
    """
    api = _make_api(httpserver, initial_access_token="initial-token")
    httpserver.expect_request(
        f"{REGISTER_PATH}/gone-client", method="DELETE"
    ).respond_with_data(status=401)
    httpserver.expect_request(AUTHORIZE_PATH, method="GET").respond_with_data(
        status=400,
        response_data=KEYCLOAK_CLIENT_NOT_FOUND_PAGE,
        content_type="text/html",
    )

    api.delete_client(client_id="gone-client", registration_access_token="reg-token")

    probe = next(req for req, _ in httpserver.log if req.path == AUTHORIZE_PATH)
    assert probe.args.get("client_id") == "gone-client"
    assert probe.args.get("response_type") == "code"
    # Must be syntactically valid or Keycloak rejects the redirect_uri before
    # the client lookup, making the probe useless.
    assert probe.args.get("redirect_uri", "").startswith("https://")


def test_delete_client_401_with_existing_client_raises(
    httpserver: HTTPServer,
) -> None:
    api = _make_api(httpserver, initial_access_token="initial-token")
    httpserver.expect_request(
        f"{REGISTER_PATH}/live-client", method="DELETE"
    ).respond_with_data(status=401)
    httpserver.expect_request(AUTHORIZE_PATH, method="GET").respond_with_data(
        status=400,
        response_data=KEYCLOAK_REDIRECT_URI_ERROR_PAGE,
        content_type="text/html",
    )

    with pytest.raises(KeycloakDeleteUnauthorizedError) as exc_info:
        api.delete_client(
            client_id="live-client", registration_access_token="reg-token"
        )

    assert "live-client" in str(exc_info.value)
    assert "still exists" in str(exc_info.value)


def test_delete_client_401_propagates_probe_failure(httpserver: HTTPServer) -> None:
    """A failed probe must propagate, not masquerade as verified existence.

    If the authorize endpoint itself is unavailable (e.g. 503), the delete
    must fail with that real error - not with KeycloakDeleteUnauthorizedError
    claiming the client was verified to exist.
    """
    api = _make_api(httpserver, initial_access_token="initial-token")
    httpserver.expect_request(
        f"{REGISTER_PATH}/live-client", method="DELETE"
    ).respond_with_data(status=401)
    httpserver.expect_request(AUTHORIZE_PATH, method="GET").respond_with_data(
        status=503,
        response_data="<html><body>Service Unavailable</body></html>",
        content_type="text/html",
    )

    with pytest.raises(httpx2.HTTPStatusError) as exc_info:
        api.delete_client(
            client_id="live-client", registration_access_token="reg-token"
        )

    assert exc_info.value.response.status_code == 503


def test_delete_client_reraises_other_errors(httpserver: HTTPServer) -> None:
    api = _make_api(httpserver, initial_access_token="initial-token")
    httpserver.expect_request(
        f"{REGISTER_PATH}/broken-client", method="DELETE"
    ).respond_with_data(status=500)

    with pytest.raises(httpx2.HTTPStatusError) as exc_info:
        api.delete_client(
            client_id="broken-client", registration_access_token="reg-token"
        )
    assert exc_info.value.response.status_code == 500


#
# client_exists
#


def test_client_exists_false_on_client_not_found_page(httpserver: HTTPServer) -> None:
    api = _make_api(httpserver, initial_access_token="initial-token")
    httpserver.expect_request(AUTHORIZE_PATH, method="GET").respond_with_data(
        status=400,
        response_data=KEYCLOAK_CLIENT_NOT_FOUND_PAGE,
        content_type="text/html",
    )

    assert api.client_exists("gone-client") is False


def test_client_exists_true_on_redirect_uri_error_page(httpserver: HTTPServer) -> None:
    api = _make_api(httpserver, initial_access_token="initial-token")
    httpserver.expect_request(AUTHORIZE_PATH, method="GET").respond_with_data(
        status=400,
        response_data=KEYCLOAK_REDIRECT_URI_ERROR_PAGE,
        content_type="text/html",
    )

    assert api.client_exists("live-client") is True


def test_client_exists_true_on_rendered_login_page(httpserver: HTTPServer) -> None:
    """A client with a permissive redirect pattern renders the login page (200)."""
    api = _make_api(httpserver, initial_access_token="initial-token")
    httpserver.expect_request(AUTHORIZE_PATH, method="GET").respond_with_data(
        status=200,
        response_data="<html><body>Sign in</body></html>",
        content_type="text/html",
    )

    assert api.client_exists("live-client") is True


def test_client_exists_true_on_redirect_to_login(httpserver: HTTPServer) -> None:
    api = _make_api(httpserver, initial_access_token="initial-token")
    httpserver.expect_request(AUTHORIZE_PATH, method="GET").respond_with_data(
        status=302, headers={"Location": "/login"}
    )

    assert api.client_exists("live-client") is True


def test_client_exists_raises_on_unavailable_probe(httpserver: HTTPServer) -> None:
    """A failed probe must not be mistaken for a verified answer.

    An unavailable authorize endpoint (e.g. 503) proves nothing about the
    client - propagating the real error keeps the failure honest instead
    of reporting verified existence.
    """
    api = _make_api(httpserver, initial_access_token="initial-token")
    httpserver.expect_request(AUTHORIZE_PATH, method="GET").respond_with_data(
        status=503,
        response_data="<html><body>Service Unavailable</body></html>",
        content_type="text/html",
    )

    with pytest.raises(httpx2.HTTPStatusError) as exc_info:
        api.client_exists("any-client")

    assert exc_info.value.response.status_code == 503


def test_client_exists_raises_on_uninterpretable_400(httpserver: HTTPServer) -> None:
    """A 400 page that is neither known error page proves nothing either."""
    api = _make_api(httpserver, initial_access_token="initial-token")
    httpserver.expect_request(AUTHORIZE_PATH, method="GET").respond_with_data(
        status=400,
        response_data="<html><body>Blocked by a WAF</body></html>",
        content_type="text/html",
    )

    with pytest.raises(httpx2.HTTPStatusError) as exc_info:
        api.client_exists("any-client")

    assert exc_info.value.response.status_code == 400


def test_client_exists_works_without_initial_access_token(
    httpserver: HTTPServer,
) -> None:
    """The probe must work on issuer-only clients (empty initial access token).

    The managed-sso-client delete path builds exactly such a throwaway
    client for a realm that no longer has any desired clients. A default
    'Authorization: Bearer ' header for an empty token is rejected by the
    HTTP layer outright, so no Authorization header must be set at all.
    """
    api = KeycloakApi(url=httpserver.url_for(""), initial_access_token="", timeout=5)
    httpserver.expect_request(AUTHORIZE_PATH, method="GET").respond_with_data(
        status=400,
        response_data=KEYCLOAK_CLIENT_NOT_FOUND_PAGE,
        content_type="text/html",
    )

    assert api.client_exists("gone-client") is False

    probe = next(req for req, _ in httpserver.log if req.path == AUTHORIZE_PATH)
    assert "Authorization" not in probe.headers


#
# per-instance isolation
#


def test_two_instances_do_not_share_state(
    httpserver: HTTPServer, httpserver_ipv4: HTTPServer
) -> None:
    api1 = _make_api(httpserver, initial_access_token="token-1")
    api2 = _make_api(httpserver_ipv4, initial_access_token="token-2")
    httpserver.expect_request(REGISTER_PATH, method="POST").respond_with_json(
        {
            "clientId": "c1",
            "secret": "s3cr3t-1",
            "redirectUris": ["https://example.com/cb"],
            "registrationAccessToken": "reg-token-1",
        }
    )
    httpserver_ipv4.expect_request(REGISTER_PATH, method="POST").respond_with_json(
        {
            "clientId": "c2",
            "secret": "s3cr3t-2",
            "redirectUris": ["https://example.com/cb"],
            "registrationAccessToken": "reg-token-2",
        }
    )

    api1.register_client(
        _managed_client(client_id="c1", redirect_uris=["https://example.com/cb"])
    )
    api2.register_client(
        _managed_client(client_id="c2", redirect_uris=["https://example.com/cb"])
    )

    req1 = next(req for req, _ in httpserver.log if req.path == REGISTER_PATH)
    req2 = next(req for req, _ in httpserver_ipv4.log if req.path == REGISTER_PATH)
    assert req1.headers["Authorization"] == "Bearer token-1"
    assert req2.headers["Authorization"] == "Bearer token-2"
    assert api1.url != api2.url


#
# lifecycle
#


def test_context_manager_closes_client(httpserver: HTTPServer) -> None:
    with _make_api(httpserver, initial_access_token="initial-token") as api:
        assert not api._client.is_closed
    assert api._client.is_closed


#
# hooks
#


def test_pre_hooks_includes_metrics(httpserver: HTTPServer) -> None:
    api = _make_api(httpserver, initial_access_token="initial-token")

    assert len(api._hooks.pre_hooks) >= 1


def test_custom_hooks_appended_after_builtin(httpserver: HTTPServer) -> None:
    custom_hook = MagicMock()

    api = KeycloakApi(
        url=httpserver.url_for(""),
        initial_access_token="initial-token",
        hooks=Hooks(pre_hooks=[custom_hook]),
        timeout=5,
    )

    assert custom_hook in api._hooks.pre_hooks
    # built-in: metrics, request_log, latency_start = 3, + 1 custom = 4
    assert len(api._hooks.pre_hooks) == 4


#
# require_https (SSRF guard)
#


def test_require_https_rejects_plain_http() -> None:
    with pytest.raises(ValueError, match="must use https://"):
        KeycloakApi(
            url="http://keycloak.example.com",
            initial_access_token="initial-token",
            require_https=True,
        )


def test_require_https_allows_https() -> None:
    api = KeycloakApi(
        url="https://keycloak.example.com",
        initial_access_token="initial-token",
        require_https=True,
    )
    assert api.url == "https://keycloak.example.com"


def test_require_https_defaults_to_false(httpserver: HTTPServer) -> None:
    # httpserver only serves plain http:// - this must not raise without require_https.
    _make_api(httpserver, initial_access_token="initial-token")


# Fetching and updating a managed client


def test_get_client_uses_registration_access_token(
    httpserver: HTTPServer,
) -> None:
    api = _make_api(httpserver, initial_access_token="initial-token")
    get_path = f"{REGISTER_PATH}/my-client"
    httpserver.expect_request(get_path, method="GET").respond_with_json(
        {
            "clientId": "my-client",
            "redirectUris": ["https://example.com/callback"],
        }
    )

    result = api.get_client(
        client_id="my-client", registration_access_token="reg-token"
    )

    request = next(req for req, _ in httpserver.log if req.path == get_path)
    assert request.headers["Authorization"] == "Bearer reg-token"
    assert result.client_id == "my-client"


def test_update_client_returns_rotated_token(httpserver: HTTPServer) -> None:
    api = _make_api(httpserver, initial_access_token="initial-token")
    update_path = f"{REGISTER_PATH}/my-client"
    httpserver.expect_request(update_path, method="PUT").respond_with_json(
        {
            "clientId": "my-client",
            "redirectUris": ["https://example.com/callback", "https://example.com/cb2"],
            "registrationAccessToken": "new-reg-token",
        }
    )

    result = api.update_client(
        client_id="my-client",
        registration_access_token="old-reg-token",
        data=_managed_client(
            client_id="my-client",
            redirect_uris=[
                "https://example.com/callback",
                "https://example.com/cb2",
            ],
        ),
    )

    request = next(req for req, _ in httpserver.log if req.path == update_path)
    assert request.headers["Authorization"] == "Bearer old-reg-token"
    assert result.registration_access_token == "new-reg-token"


def test_update_client_400_raises_bad_request_error_with_response_body(
    httpserver: HTTPServer,
) -> None:
    """A 400 on update means Keycloak rejected a submitted field value.

    Unlike register, "clientId already in use" makes no sense here (the
    client already exists under that id), so surface Keycloak's own error
    body, which names the offending field, instead.
    """
    api = _make_api(httpserver, initial_access_token="initial-token")
    update_path = f"{REGISTER_PATH}/my-client"
    httpserver.expect_request(update_path, method="PUT").respond_with_json(
        {
            "error": "invalid_client_metadata",
            "error_description": "Invalid redirect uri",
            "registrationAccessToken": "fake-registration-token",
            "secret": "fake-client-secret",
        },
        status=400,
    )

    with pytest.raises(KeycloakBadRequestError) as exc_info:
        api.update_client(
            client_id="my-client",
            registration_access_token="old-reg-token",
            data=_managed_client(client_id="my-client"),
        )

    message = str(exc_info.value)
    assert "my-client" in message
    assert "Invalid redirect uri" in message
    assert "fake-registration-token" not in message
    assert "fake-client-secret" not in message


def test_update_client_non_400_error_passes_through_unchanged(
    httpserver: HTTPServer,
) -> None:
    api = _make_api(httpserver, initial_access_token="initial-token")
    update_path = f"{REGISTER_PATH}/my-client"
    httpserver.expect_request(update_path, method="PUT").respond_with_data(status=401)

    with pytest.raises(httpx2.HTTPStatusError) as exc_info:
        api.update_client(
            client_id="my-client",
            registration_access_token="old-reg-token",
            data=_managed_client(client_id="my-client"),
        )
    assert exc_info.value.response.status_code == 401
