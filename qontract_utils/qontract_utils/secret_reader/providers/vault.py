"""HashiCorp Vault secret backend using python-hvac.

Implements SecretBackend interface for Vault KV v2 secrets engine.

Features:
- AppRole authentication (role_id + secret_id)
- Kubernetes authentication (service account token)
- Auto-refresh of authentication token (background thread)
- KV v2 version support (read specific versions or latest)
- Thread-safe operations
"""

import contextvars
import pathlib
import threading
import time
from dataclasses import dataclass
from typing import Any

import hvac
import structlog
from hvac.exceptions import Forbidden, InvalidPath, InvalidRequest
from prometheus_client import Counter, Histogram
from pydantic import BaseModel

from qontract_utils.hooks import (
    NO_RETRY_CONFIG,
    Hooks,
    RetryConfig,
    invoke_with_hooks,
    with_hooks,
)
from qontract_utils.metrics import DEFAULT_BUCKETS_EXTERNAL_API
from qontract_utils.secret_reader.base import (
    Secret,
    SecretAccessForbiddenError,
    SecretBackend,
    SecretBackendError,
    SecretNotFoundError,
)

logger = structlog.get_logger(__name__)


def _should_retry_vault(exc: Exception) -> bool:
    """Return True if exception should be retried, False if it should fail instantly."""
    # Do not retry on Forbidden (403), as it typically means token expired or policy denied access.
    # Do not retry on InvalidRequest (400), as it typically means the request is malformed or invalid.
    return not isinstance(exc, (Forbidden, InvalidRequest))


SHORT_RETRY_CONFIG = RetryConfig(
    on=_should_retry_vault,
    attempts=3,
    wait_initial=1.0,
    wait_max=2.0,
)


VAULT_READ_RETRY_CONFIG = RetryConfig(
    on=_should_retry_vault,
    attempts=3,
    timeout=15.0,
    wait_max=2.0,
)

# KV secrets engine versions
KV_VERSION_1 = 1
KV_VERSION_2 = 2

# "sudo" is a modifier, not a standalone grant - it only matters paired with
# create/update on a root-protected path, and by itself authorizes nothing.
# Including it here would misreport a read+sudo-only policy as writable.
_WRITE_CAPABILITIES = frozenset({"create", "update", "root"})

# Kubernetes service account token path (standard location in K8s pods)
DEFAULT_KUBE_SA_TOKEN_PATH = "/var/run/secrets/kubernetes.io/serviceaccount/token"  # ruff: ignore[hardcoded-password-string]


class VaultSecret(BaseModel):
    kv_version: int
    mount_point: str
    read_path: str


class VaultSecretBackendSettings(BaseModel):
    server: str
    role_id: str | None = None
    secret_id: str | None = None
    kube_auth_role: str | None = None
    kube_auth_mount: str = "kubernetes"
    kube_sa_token_path: str = DEFAULT_KUBE_SA_TOKEN_PATH
    auto_refresh: bool = True


@dataclass(frozen=True)
class VaultApiCallContext:
    """Context information passed to API call hooks.

    Attributes:
        method: API method name (e.g., "schedules.get")
        id: Vault server
        path: Secret path (None for auth calls)
        mount_point: KV mount point (None for auth calls)
    """

    method: str
    id: str
    path: str | None = None
    mount_point: str | None = None


# Slow request threshold
DEFAULT_SLOW_REQUEST_THRESHOLD = 2.0

# Prometheus metrics
vault_request = Counter(
    # Following naming convention (qontract_reconcile_external_api_<component>_requests_total) to
    # automatically include this metric in dashboards
    "qontract_reconcile_external_api_vault_requests_total",
    "Total number of Vault API requests",
    ["method", "server"],
)

vault_request_duration = Histogram(
    "qontract_reconcile_external_api_vault_request_duration_seconds",
    "Vault API request duration in seconds",
    ["method", "server"],
    buckets=DEFAULT_BUCKETS_EXTERNAL_API,
)

# Local storage for latency tracking (tuple stack to support nested calls)
_latency_tracker: contextvars.ContextVar[tuple[float, ...]] = contextvars.ContextVar(
    f"{__name__}.latency_tracker", default=()
)


def _metrics_hook(context: VaultApiCallContext) -> None:
    """Built-in Prometheus metrics hook.

    Records all API calls with method and server labels.
    """
    vault_request.labels(context.method, context.id).inc()


def _latency_start_hook(_context: VaultApiCallContext) -> None:
    """Built-in hook to start latency measurement.

    Pushes the start time onto the stack to support nested calls.
    """
    _latency_tracker.set((*_latency_tracker.get(), time.perf_counter()))


def _latency_end_hook(context: VaultApiCallContext) -> None:
    """Built-in hook to record latency measurement.

    Pops the most recent start time from the stack and records duration.
    """
    stack = _latency_tracker.get()
    start_time = stack[-1]
    _latency_tracker.set(stack[:-1])
    duration = time.perf_counter() - start_time
    vault_request_duration.labels(context.method, context.id).observe(duration)


def _request_log_hook(context: VaultApiCallContext) -> None:
    """Built-in hook for logging API requests."""
    logger.debug("API request", method=context.method)


def _slow_request_hook(context: VaultApiCallContext) -> None:
    """Log slow Vault requests as warnings.

    Reads duration from latency tracker (must run BEFORE _latency_end_hook).
    Logs warning if request took longer than DEFAULT_SLOW_REQUEST_THRESHOLD.
    Omits path/mount_point fields when None (e.g., auth calls).
    """
    stack = _latency_tracker.get()
    if not stack:
        return
    start_time = stack[-1]
    duration = time.perf_counter() - start_time
    if duration <= DEFAULT_SLOW_REQUEST_THRESHOLD:
        return

    # Build structured log fields, omitting None values
    log_fields: dict[str, str | float] = {}
    if context.path:
        log_fields["path"] = context.path
    if context.mount_point:
        log_fields["mount_point"] = context.mount_point

    logger.warning(
        "Slow Vault request",
        method=context.method,
        server=context.id,
        duration=f"{duration:.1f}s",
        threshold=f"{DEFAULT_SLOW_REQUEST_THRESHOLD:.1f}s",
        **log_fields,
    )


@with_hooks(
    hooks=Hooks(
        pre_hooks=[
            _metrics_hook,
            _request_log_hook,
            _latency_start_hook,
        ],
        post_hooks=[
            # slow request hook must run before latency end hook to access duration
            _slow_request_hook,
            _latency_end_hook,
        ],
    )
)
class VaultSecretBackend(SecretBackend):
    """HashiCorp Vault secret backend using python-hvac.

    Supports both AppRole and Kubernetes authentication. Auto-refreshes
    auth token every 10 minutes in background thread.

    Reads from Vault KV v2 secrets engine with version support.

    Args:
        settings: Vault secret backend settings
        hooks: Optional custom hooks to merge with built-in hooks.
            Built-in hooks (metrics, logging, latency) are automatically included.

    Raises:
        ValueError: If neither AppRole nor K8s auth credentials provided
        SecretBackendError: If Vault authentication fails

    Example:
        # AppRole auth
        backend = VaultSecretBackend(
            settings=VaultSecretBackendSettings(
                server="https://vault.example.com",
                role_id="my-role-id",
                secret_id="my-secret-id",
            )
        )

        # Kubernetes auth
        backend = VaultSecretBackend(
            settings=VaultSecretBackendSettings(
                server="https://vault.example.com",
                kube_auth_role="qontract-api",
            )
        )

        # Read secret
        token = backend.read("slack/workspace-1/token")

        # Read specific version
        old_token = backend.read("slack/workspace-1/token", version=3)

        # Read structured secret
        access_key = backend.read("aws/account1/creds", field="access_key_id")
    """

    # Set by @with_hooks decorator
    _hooks: Hooks

    def __init__(
        self,
        settings: VaultSecretBackendSettings,
        hooks: Hooks | None = None,  # ruff: ignore[unused-method-argument] - Handled by @with_hooks decorator
    ) -> None:
        """Initialize Vault secret backend.

        Args:
            settings: Vault secret backend settings
            hooks: Optional custom hooks to merge with built-in hooks
        """
        self._settings = settings
        self._client = hvac.Client(url=settings.server, timeout=10)
        self._kv_version_cache: dict[str, int] = {}  # Cache KV version per mount point
        self._auth_lock = threading.Lock()  # Lock for authentication operations
        self._closed = False
        self._refresh_interval = 300  # 5 minutes

        # Initial authentication
        self._authenticate()

        # Start auto-refresh thread
        if settings.auto_refresh:
            self._refresh_thread = threading.Thread(
                target=self._auto_refresh_loop, daemon=True
            )
            self._refresh_thread.start()

    @property
    def url(self) -> str:
        """Vault server URL."""
        return self._settings.server

    @invoke_with_hooks(
        lambda self: VaultApiCallContext(
            method="auth.approle.login", id=self._settings.server
        )
    )
    def _approle_login(self) -> None:
        """Perform AppRole authentication API call."""
        self._client.auth.approle.login(
            role_id=self._settings.role_id,
            secret_id=self._settings.secret_id,
        )

    @invoke_with_hooks(
        lambda self: VaultApiCallContext(
            method="auth.kubernetes.login", id=self._settings.server
        )
    )
    def _kube_login(self, jwt: str) -> None:
        """Perform Kubernetes authentication API call."""
        self._client.auth.kubernetes.login(
            role=self._settings.kube_auth_role,
            jwt=jwt,
            mount_point=self._settings.kube_auth_mount,
        )

    @invoke_with_hooks(
        lambda self: VaultApiCallContext(
            method="auth.token.renew_self", id=self._settings.server
        ),
        retry_config=SHORT_RETRY_CONFIG,
    )
    def _renew_self(self) -> None:
        """Perform token renewal API call."""
        self._client.auth.token.renew_self()

    def _authenticate(self) -> None:
        """Authenticate with Vault using AppRole or Kubernetes auth.

        Raises:
            ValueError: If no auth credentials provided
            SecretBackendError: If authentication fails
        """
        if self._settings.role_id and self._settings.secret_id:
            # AppRole authentication
            logger.debug("Authenticating to Vault using AppRole")
            self._approle_login()
        elif self._settings.kube_auth_role:
            # Kubernetes authentication
            logger.debug("Authenticating to Vault using Kubernetes auth")
            jwt = pathlib.Path(self._settings.kube_sa_token_path).read_text(
                encoding="utf-8"
            )
            self._kube_login(jwt)
        else:
            msg = (
                f"[{self._settings.server}] Must provide either AppRole credentials (role_id + secret_id) "
                "or Kubernetes auth credentials (kube_auth_role)"
            )
            raise ValueError(msg)

        # Verify authentication succeeded
        if not self._client.is_authenticated():
            raise SecretBackendError(
                f"[{self._settings.server}] Vault authentication failed"
            )

        logger.info("Successfully authenticated to Vault", server=self._settings.server)

    @invoke_with_hooks(
        lambda self, mount_point: VaultApiCallContext(
            method="sys.internal_ui_mounts",
            id=self._settings.server,
            mount_point=mount_point,
        ),
        retry_config=NO_RETRY_CONFIG,
    )
    def _read_mount_info(self, mount_point: str) -> dict[str, Any]:
        """Read mount info via the low-privilege sys/internal/ui/mounts endpoint.

        This is what Vault's own CLI (`vault kv get/put`) uses to auto-detect KV
        version, specifically because it requires only baseline read access - unlike
        secrets.kv.v2.read_configuration, which requires the mount's `config`
        capability. That capability is often NOT granted even to tokens with full
        read/write/list access to the actual secret data, which would cause KV v2
        mounts to be misdetected as v1 on a Forbidden response. hvac has no dedicated
        wrapper for this endpoint, so it's called via the generic adapter.

        Note: NO_RETRY_CONFIG is intentional - this call drives a fast version
        decision, not a resilience-critical read.
        """
        return self._client.adapter.get(f"/v1/sys/internal/ui/mounts/{mount_point}")

    def _compile_vault_secret(self, path: str) -> VaultSecret:
        """Compile a VaultSecret object from the given secret path."""
        mount_point, read_path = path.split("/", 1)
        # Check cache first
        if mount_point in self._kv_version_cache:
            return VaultSecret(
                kv_version=self._kv_version_cache[mount_point],
                mount_point=mount_point,
                read_path=read_path,
            )

        try:
            response = self._read_mount_info(mount_point)
        except Exception as e:
            msg = f"[{self._settings.server}] Failed to determine KV version for mount point '{mount_point}'"
            raise SecretBackendError(msg) from e

        options = response.get("data", {}).get("options") or {}
        kv_version = KV_VERSION_2 if options.get("version") == "2" else KV_VERSION_1

        # Cache the detected version
        self._kv_version_cache[mount_point] = kv_version
        logger.debug(f"Detected KV v{kv_version} for mount point '{mount_point}'")
        return VaultSecret(
            kv_version=kv_version,
            mount_point=mount_point,
            read_path=read_path,
        )

    def _auto_refresh_loop(self) -> None:
        """Background thread to periodically refresh Vault auth token.

        Attempts to renew the current token. If renewal fails, falls back
        to re-authentication to get a fresh token.
        Logs errors but doesn't crash thread to allow recovery.
        """
        while not self._closed:
            time.sleep(self._refresh_interval)
            if not self._closed:
                with self._auth_lock:
                    try:
                        logger.debug("Attempting to renew Vault token")
                        # Try to renew the existing token first to avoid GC churn
                        self._renew_self()
                    except Exception:  # ruff: ignore[blind-except]
                        try:
                            logger.debug("Token renewal failed, re-authenticating")
                            # If renewal fails (e.g. token expired), get a new one
                            self._authenticate()
                        except Exception:
                            # Log error but don't crash thread
                            # Next iteration will try again
                            logger.exception("Failed to refresh Vault token")

    def read(self, secret: Secret) -> str:
        """Read secret from Vault KV.

        Automatically detects KV v1 or v2 based on mount point configuration.

        Args:
            secret: Secret object with path, field, and optional version

        Returns:
            Secret value as string

        Raises:
            SecretNotFoundError: Secret or field not found
            SecretAccessForbiddenError: Access denied to secret
            ValueError: Secret has multiple fields but field not specified

        Examples:
            # Single-field secret (returns the value)
            token = backend.read("slack/workspace-1/token")

            # Multi-field secret (field required)
            access_key = backend.read("aws/account1/creds", field="access_key_id")

            # Specific version (KV v2 only)
            old_token = backend.read("slack/ws1/token", version=3)
        """
        # Read all fields from Vault
        data = self.read_all(secret)

        # Extract field value
        if secret.field:
            if secret.field not in data:
                raise SecretNotFoundError(
                    f"[{self._settings.server}] Field '{secret.field}' not found in secret {secret.path}. "
                    f"Available fields: {list(data.keys())}"
                )
            return data[secret.field]

        # If no field specified and secret has single field, return it
        if len(data) == 1:
            return next(iter(data.values()))

        # Multiple fields but no field specified - error
        msg = (
            f"[{self._settings.server}] Secret {secret.path} has multiple fields {list(data.keys())}. "
            "Specify field parameter to select one."
        )
        raise ValueError(msg)

    @invoke_with_hooks(
        lambda self, path, mount_point: VaultApiCallContext(
            method="secrets.kv.v2.read_secret_version",
            id=self._settings.server,
            path=path,
            mount_point=mount_point,
        ),
        retry_config=VAULT_READ_RETRY_CONFIG,
    )
    def _read_kv_v2_secret(
        self, path: str, mount_point: str, version: int | None
    ) -> dict[str, Any]:
        """Read a KV v2 secret using version 0 for the default latest read."""
        response = self._client.secrets.kv.v2.read_secret_version(
            path=path,
            mount_point=mount_point,
            version=0 if version is None else version,
        )
        return response["data"]["data"]

    @invoke_with_hooks(
        lambda self, path, mount_point: VaultApiCallContext(
            method="secrets.kv.v1.read_secret",
            id=self._settings.server,
            path=path,
            mount_point=mount_point,
        ),
        retry_config=VAULT_READ_RETRY_CONFIG,
    )
    def _read_kv_v1_secret(self, path: str, mount_point: str) -> dict[str, Any]:
        """Read KV v1 secret API call."""
        response = self._client.secrets.kv.v1.read_secret(
            path=path, mount_point=mount_point
        )
        return response["data"]

    def read_all(self, secret: Secret) -> dict[str, Any]:
        """Read all fields from Vault secret.

        Automatically detects KV v1 or v2 based on mount point configuration.

        Args:
            path: Secret path WITHOUT mount prefix
            version: Optional KV v2 version (None or 0 reads latest, ignored for KV v1)

        Returns:
            Dict with all secret fields (field name -> value)

        Raises:
            SecretNotFoundError: Secret not found
            SecretAccessForbiddenError: Access denied to secret

        Example:
            # Read all fields
            creds = backend.read_all("aws/account1/creds")
            # Returns: {"access_key_id": "AKIATEST", "secret_access_key": "secret123"}

            # Read specific version (KV v2 only)
            old_creds = backend.read_all("aws/account1/creds", version=5)
        """
        vault_secret = self._compile_vault_secret(secret.path)

        logger.debug(
            f"Reading all Vault secret fields: path={secret.path}, version={secret.version}, kv_version={vault_secret.kv_version}"
        )

        # Read from Vault (KV v1 or v2)
        # hvac.Client is thread-safe for authenticated operations
        try:
            if vault_secret.kv_version == KV_VERSION_2:
                return self._read_kv_v2_secret(
                    vault_secret.read_path, vault_secret.mount_point, secret.version
                )
            return self._read_kv_v1_secret(
                vault_secret.read_path, vault_secret.mount_point
            )
        except InvalidPath as e:
            raise SecretNotFoundError(
                f"[{self._settings.server}] Secret not found: {secret.path}"
            ) from e
        except Forbidden as e:
            raise SecretAccessForbiddenError(
                f"[{self._settings.server}] Access denied: {secret.path}"
            ) from e

    @invoke_with_hooks(
        lambda self, path, mount_point: VaultApiCallContext(
            method="secrets.kv.v2.create_or_update_secret",
            id=self._settings.server,
            path=path,
            mount_point=mount_point,
        ),
        retry_config=SHORT_RETRY_CONFIG,
    )
    def _write_kv_v2_secret(
        self, path: str, mount_point: str, data: dict[str, str]
    ) -> None:
        """Write KV v2 secret API call."""
        self._client.secrets.kv.v2.create_or_update_secret(
            path=path, mount_point=mount_point, secret=data
        )

    @invoke_with_hooks(
        lambda self, path, mount_point: VaultApiCallContext(
            method="secrets.kv.v1.create_or_update_secret",
            id=self._settings.server,
            path=path,
            mount_point=mount_point,
        ),
        retry_config=SHORT_RETRY_CONFIG,
    )
    def _write_kv_v1_secret(
        self, path: str, mount_point: str, data: dict[str, str]
    ) -> None:
        """Write KV v1 secret API call."""
        self._client.secrets.kv.v1.create_or_update_secret(
            path=path, mount_point=mount_point, secret=data
        )

    def write(
        self, secret: Secret, data: dict[str, str], *, force: bool = False
    ) -> None:
        """Write all fields to a Vault secret path, replacing any existing data.

        Automatically detects KV v1 or v2 based on mount point configuration.
        Skips the write if the current data already matches `data` (avoids
        unnecessary KV version churn on repeated reconciliation runs) unless
        `force=True`.

        Args:
            secret: Secret object identifying the path to write to
            data: Field name -> value mapping to write
            force: Write even if the current data is identical

        Raises:
            SecretAccessForbiddenError: Access denied to secret
        """
        vault_secret = self._compile_vault_secret(secret.path)

        if not force:
            try:
                current_data = (
                    self._read_kv_v2_secret(
                        vault_secret.read_path, vault_secret.mount_point, version=None
                    )
                    if vault_secret.kv_version == KV_VERSION_2
                    else self._read_kv_v1_secret(
                        vault_secret.read_path, vault_secret.mount_point
                    )
                )
            except InvalidPath:
                current_data = None
            except Forbidden as e:
                raise SecretAccessForbiddenError(
                    f"[{self._settings.server}] Access denied: {secret.path}"
                ) from e
            if current_data == data:
                logger.debug(f"Skipping unchanged Vault secret write: {secret.path}")
                return

        logger.debug(
            f"Writing Vault secret: path={secret.path}, kv_version={vault_secret.kv_version}"
        )
        try:
            if vault_secret.kv_version == KV_VERSION_2:
                self._write_kv_v2_secret(
                    vault_secret.read_path, vault_secret.mount_point, data
                )
            else:
                self._write_kv_v1_secret(
                    vault_secret.read_path, vault_secret.mount_point, data
                )
        except Forbidden as e:
            raise SecretAccessForbiddenError(
                f"[{self._settings.server}] Access denied: {secret.path}"
            ) from e

    @invoke_with_hooks(
        lambda self, path: VaultApiCallContext(
            method="sys.capabilities_self",
            id=self._settings.server,
            path=path,
        ),
        retry_config=VAULT_READ_RETRY_CONFIG,
    )
    def _capabilities_self(self, path: str) -> list[str]:
        """Query this token's own ACL capabilities for path via sys/capabilities-self.

        Unlike the KV read/write/list calls, this hvac API takes the full
        path (mount included) as a single argument - there's no separate
        mount_point parameter to pass.
        """
        response = self._client.sys.get_capabilities(paths=[path])
        return list(response["capabilities"])

    def can_write(self, secret: Secret) -> bool:
        """Whether this backend's token has write permission for secret.path.

        Uses Vault's sys/capabilities-self API to check the ACL without
        performing an actual write. KV v2 ACLs are evaluated against the
        mount's `data/` sub-path - that's what a real write actually hits:
        the `metadata/` sub-path (used for list/delete) grants different
        capabilities and would give a wrong answer here.

        This is a static policy check, not a full guarantee: Vault's KV v2
        create-vs-update distinction depends on whether a version already
        exists at the path at write time, which capabilities-self can't see.
        A policy granting only "update" (assuming the secret already
        exists) would pass this check but could still be denied on an
        actual first write.
        """
        vault_secret = self._compile_vault_secret(secret.path)
        api_path = (
            f"{vault_secret.mount_point}/data/{vault_secret.read_path}"
            if vault_secret.kv_version == KV_VERSION_2
            else f"{vault_secret.mount_point}/{vault_secret.read_path}"
        )
        capabilities = self._capabilities_self(api_path)
        return any(capability in _WRITE_CAPABILITIES for capability in capabilities)

    @invoke_with_hooks(
        lambda self, path, mount_point: VaultApiCallContext(
            method="secrets.kv.v1.delete_secret",
            id=self._settings.server,
            path=path,
            mount_point=mount_point,
        ),
        retry_config=SHORT_RETRY_CONFIG,
    )
    def _delete_kv_v1_secret(self, path: str, mount_point: str) -> None:
        """Delete KV v1 secret API call."""
        self._client.secrets.kv.v1.delete_secret(path=path, mount_point=mount_point)

    def delete(self, secret: Secret) -> None:
        """Delete a Vault secret path.

        Only KV v1 mounts are supported.

        Args:
            secret: Secret object identifying the path to delete

        Raises:
            SecretAccessForbiddenError: Access denied to secret
            NotImplementedError: The mount is KV v2
        """
        vault_secret = self._compile_vault_secret(secret.path)
        if vault_secret.kv_version == KV_VERSION_2:
            msg = (
                f"[{self._settings.server}] Deleting KV v2 secrets is not supported yet"
            )
            raise NotImplementedError(msg)

        logger.debug(f"Deleting Vault secret: path={secret.path}")
        try:
            self._delete_kv_v1_secret(vault_secret.read_path, vault_secret.mount_point)
        except Forbidden as e:
            raise SecretAccessForbiddenError(
                f"[{self._settings.server}] Access denied: {secret.path}"
            ) from e

    @invoke_with_hooks(
        lambda self, path, mount_point: VaultApiCallContext(
            method="secrets.kv.v2.list_secrets",
            id=self._settings.server,
            path=path,
            mount_point=mount_point,
        ),
        retry_config=VAULT_READ_RETRY_CONFIG,
    )
    def _list_kv_v2_secrets(self, path: str, mount_point: str) -> list[str]:
        """List KV v2 secrets API call."""
        response = self._client.secrets.kv.v2.list_secrets(
            path=path, mount_point=mount_point
        )
        return list(response["data"]["keys"])

    @invoke_with_hooks(
        lambda self, path, mount_point: VaultApiCallContext(
            method="secrets.kv.v1.list_secrets",
            id=self._settings.server,
            path=path,
            mount_point=mount_point,
        ),
        retry_config=VAULT_READ_RETRY_CONFIG,
    )
    def _list_kv_v1_secrets(self, path: str, mount_point: str) -> list[str]:
        """List KV v1 secrets API call."""
        response = self._client.secrets.kv.v1.list_secrets(
            path=path, mount_point=mount_point
        )
        return list(response["data"]["keys"])

    def list(self, secret: Secret) -> list[str]:
        """List secret keys directly under a Vault path.

        Automatically detects KV v1 or v2 based on mount point configuration.

        Args:
            secret: Secret object identifying the path to list

        Returns:
            List of key names directly under path. Empty list if path does not
            exist.

        Raises:
            SecretAccessForbiddenError: Access denied to path
        """
        vault_secret = self._compile_vault_secret(secret.path)

        try:
            if vault_secret.kv_version == KV_VERSION_2:
                return self._list_kv_v2_secrets(
                    vault_secret.read_path, vault_secret.mount_point
                )
            return self._list_kv_v1_secrets(
                vault_secret.read_path, vault_secret.mount_point
            )
        except InvalidPath:
            return []
        except Forbidden as e:
            raise SecretAccessForbiddenError(
                f"[{self._settings.server}] Access denied: {secret.path}"
            ) from e

    def close(self) -> None:
        """Close Vault client and stop auto-refresh thread.

        Sets _closed flag to signal refresh thread to stop.
        The hvac client itself doesn't need explicit closing.
        """
        with self._auth_lock:
            logger.debug("Closing Vault secret backend")
            self._closed = True
            # hvac Client doesn't need explicit close
