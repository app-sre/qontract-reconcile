"""Wire-format models and a thin httpx2-based raw client for the Keycloak API.

RawClientRepresentation uses pydantic `Field(alias=...)` with `serialize_by_alias=True`
so the Python side stays snake_case while the wire format matches Keycloak's camelCase
`ClientRepresentation` JSON exactly (`clientId`, `redirectUris`, ...). It is a plain
mirror of that JSON shape and nothing else - no folding, no business defaults. Typed,
business-facing views built on top of it (e.g. attribute-folding for OIDC fields Keycloak
carries inside `attributes`) live in qontract_utils.keycloak_api.models instead.

RawKeycloakClient owns the URLs/paths and the JSON<->pydantic (de)serialization for each
operation. It has no business logic, no hooks, no retries - it's handed an already
authenticated/configured httpx2.Client by
qontract_utils.keycloak_api.client.KeycloakApi, which owns that client's lifecycle
(construction, close()).
"""

from __future__ import annotations

import httpx2
from pydantic import BaseModel, ConfigDict, Field, ValidationError


class _KeycloakErrorResponse(BaseModel):
    """Only the diagnostic fields of a Keycloak error, excluding credentials."""

    error: str | None = None
    error_description: str | None = None


def _raise_for_status(response: httpx2.Response) -> None:
    """Include Keycloak's error fields while preserving HTTP status handling."""
    try:
        response.raise_for_status()
    except httpx2.HTTPStatusError as error:
        try:
            details = _KeycloakErrorResponse.model_validate_json(response.content)
        except ValidationError:
            raise error from None
        if not (details.error or details.error_description):
            raise
        msg = (
            f"{error}\nKeycloak response: {details.model_dump_json(exclude_none=True)}"
        )
        raise httpx2.HTTPStatusError(
            msg, request=error.request, response=error.response
        ) from error


class RawProtocolMapperRepresentation(BaseModel):
    """Wire-level Keycloak protocol mapper, including its server-owned ID."""

    model_config = ConfigDict(
        populate_by_name=True, serialize_by_alias=True, frozen=True
    )

    id: str | None = None
    name: str
    protocol: str = "openid-connect"
    protocol_mapper: str = Field(alias="protocolMapper")
    config: dict[str, str]


class RawClientRepresentation(BaseModel):
    """Wire-level mirror of Keycloak's `ClientRepresentation` JSON.

    Keycloak's client-registration endpoint (POST/GET/PUT
    `/clients-registrations/default`) accepts and returns this exact shape for
    register, get, and update alike, so a single type covers all three.
    """

    model_config = ConfigDict(
        populate_by_name=True, serialize_by_alias=True, frozen=True
    )

    # server-owned / response-only - never set by a caller building a request
    id: str | None = None
    secret: str | None = None
    registration_access_token: str | None = Field(
        default=None, alias="registrationAccessToken"
    )
    not_before: int | None = Field(default=None, alias="notBefore")

    client_id: str = Field(alias="clientId")
    name: str | None = None
    protocol: str = "openid-connect"
    enabled: bool | None = None
    surrogate_auth_required: bool | None = Field(
        default=None, alias="surrogateAuthRequired"
    )
    client_authenticator_type: str | None = Field(
        default=None, alias="clientAuthenticatorType"
    )
    redirect_uris: list[str] = Field(default_factory=list, alias="redirectUris")
    web_origins: list[str] | None = Field(default=None, alias="webOrigins")
    root_url: str | None = Field(default=None, alias="rootUrl")
    base_url: str | None = Field(default=None, alias="baseUrl")
    admin_url: str | None = Field(default=None, alias="adminUrl")
    public_client: bool | None = Field(default=None, alias="publicClient")
    bearer_only: bool | None = Field(default=None, alias="bearerOnly")
    consent_required: bool | None = Field(default=None, alias="consentRequired")
    standard_flow_enabled: bool | None = Field(
        default=None, alias="standardFlowEnabled"
    )
    implicit_flow_enabled: bool | None = Field(
        default=None, alias="implicitFlowEnabled"
    )
    direct_access_grants_enabled: bool | None = Field(
        default=None, alias="directAccessGrantsEnabled"
    )
    service_accounts_enabled: bool | None = Field(
        default=None, alias="serviceAccountsEnabled"
    )
    frontchannel_logout: bool | None = Field(default=None, alias="frontchannelLogout")
    full_scope_allowed: bool | None = Field(default=None, alias="fullScopeAllowed")
    always_display_in_console: bool | None = Field(
        default=None, alias="alwaysDisplayInConsole"
    )
    node_re_registration_timeout: int | None = Field(
        default=None, alias="nodeReRegistrationTimeout"
    )
    default_client_scopes: list[str] | None = Field(
        default=None, alias="defaultClientScopes"
    )
    optional_client_scopes: list[str] | None = Field(
        default=None, alias="optionalClientScopes"
    )
    protocol_mappers: list[RawProtocolMapperRepresentation] | None = Field(
        default=None, alias="protocolMappers"
    )
    default_roles: list[str] | None = Field(default=None, alias="defaultRoles")
    authentication_flow_binding_overrides: dict[str, str] | None = Field(
        default=None, alias="authenticationFlowBindingOverrides"
    )

    # Keycloak's generic string-to-string map. Any typed, folded view of specific
    # keys within it belongs in qontract_utils.keycloak_api.models, not here. Kept
    # Optional (not default_factory=dict) so a request that has nothing to fold
    # omits the key entirely rather than sending an explicit empty map - Keycloak's
    # client-registration PUT merges by omitted key, not by empty-vs-absent value.
    attributes: dict[str, str] | None = None


class RawKeycloakClient:
    """Thin httpx2-based Keycloak client - request building and pydantic (de)serialization only."""

    # Keycloak's browser error-page texts that settle a client's existence
    # (verified against RHBK 26 / auth.redhat.com). Only these exact texts
    # count as evidence - any other response raises instead, so an
    # unavailable or unrecognizable probe is never mistaken for a verified
    # answer.
    CLIENT_NOT_FOUND_TEXT = "Client not found"
    REDIRECT_URI_REJECTED_TEXT = "Invalid parameter: redirect_uri"

    # Placeholder redirect for the existence probe: syntactically valid (an
    # invalid one would make Keycloak reject redirect_uri before the client
    # lookup) but guaranteed to match no client's registered redirects
    # (.invalid TLD, RFC 2606).
    PROBE_REDIRECT_URI = "https://client-existence-probe.invalid/callback"

    def __init__(self, client: httpx2.Client) -> None:
        self._client = client

    def register_client(self, data: RawClientRepresentation) -> RawClientRepresentation:
        """Register a new client via Keycloak's dynamic registration endpoint.

        Authenticated with whatever bearer token is already set as the default
        Authorization header on the underlying httpx2.Client.
        """
        response = self._client.post(
            "/clients-registrations/default",
            json=data.model_dump(mode="json", exclude_none=True),
        )
        _raise_for_status(response)
        return RawClientRepresentation.model_validate(response.json())

    def get_client(
        self, *, client_id: str, registration_access_token: str
    ) -> RawClientRepresentation:
        """Fetch a client's current representation.

        Does NOT rotate the registration access token - safe to call repeatedly
        with the same token.
        """
        response = self._client.get(
            f"/clients-registrations/default/{client_id}",
            headers={"Authorization": f"Bearer {registration_access_token}"},
        )
        _raise_for_status(response)
        return RawClientRepresentation.model_validate(response.json())

    def update_client(
        self,
        *,
        client_id: str,
        registration_access_token: str,
        data: RawClientRepresentation,
    ) -> RawClientRepresentation:
        """Update a client's representation.

        Rotates the registration access token - the response's
        registration_access_token is a NEW token; the one passed in for auth
        becomes invalid immediately once this call succeeds.
        """
        response = self._client.put(
            f"/clients-registrations/default/{client_id}",
            json=data.model_dump(mode="json", exclude_none=True),
            headers={"Authorization": f"Bearer {registration_access_token}"},
        )
        _raise_for_status(response)
        return RawClientRepresentation.model_validate(response.json())

    def delete_client(self, *, client_id: str, registration_access_token: str) -> None:
        response = self._client.delete(
            f"/clients-registrations/default/{client_id}",
            headers={"Authorization": f"Bearer {registration_access_token}"},
        )
        _raise_for_status(response)

    def client_exists(self, client_id: str) -> bool:
        """Probe whether a client exists via the public browser authorize endpoint.

        Needs no credentials: with a syntactically valid but unregistered
        redirect_uri, Keycloak rejects an existing client with 'Invalid
        parameter: redirect_uri' (or renders the login page / redirects for
        permissive redirect configs) and a missing client with the 'Client
        not found' error page.

        Only interpretable outcomes return a verdict. Any other response -
        an unavailable endpoint (e.g. 503), an unrecognized error page -
        raises httpx2.HTTPStatusError, so a failed probe is never mistaken
        for a verified answer.
        """
        response = self._client.get(
            "/protocol/openid-connect/auth",
            params={
                "client_id": client_id,
                "response_type": "code",
                "redirect_uri": self.PROBE_REDIRECT_URI,
            },
        )
        if response.status_code == httpx2.codes.BAD_REQUEST:
            if self.CLIENT_NOT_FOUND_TEXT in response.text:
                return False
            if self.REDIRECT_URI_REJECTED_TEXT in response.text:
                return True
        elif response.is_success or response.is_redirect:
            # Keycloak proceeded past client resolution - a missing client
            # always yields the 'Client not found' error page instead.
            return True
        response.raise_for_status()
        raise httpx2.HTTPStatusError(
            f"Keycloak authorize-endpoint existence probe for client "
            f"{client_id!r} returned an uninterpretable response "
            f"({response.status_code})",
            request=response.request,
            response=response,
        )
