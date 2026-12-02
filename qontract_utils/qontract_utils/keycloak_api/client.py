"""Keycloak API client with hook system.

Following ADR-014 (Three-Layer Architecture) - Layer 1: Pure Communication.
This module provides a stateless API client with support for metrics and
logging via hooks (ADR-006), on top of the wire-format models in _raw_client.py.
"""

from __future__ import annotations

import contextvars
import time
from dataclasses import dataclass
from typing import Self

import httpx2
import structlog
from prometheus_client import Counter, Histogram

from qontract_utils.hooks import Hooks, invoke_with_hooks, with_hooks
from qontract_utils.keycloak_api._raw_client import RawKeycloakClient
from qontract_utils.keycloak_api.models import ManagedKeycloakClient
from qontract_utils.metrics import DEFAULT_BUCKETS_EXTERNAL_API
from qontract_utils.user_agent import DEFAULT_USER_AGENT

logger = structlog.get_logger(__name__)

TIMEOUT = 30.0
MAX_RETRIES = 3


class KeycloakBadRequestError(Exception):
    """Keycloak rejected a client-registration request with 400 Bad Request."""


class KeycloakDeleteUnauthorizedError(Exception):
    """Keycloak refused a client delete with 401 while the client still exists.

    A stale registration access token (rotated, or invalidated by an IdP
    migration) is the usual cause. The client was NOT deleted - treating
    this as deleted would orphan it.
    """


# Prometheus metrics
keycloak_request = Counter(
    "qontract_reconcile_external_api_keycloak_requests_total",
    "Total number of Keycloak API requests",
    ["method", "verb"],
)

keycloak_request_duration = Histogram(
    "qontract_reconcile_external_api_keycloak_request_duration_seconds",
    "Keycloak API request duration in seconds",
    ["method", "verb"],
    buckets=DEFAULT_BUCKETS_EXTERNAL_API,
)

# Local storage for latency tracking (tuple stack to support nested calls)
_latency_tracker: contextvars.ContextVar[tuple[float, ...]] = contextvars.ContextVar(
    f"{__name__}.latency_tracker", default=()
)


@dataclass(frozen=True)
class KeycloakApiCallContext:
    """Context information passed to API call hooks.

    Attributes:
        method: API method name (e.g., "clients.register")
        verb: HTTP verb (e.g., "POST")
        url: Keycloak realm base URL (identifies which realm was called)
    """

    method: str
    verb: str
    url: str


def _metrics_hook(context: KeycloakApiCallContext) -> None:
    """Built-in Prometheus metrics hook."""
    keycloak_request.labels(context.method, context.verb).inc()


def _latency_start_hook(_context: KeycloakApiCallContext) -> None:
    """Built-in hook to start latency measurement."""
    _latency_tracker.set((*_latency_tracker.get(), time.perf_counter()))


def _latency_end_hook(context: KeycloakApiCallContext) -> None:
    """Built-in hook to record latency measurement."""
    stack = _latency_tracker.get()
    if not stack:
        return
    start_time = stack[-1]
    _latency_tracker.set(stack[:-1])
    duration = time.perf_counter() - start_time
    keycloak_request_duration.labels(context.method, context.verb).observe(duration)


def _request_log_hook(context: KeycloakApiCallContext) -> None:
    """Built-in hook for logging API requests."""
    logger.debug(
        "API request", method=context.method, verb=context.verb, url=context.url
    )


@with_hooks(
    hooks=Hooks(
        pre_hooks=[
            _metrics_hook,
            _request_log_hook,
            _latency_start_hook,
        ],
        post_hooks=[_latency_end_hook],
    )
)
class KeycloakApi:
    """Stateless Keycloak API client with hook system.

    Covers registering, fetching, updating, and deleting clients via Keycloak's
    dynamic client registration endpoint.

    Each instance owns its own httpx2.Client - use as a context manager (or call
    close()) to release its underlying HTTP connection when done.

    Hook System (ADR-006):
    - Always includes built-in hooks (metrics, logging, latency)
    - Supports additional custom hooks via hooks parameter
    - Hooks receive KeycloakApiCallContext with method, verb, url
    """

    # Set by @with_hooks decorator
    _hooks: Hooks

    def __init__(
        self,
        url: str,
        initial_access_token: str,
        hooks: Hooks | None = None,
        timeout: float = TIMEOUT,
        max_retries: int = MAX_RETRIES,
        user_agent: str = DEFAULT_USER_AGENT,
        *,
        require_https: bool = False,
        proxy: str | None = None,
    ) -> None:
        """Initialize the Keycloak API client.

        Args:
            url: Keycloak realm base URL (e.g., "https://sso.redhat.com/auth/realms/x")
            initial_access_token: static per-realm bearer token used to register clients
            timeout: API request timeout in seconds (default: 30)
            max_retries: number of transport-level retries for failed requests (default: 3)
            user_agent: User-Agent header sent with every request. Defaults to
                identifying qontract-utils itself; callers embedded in a larger
                service should pass their own app name/version instead.
            hooks: Optional custom hooks to merge with built-in hooks. Not read here -
                @with_hooks intercepts and merges it into self._hooks before this body runs.
            require_https: If True, reject non-https:// URLs (raises ValueError).
                Opt-in (default False) so the existing OCM-driven sso_client callers and
                httpserver-based tests (which serve plain HTTP) are unaffected. Callers
                that pass a tenant-supplied Keycloak instance URL should set this to True
                as an SSRF guard. Redirect-following needs no separate guard: httpx2.Client
                already defaults to follow_redirects=False.
            proxy: Optional proxy URL used for this client's requests only (e.g.
                "http://squid.corp.redhat.com:3128"), instead of process-wide
                HTTPS_PROXY variables. None connects directly.
        """
        _ = hooks
        if require_https and not url.startswith("https://"):
            msg = f"Keycloak instance URL must use https://: {url}"
            raise ValueError(msg)
        self.url = url
        # An empty initial_access_token must not produce an Authorization
        # header at all: 'Bearer ' (trailing space) is rejected by the HTTP
        # layer, and issuer-only clients (managed-sso-client's throwaway
        # delete client) authenticate per call with registration access
        # tokens instead. The browser authorize endpoint used by
        # client_exists needs no credentials either way.
        headers = {"User-Agent": user_agent}
        if initial_access_token:
            headers["Authorization"] = f"Bearer {initial_access_token}"
        self._client = httpx2.Client(
            base_url=url,
            headers=headers,
            timeout=timeout,
            follow_redirects=False,
            transport=httpx2.HTTPTransport(retries=max_retries, proxy=proxy),
        )
        self._raw = RawKeycloakClient(self._client)

    def close(self) -> None:
        """Close the underlying HTTP client."""
        self._client.close()

    def __enter__(self) -> Self:
        return self

    def __exit__(self, *args: object) -> None:
        self.close()

    @invoke_with_hooks(
        lambda self: KeycloakApiCallContext(
            method="clients.register", verb="POST", url=self.url
        )
    )
    def register_client(self, data: ManagedKeycloakClient) -> ManagedKeycloakClient:
        """Register a new client via Keycloak's dynamic registration endpoint.

        Authenticated with whatever bearer token is already set as the default
        Authorization header on the underlying httpx2.Client (the realm's
        initial access token).
        """
        try:
            raw = self._raw.register_client(data.to_raw())
        except httpx2.HTTPStatusError as e:
            if e.response.status_code != httpx2.codes.BAD_REQUEST:
                raise
            msg = (
                f"Keycloak rejected registration of client {data.client_id!r} with "
                "400 Bad Request; the most common cause is that this clientId is "
                f"already registered on Keycloak. {e}"
            )
            raise KeycloakBadRequestError(msg) from e
        return ManagedKeycloakClient.from_raw(raw)

    @invoke_with_hooks(
        lambda self: KeycloakApiCallContext(
            method="clients.delete", verb="DELETE", url=self.url
        )
    )
    def delete_client(self, client_id: str, registration_access_token: str) -> None:
        """Delete a registered client; idempotent for clients that are gone.

        Uses the per-client registration_access_token returned at registration time,
        not the realm's initial_access_token used for registration.

        Keycloak's clients-registrations endpoint answers 401 both when the
        registration access token is invalid AND when the client no longer
        exists - a deleted client's registration token can never validate,
        so Keycloak never gets far enough to answer 404 for it. The two
        cases are indistinguishable from the status code alone, so on 401
        the public authorize endpoint is probed (client_exists) to tell
        them apart:

        - client gone (404, or 401 + probe says gone): return without
          error - deleting an already-deleted client is a no-op.
        - client exists: raise KeycloakDeleteUnauthorizedError - the
          registration access token is stale and the delete must NOT be
          treated as done.
        """
        try:
            self._raw.delete_client(
                client_id=client_id, registration_access_token=registration_access_token
            )
        except httpx2.HTTPStatusError as e:
            if e.response.status_code == httpx2.codes.NOT_FOUND:
                logger.info(f"Keycloak client {client_id!r} is already deleted (404)")
                return
            if e.response.status_code != httpx2.codes.UNAUTHORIZED:
                raise
            if self.client_exists(client_id):
                msg = (
                    f"Keycloak refused to delete client {client_id!r} with 401 "
                    "Unauthorized while the client still exists (verified via "
                    "the realm's public OIDC authorize endpoint): the "
                    "registration access token is invalid - most likely rotated "
                    "or invalidated by an IdP migration. The client was NOT "
                    "deleted. Delete the client in Keycloak manually or restore "
                    "a valid registration access token, then re-run."
                )
                raise KeycloakDeleteUnauthorizedError(msg) from e
            logger.info(
                f"Keycloak client {client_id!r} is already deleted "
                "(401, confirmed gone via the authorize endpoint)"
            )

    @invoke_with_hooks(
        lambda self: KeycloakApiCallContext(
            method="clients.exists", verb="GET", url=self.url
        )
    )
    def client_exists(self, client_id: str) -> bool:
        """Check whether a client exists, without needing any credentials.

        Probes the public browser authorize endpoint - see
        RawKeycloakClient.client_exists for the response discrimination.
        Raises httpx2.HTTPStatusError when the probe itself fails or returns
        an uninterpretable response, so callers never mistake a failed probe
        for a verified answer.
        """
        return self._raw.client_exists(client_id)

    @invoke_with_hooks(
        lambda self: KeycloakApiCallContext(
            method="clients.get", verb="GET", url=self.url
        )
    )
    def get_client(
        self, client_id: str, registration_access_token: str
    ) -> ManagedKeycloakClient:
        """Fetch a client's current live representation from Keycloak.

        Uses the per-client registration_access_token, not the realm's
        initial_access_token. Does not rotate the token.
        """
        raw = self._raw.get_client(
            client_id=client_id, registration_access_token=registration_access_token
        )
        return ManagedKeycloakClient.from_raw(raw)

    @invoke_with_hooks(
        lambda self: KeycloakApiCallContext(
            method="clients.update", verb="PUT", url=self.url
        )
    )
    def update_client(
        self,
        client_id: str,
        registration_access_token: str,
        data: ManagedKeycloakClient,
    ) -> ManagedKeycloakClient:
        """Update a client's representation in place.

        Uses the per-client registration_access_token, not the realm's
        initial_access_token. Rotates the registration access token - the caller
        MUST persist the returned representation's new token; the one passed in
        for auth becomes invalid immediately once this call succeeds.
        """
        try:
            raw = self._raw.update_client(
                client_id=client_id,
                registration_access_token=registration_access_token,
                data=data.to_raw(),
            )
        except httpx2.HTTPStatusError as e:
            if e.response.status_code != httpx2.codes.BAD_REQUEST:
                raise
            msg = (
                f"Keycloak rejected the update of client {client_id!r} with 400 "
                f"Bad Request. {e}"
            )
            raise KeycloakBadRequestError(msg) from e
        return ManagedKeycloakClient.from_raw(raw)
