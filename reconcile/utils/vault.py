from __future__ import annotations

import base64
import logging
import os
import random
import threading
import time
from functools import lru_cache
from typing import TYPE_CHECKING, Any, Self

import hvac
import hvac.exceptions
import requests
from hvac.exceptions import InvalidPath
from requests.adapters import HTTPAdapter
from sretoolbox.utils import retry
from urllib3.util.retry import Retry as Urllib3Retry

from reconcile.utils.config import get_config

if TYPE_CHECKING:
    import builtins
    from collections.abc import Mapping

LOG = logging.getLogger(__name__)
VAULT_AUTO_REFRESH_INTERVAL = int(os.getenv("VAULT_AUTO_REFRESH_INTERVAL") or 600)
VAULT_AUTH_MAX_ATTEMPTS = int(os.getenv("VAULT_AUTH_MAX_ATTEMPTS") or 5)
VAULT_AUTH_BACKOFF_BASE = float(os.getenv("VAULT_AUTH_BACKOFF_BASE") or 2.0)
VAULT_AUTH_BACKOFF_MAX = float(os.getenv("VAULT_AUTH_BACKOFF_MAX") or 30.0)

_VAULT_RETRYABLE_EXCEPTIONS = (
    requests.exceptions.ConnectionError,
    requests.exceptions.Timeout,
    requests.exceptions.TooManyRedirects,
    # hvac raises these exact classes for the mapped transient statuses
    # (502 BadGateway, 503 VaultDown, 500 InternalServerError, 429
    # RateLimitExceeded). Credential errors (Unauthorized, Forbidden,
    # InvalidRequest, InvalidPath) stay fail-fast by omission.
    # UnexpectedError, hvac's fallback for EVERY unmapped status (504 but
    # also 405/422), is handled by the auth loop via the response status
    # the session hook stashes, because the exception carries no status.
    hvac.exceptions.BadGateway,
    hvac.exceptions.VaultDown,
    hvac.exceptions.InternalServerError,
    hvac.exceptions.RateLimitExceeded,
)

# Among hvac's unmapped statuses, only these are transient gateway
# responses worth retrying; 405/422 etc. must fail fast.
_VAULT_RETRYABLE_GATEWAY_STATUSES = frozenset({504})


class PathAccessForbiddenError(Exception):
    pass


class SecretNotFoundError(Exception):
    pass


class SecretAccessForbiddenError(Exception):
    pass


class SecretVersionNotFoundError(Exception):
    pass


class SecretFieldNotFoundError(Exception):
    pass


class VaultConnectionError(Exception):
    pass


def _parse_secret_version(version: int | str | None) -> int | None:
    return int(version) if version else None


# Vault reports "not deleted" either as an empty deletion_time or as the
# zero timestamp, depending on the API version.
_VAULT_ZERO_DELETION_TIME = "0001-01-01T00:00:00Z"


def _is_deleted(deletion_time: Any) -> bool:
    return bool(deletion_time) and deletion_time != _VAULT_ZERO_DELETION_TIME


class VaultClient:
    """Read and write Vault secrets, caching reads pinned to a KV v2 version."""

    _instance = None
    _lock = threading.Lock()

    @classmethod
    def get_instance(cls) -> Self:
        with cls._lock:
            if cls._instance is None:
                cls._instance = cls()
                return cls._instance

            try:
                is_authenticated = cls._instance._client.is_authenticated()
            except requests.exceptions.ConnectionError:
                is_authenticated = False

            if is_authenticated:
                return cls._instance

            cls._instance.close()
            cls._instance = cls()
            return cls._instance

    def __init__(
        self,
        server: str | None = None,
        role_id: str | None = None,
        secret_id: str | None = None,
        kube_auth_role: str | None = None,
        kube_auth_mount: str | None = None,
        auto_refresh: bool = True,
    ):
        config = get_config()

        server = config["vault"]["server"] if server is None else server
        self.kube_auth_enabled = False
        if "role_id" in config["vault"] or role_id is not None:
            self.role_id = config["vault"]["role_id"] if role_id is None else role_id
            self.secret_id = (
                config["vault"]["secret_id"] if secret_id is None else secret_id
            )
        else:
            self.kube_auth_role = (
                config["vault"]["kube_auth_role"]
                if kube_auth_role is None
                else kube_auth_role
            )
            self.kube_auth_mount = (
                config["vault"]["kube_auth_mount"]
                if kube_auth_mount is None
                else kube_auth_mount
            )
            self.kube_sa_token_path = os.environ.get(
                "KUBE_SA_TOKEN_PATH",
                "/var/run/secrets/kubernetes.io/serviceaccount/token",
            )
            self.kube_auth_enabled = True

        self._get_mount_version = lru_cache(maxsize=128)(self.__get_mount_version)
        self._read_pinned_v2 = lru_cache(maxsize=2048)(self._fetch_all_v2)

        self._response_status = threading.local()
        session = requests.Session()
        session.hooks["response"].append(self._stash_response_status)
        transport_retry = Urllib3Retry(
            total=3,
            connect=3,
            backoff_factor=0.5,
        )
        adapter = HTTPAdapter(pool_maxsize=11, max_retries=transport_retry)
        session.mount("https://", adapter)
        self._client = hvac.Client(url=server, session=session)
        self._close_lock = threading.Lock()
        self._closed = False

        authenticated = False
        last_error: Exception | None = None
        for attempt in range(VAULT_AUTH_MAX_ATTEMPTS):
            try:
                self._refresh_client_auth()
                authenticated = self._client.is_authenticated()
                if authenticated:
                    break
                LOG.warning(
                    "Vault auth attempt %d/%d: server responded but "
                    "is_authenticated() returned False (token may be "
                    "invalid or session rejected)",
                    attempt + 1,
                    VAULT_AUTH_MAX_ATTEMPTS,
                )
            except Exception as exc:
                if not self._is_retryable_auth_error(exc):
                    raise
                last_error = exc
                LOG.warning(
                    "Vault auth attempt %d/%d hit retryable error: %s",
                    attempt + 1,
                    VAULT_AUTH_MAX_ATTEMPTS,
                    exc,
                )

            if attempt < VAULT_AUTH_MAX_ATTEMPTS - 1:
                backoff = min(VAULT_AUTH_BACKOFF_BASE**attempt, VAULT_AUTH_BACKOFF_MAX)
                # equal jitter: half the backoff guaranteed, half random, so
                # concurrent clients don't retry in lockstep (thundering herd)
                sleep_for = backoff / 2 + random.uniform(0, backoff / 2)
                LOG.warning(
                    "retrying in %.1fs",
                    sleep_for,
                )
                time.sleep(sleep_for)

        if not authenticated:
            failure_reason = (
                f"retryable transport error: {last_error}"
                if last_error
                else "is_authenticated() returned False on every attempt"
            )
            LOG.error(
                "Vault auth failed after %d/%d attempts; last failure: %s",
                VAULT_AUTH_MAX_ATTEMPTS,
                VAULT_AUTH_MAX_ATTEMPTS,
                failure_reason,
            )
            raise VaultConnectionError() from last_error

        if auto_refresh:
            t = threading.Thread(target=self._auto_refresh_client_auth, daemon=True)
            t.start()

    def __enter__(self) -> Self:
        return self

    def __exit__(self, *exc: object) -> None:
        self.close()

    def close(self) -> None:
        """
        Close the client and release any resources associated with it.
        """
        with self._close_lock:
            if not self._closed:
                self._client.adapter.close()
                self._closed = True

    def _auto_refresh_client_auth(self) -> None:
        """
        Thread that periodically refreshes the vault token.
        Failures are logged but do not kill the thread; the next
        interval will retry.
        """
        while True:
            time.sleep(VAULT_AUTO_REFRESH_INTERVAL)
            with self._close_lock:
                if self._closed:
                    LOG.debug("client is closed, exiting auto refresh")
                    break
                LOG.debug("auto refresh client auth")
                try:
                    self._refresh_client_auth()
                except Exception:
                    LOG.warning(
                        "auto refresh auth failed, will retry in %ds",
                        VAULT_AUTO_REFRESH_INTERVAL,
                        exc_info=True,
                    )

    def _stash_response_status(
        self, response: requests.Response, **_: Any
    ) -> requests.Response:
        """Record the status of the last Vault response on this thread.

        hvac's UnexpectedError (raised for every unmapped HTTP status)
        does not carry the status code, so the auth retry loop reads it
        from here to tell 504 (transient gateway) from 405/422
        (permanent). Requests dispatches this hook before hvac raises.
        """
        self._response_status.status = response.status_code
        return response

    def _is_retryable_auth_error(self, exc: Exception) -> bool:
        if isinstance(exc, _VAULT_RETRYABLE_EXCEPTIONS):
            return True
        if isinstance(exc, hvac.exceptions.UnexpectedError):
            return (
                getattr(self._response_status, "status", None)
                in _VAULT_RETRYABLE_GATEWAY_STATUSES
            )
        return False

    def _refresh_client_auth(self) -> None:
        if self.kube_auth_enabled:
            # must read each time to account for sa token refresh
            with open(self.kube_sa_token_path, encoding="locale") as f:
                try:
                    self._client.auth.kubernetes.login(
                        role=self.kube_auth_role,
                        jwt=f.read(),
                        mount_point=self.kube_auth_mount,
                    )
                except Exception as e:
                    LOG.error(
                        f"Failed to authenticate to Vault server {self._client.url} "
                        f"using role '{self.kube_auth_role}' on mount '{self.kube_auth_mount}': "
                        f"{' '.join(str(e).split())}"
                    )
                    raise
        else:
            self._client.auth.approle.login(
                role_id=self.role_id, secret_id=self.secret_id
            )

    @retry()
    def read_all_with_version(self, secret: Mapping) -> tuple[dict, int | None]:
        """Returns a dictionary of keys and values in a Vault secret and the
        version of the secret, for V1 secrets, version will be None.

        The input secret is a dictionary which contains the following fields:
        * path - path to the secret in Vault
        * version (optional) - KV v2 version to read. Defaults to 0 (latest).
        """
        secret_path = secret["path"]
        if self._get_mount_version_by_secret_path(secret_path) == 2:
            data, version = self._read_all_v2(
                secret_path, _parse_secret_version(secret.get("version"))
            )
        else:
            data = self._read_all_v1(secret_path)
            version = None

        if data is None:
            raise SecretNotFoundError

        return data, version

    def read_all(self, secret: Mapping) -> dict:
        """Returns a dictionary of keys and values in a Vault secret.

        The input secret is a dictionary which contains the following fields:
        * path - path to the secret in Vault
        * version (optional) - KV v2 version to read. Defaults to 0 (latest).
        """
        return self.read_all_with_version(secret)[0]

    def _get_mount_version_by_secret_path(self, path: str) -> int:
        path_split = path.split("/")
        mount_point = path_split[0]
        return self._get_mount_version(mount_point)

    def __get_mount_version(self, mount_point: str) -> int:
        try:
            self._client.secrets.kv.v2.read_configuration(mount_point)
            version = 2
        except Exception:
            version = 1

        return version

    def _read_all_v2(
        self, path: str, version: int | None
    ) -> tuple[dict[str, Any], int]:
        version_number = 0 if version is None else version
        if version_number > 0:
            return self._read_pinned_v2(path, version_number)
        # The current version can change between reads on the same client.
        return self._fetch_all_v2(path, version_number)

    def _fetch_all_v2(self, path: str, version: int) -> tuple[dict[str, Any], int]:
        mount_point, _, read_path = path.partition("/")
        try:
            secret = self._client.secrets.kv.v2.read_secret_version(
                mount_point=mount_point,
                path=read_path,
                version=version,
            )
        except InvalidPath:
            details = self.__v2_version_not_found_details(
                mount_point, read_path, version
            )
            msg = (
                f"version '{version}' not found for secret with path '{path}'.{details}"
            )
            raise SecretVersionNotFoundError(msg) from None
        except hvac.exceptions.Forbidden:
            msg = f"permission denied accessing secret '{path}'"
            raise SecretAccessForbiddenError(msg) from None
        if secret is None or "data" not in secret or "data" not in secret["data"]:
            raise SecretNotFoundError(path)

        data = secret["data"]["data"]
        secret_version = secret["data"]["metadata"]["version"]
        return data, secret_version

    def __v2_version_not_found_details(
        self, mount_point: str, read_path: str, version: int
    ) -> str:
        """Best-effort diagnostic details for a version-not-found error.

        Reads the secret's metadata to report the state of the
        requested version (missing, destroyed or soft-deleted) and the
        current version. A flat "version not found" is otherwise
        indistinguishable across a soft-deleted version, a destroyed
        version, a version that never existed and a secret whose
        metadata is gone entirely.

        The version arrives as 0 for latest reads and as a positive
        int for pinned reads.

        This is diagnostic-only enrichment: any failure while reading
        or parsing the metadata degrades to a note about it, so it can
        never mask the original error.
        """
        try:
            metadata = self._client.secrets.kv.v2.read_secret_metadata(
                mount_point=mount_point, path=read_path
            )
        except InvalidPath:
            return (
                " the secret's metadata was not found either: the secret,"
                " its mount, or its path does not exist in vault"
            )
        except hvac.exceptions.Forbidden:
            return " the secret's metadata could not be read: permission denied"
        except Exception as e:
            return f" the secret's metadata could not be read: {e!s}"

        try:
            return self.__format_v2_metadata_details(version, metadata)
        except Exception as e:
            return f" the secret's metadata could not be parsed: {e!s}"

    @staticmethod
    def __format_v2_metadata_details(version: int, metadata: Any) -> str:
        data = (metadata or {}).get("data") or {}
        versions: dict[str, Any] = data.get("versions") or {}

        state = "exists but was not returned"
        if version != 0:
            requested = versions.get(str(version))
            if requested is None:
                state = "does not exist"
            elif requested.get("destroyed"):
                state = "is destroyed"
            elif _is_deleted(requested.get("deletion_time")):
                state = f"is soft-deleted at {requested.get('deletion_time')}"
            return (
                f" requested version {version} {state}."
                f" current version {data.get('current_version')}."
            )

        # latest reads select current, not version 0 - report only the
        # current version, without a misleading "requested version 0" line
        return f" current version {data.get('current_version')}."

    def _read_all_v1(self, path: str) -> Any:
        try:
            secret = self._client.read(path)
        except hvac.exceptions.Forbidden:
            msg = f"permission denied accessing secret '{path}'"
            raise SecretAccessForbiddenError(msg) from None

        if secret is None or not isinstance(secret, dict) or "data" not in secret:
            raise SecretNotFoundError(path)

        return secret["data"]

    @retry()
    def read(self, secret: Mapping[str, Any]) -> Any:
        """Returns a value of a key in a Vault secret.

        The input secret is a dictionary which contains the following fields:
        * path - path to the secret in Vault
        * field - the key to read from the secret
        * format (optional) - plain or base64 (defaults to plain)
        * version (optional) - KV v2 version to read. Defaults to 0 (latest).
        """
        secret_path = secret["path"]
        secret_field = secret["field"]
        secret_format = secret.get("format", "plain")
        if self._get_mount_version_by_secret_path(secret_path) == 2:
            version = _parse_secret_version(secret.get("version"))
            data = self._read_v2(secret_path, secret_field, version)
        else:
            data = self._read_v1(secret_path, secret_field)

        if data is None:
            raise SecretNotFoundError

        return (
            base64.b64decode(data).decode("utf-8")
            if secret_format == "base64"
            else data
        )

    def _read_v2(self, path: str, field: str, version: int | None) -> Any:
        data, resolved_version = self._read_all_v2(path, version)
        try:
            secret_field = data[field]
        except KeyError:
            raise SecretFieldNotFoundError(
                f"{path}/{field} ({resolved_version})"
            ) from None
        return secret_field

    def _read_v1(self, path: str, field: str) -> Any:
        data = self._read_all_v1(path)
        try:
            secret_field = data[field]
        except KeyError:
            raise SecretFieldNotFoundError(f"{path}/{field}") from None
        return secret_field

    @retry()
    def write(
        self, secret: Mapping, decode_base64: bool = True, force: bool = False
    ) -> None:
        """Writes a dictionary of keys and values to a Vault secret.

        The input secret is a dictionary which contains the following fields:
        * path - path to the secret in Vault
        * data - data (dictionary) to write
        """
        secret_path = secret["path"]
        b64_data = secret["data"]
        if decode_base64:
            data: dict[str, Any] = {
                k: base64.b64decode(v or "").decode("utf-8")
                for k, v in b64_data.items()
            }
        else:
            data = dict(b64_data)

        kv_version = self._get_mount_version_by_secret_path(secret_path)
        if kv_version == 2:
            self._write_v2(secret_path, data, force)
        else:
            self._write_v1(secret_path, data)

    def _write_v2(self, path: str, data: dict[str, Any], force: bool = False) -> None:
        """Write a KV v2 secret if it is missing, changed, or forced.

        Clear this client's pinned-read cache after a successful write because
        Vault can prune older versions to enforce the retention limit.
        """
        path_split = path.split("/")
        mount_point = path_split[0]
        write_path = "/".join(path_split[1:])

        try:
            current_data, _ = self._fetch_all_v2(path, version=0)
            if current_data == data and not force:
                logging.debug(f"current data is up-to-date, skipping {path}")
                return
        except SecretVersionNotFoundError:
            # if the secret is not found we need to write it
            logging.debug(f"secret not found in {path}, will create it")

        try:
            self._client.secrets.kv.v2.create_or_update_secret(
                mount_point=mount_point,
                path=write_path,
                secret=data,
            )
            self._read_pinned_v2.cache_clear()
        except hvac.exceptions.Forbidden:
            msg = f"permission denied accessing secret '{path}'"
            raise SecretAccessForbiddenError(msg) from None

    def _write_v1(self, path: str, data: dict[str, Any]) -> None:
        try:
            self._client.write(path, **data)
        except hvac.exceptions.Forbidden:
            msg = f"permission denied accessing secret '{path}'"
            raise SecretAccessForbiddenError(msg) from None

    def _list_kv2(self, path: str) -> dict:
        try:
            mount_point, secret_path = path.split("/", 1)
            response = self._client.secrets.kv.v2.list_secrets(
                mount_point=mount_point, path=secret_path
            )
            return response
        except InvalidPath:
            return {}
        except hvac.exceptions.Forbidden:
            msg = f"permission denied accessing path '{path}'"
            raise PathAccessForbiddenError(msg) from None

    def _list(self, path: str) -> dict:
        try:
            response = self._client.list(path)
            if response is None or not isinstance(response, dict):
                return {}
            return response
        except InvalidPath:
            return {}
        except hvac.exceptions.Forbidden:
            msg = f"permission denied accessing path '{path}'"
            raise PathAccessForbiddenError(msg) from None

    def list(self, path: str) -> list[str]:
        """Returns a list of secrets in a given path."""
        kv_version = self._get_mount_version_by_secret_path(path)
        path_list = self._list_kv2(path) if kv_version == 2 else self._list(path)

        if not path_list:
            # path list can be None if the path does not exist
            return []
        return path_list["data"]["keys"] or []

    def list_all(self, path: str) -> builtins.list[str]:
        """Returns a list of secrets in a given path and
        all its subpaths."""
        secrets = []
        for secret in self.list(path):
            secret_path = f"{path}{secret}"
            if secret.endswith("/"):
                secrets.extend(self.list_all(secret_path))
            else:
                secrets.append(secret_path)
        return secrets

    @retry()
    def delete(self, path: str) -> None:
        """Deletes a V1 secret from Vault."""
        kv_version = self._get_mount_version_by_secret_path(path)
        if kv_version == 2:
            raise ValueError("deleting V2 secrets is not supported yet")
        self._delete_v1(path)

    def _delete_v1(self, path: str) -> None:
        try:
            self._client.delete(path)
        except hvac.exceptions.Forbidden:
            msg = f"permission denied accessing secret '{path}'"
            raise SecretAccessForbiddenError(msg) from None
