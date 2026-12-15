from __future__ import annotations

import importlib
import json
import logging
import os
import socket
import threading
from contextlib import contextmanager
from functools import lru_cache
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from types import SimpleNamespace
from typing import TYPE_CHECKING, Any
from unittest.mock import (
    MagicMock,
    call,
    patch,
)

import hvac.exceptions
import pytest
import requests
from urllib3.util.retry import Retry as Urllib3Retry

from reconcile.utils import vault

if TYPE_CHECKING:
    from collections.abc import Generator, Iterator


class SleepCalledError(Exception):
    pass


class VaultClientTest(vault.VaultClient):
    def __init__(self) -> None:
        pass

    def _refresh_client_auth(self) -> None:
        pass


@pytest.fixture
def vault_environment(monkeypatch: pytest.MonkeyPatch) -> pytest.MonkeyPatch:
    # Restore the original interval after importlib.reload() overwrites it.
    monkeypatch.setattr(
        vault, "VAULT_AUTO_REFRESH_INTERVAL", vault.VAULT_AUTO_REFRESH_INTERVAL
    )
    return monkeypatch


class TestVaultUtils:
    @staticmethod
    def test_vault_auto_refresh_env(vault_environment: pytest.MonkeyPatch) -> None:
        vault_environment.setenv("VAULT_AUTO_REFRESH_INTERVAL", "1")
        importlib.reload(vault)
        assert vault.VAULT_AUTO_REFRESH_INTERVAL == 1

    @staticmethod
    def test_vault_auto_refresh_no_env(vault_environment: pytest.MonkeyPatch) -> None:
        vault_environment.delenv("VAULT_AUTO_REFRESH_INTERVAL", raising=False)
        assert os.getenv("VAULT_AUTO_REFRESH_INTERVAL") is None
        importlib.reload(vault)
        assert vault.VAULT_AUTO_REFRESH_INTERVAL == 600

    @staticmethod
    def test_sleep_is_called() -> None:
        sleep = MagicMock(side_effect=SleepCalledError)
        with patch.object(vault, "time", SimpleNamespace(sleep=sleep)):
            client = VaultClientTest()

            with pytest.raises(SleepCalledError):
                client._auto_refresh_client_auth()


@pytest.fixture
def kv2_client(
    monkeypatch: pytest.MonkeyPatch,
) -> Iterator[tuple[vault.VaultClient, MagicMock]]:
    hvac_client = MagicMock()
    hvac_client.is_authenticated.return_value = True
    monkeypatch.setattr(vault.hvac, "Client", MagicMock(return_value=hvac_client))
    monkeypatch.setattr(vault, "get_config", lambda: {"vault": {}})
    with vault.VaultClient(
        server="https://vault.example.com",
        role_id="role",
        secret_id="secret",
        auto_refresh=False,
    ) as client:
        yield client, hvac_client.secrets.kv.v2.read_secret_version


@pytest.mark.parametrize(
    "version_argument",
    [{}, {"version": None}, {"version": 0}, {"version": "0"}, {"version": ""}],
)
def test_kv2_latest_reads_use_version_zero(
    kv2_client: tuple[vault.VaultClient, MagicMock],
    version_argument: dict[str, int | str | None],
) -> None:
    client, read_version = kv2_client
    read_version.side_effect = [
        {"data": {"data": {"key": "old"}, "metadata": {"version": 1}}},
        {"data": {"data": {"key": "new"}, "metadata": {"version": 2}}},
    ]

    secret = {"path": "test/secret", **version_argument}
    assert client.read_all_with_version(secret) == ({"key": "old"}, 1)
    assert client.read({**secret, "field": "key"}) == "new"
    assert read_version.call_args_list == [
        call(mount_point="test", path="secret", version=0),
        call(mount_point="test", path="secret", version=0),
    ]


def test_kv2_rejects_latest_string(
    kv2_client: tuple[vault.VaultClient, MagicMock], patch_sleep: MagicMock
) -> None:
    client, read_version = kv2_client

    with pytest.raises(ValueError, match="LATEST"):
        client.read_all({"path": "test/secret", "version": "LATEST"})
    read_version.assert_not_called()


def test_kv2_pinned_reads_reuse_cache(
    kv2_client: tuple[vault.VaultClient, MagicMock],
) -> None:
    client, read_version = kv2_client
    read_version.return_value = {
        "data": {"data": {"key": "pinned"}, "metadata": {"version": 1}}
    }

    assert client.read_all({"path": "test/secret", "version": 1}) == {"key": "pinned"}
    assert (
        client.read({"path": "test/secret", "version": "1", "field": "key"}) == "pinned"
    )
    read_version.assert_called_once_with(mount_point="test", path="secret", version=1)


def test_kv2_latest_read_fails_when_current_version_disappears(
    kv2_client: tuple[vault.VaultClient, MagicMock], patch_sleep: MagicMock
) -> None:
    client, read_version = kv2_client
    read_version.return_value = {
        "data": {"data": {"key": "old"}, "metadata": {"version": 1}}
    }
    secret = {"path": "test/secret", "version": 0}
    assert client.read_all(secret) == {"key": "old"}

    read_version.side_effect = hvac.exceptions.InvalidPath()
    with pytest.raises(vault.SecretVersionNotFoundError, match="version '0' not found"):
        client.read_all(secret)
    assert all(kwargs["version"] == 0 for _, kwargs in read_version.call_args_list)


def test_kv2_missing_field_error_reports_resolved_version(
    kv2_client: tuple[vault.VaultClient, MagicMock], patch_sleep: MagicMock
) -> None:
    client, read_version = kv2_client
    read_version.return_value = {
        "data": {"data": {"other": "value"}, "metadata": {"version": 7}}
    }

    with pytest.raises(
        vault.SecretFieldNotFoundError, match=r"^test/secret/missing \(7\)$"
    ):
        client.read({"path": "test/secret", "field": "missing"})


def test_refresh_client_auth_collapses_multiline_exception_message(
    tmp_path: os.PathLike[str], caplog: pytest.LogCaptureFixture
) -> None:
    """A multi-line exception message (e.g. an HTML error body with embedded
    newlines, as returned by a gateway timeout) must be logged as a single
    line rather than split across several physical log lines."""
    token_path = os.path.join(tmp_path, "token")
    with open(token_path, "w", encoding="locale") as f:
        f.write("fake-token")

    with patch("reconcile.utils.vault.VaultClient.__init__", return_value=None):
        client = vault.VaultClient()

    client.kube_auth_enabled = True
    client.kube_sa_token_path = token_path
    client.kube_auth_role = "qontract-reconcile"
    client.kube_auth_mount = "kubernetes-appsres09ue1"
    client._client = MagicMock()
    client._client.url = "https://vault.devshift.net"
    client._client.auth.kubernetes.login.side_effect = Exception(
        "<html><body><h1>504 Gateway Time-out</h1>\n"
        "The server didn't respond in time.\n"
        "</body></html>\n"
    )

    # the kube-login failure is logged as a single line and then
    # re-raised so the constructor can wrap it in VaultConnectionError
    with (
        caplog.at_level(logging.ERROR),
        pytest.raises(Exception, match="504 Gateway Time-out"),
    ):
        client._refresh_client_auth()

    assert len(caplog.records) == 1
    logged_message = caplog.records[0].message
    assert "\n" not in logged_message
    assert "504 Gateway Time-out" in logged_message
    assert "The server didn't respond in time." in logged_message


@pytest.fixture
def kv2_client_invalid_path() -> vault.VaultClient:
    """VaultClient with KV v2 list raising InvalidPath (empty engine)."""
    with patch("reconcile.utils.vault.VaultClient.__init__", return_value=None):
        client = vault.VaultClient()
        client._client = MagicMock()
        client._client.secrets.kv.v2.list_secrets.side_effect = (
            hvac.exceptions.InvalidPath()
        )
    return client


@pytest.mark.parametrize(
    "method_name, expected",
    [
        ("_list_kv2", {}),
        ("list", []),
        ("list_all", []),
    ],
)
def test_empty_kv2_engine(
    kv2_client_invalid_path: vault.VaultClient,
    method_name: str,
    expected: dict | list[str],
) -> None:
    with patch.object(
        kv2_client_invalid_path, "_get_mount_version_by_secret_path", return_value=2
    ):
        result = getattr(kv2_client_invalid_path, method_name)("engine/some/path")
        assert result == expected


def make_kv2_client(
    read_secret_metadata: Any = None,
    read_secret_metadata_side_effect: Exception | None = None,
) -> vault.VaultClient:
    """VaultClient with a mocked hvac client whose version read 404s.

    read_secret_version always raises InvalidPath; read_secret_metadata returns
    the given payload or raises the given side effect.
    """
    with patch("reconcile.utils.vault.VaultClient.__init__", return_value=None):
        client = vault.VaultClient()
        client._client = MagicMock()
        client._client.secrets.kv.v2.read_secret_version.side_effect = (
            hvac.exceptions.InvalidPath()
        )
        if read_secret_metadata_side_effect is not None:
            client._client.secrets.kv.v2.read_secret_metadata.side_effect = (
                read_secret_metadata_side_effect
            )
        else:
            client._client.secrets.kv.v2.read_secret_metadata.return_value = (
                read_secret_metadata
            )
        client._read_pinned_v2 = lru_cache(maxsize=2048)(client._fetch_all_v2)
    return client


def read_all_v2(client: vault.VaultClient, version: int | None) -> str:
    """Trigger a version-not-found error and return the raised message."""
    with pytest.raises(vault.SecretVersionNotFoundError) as exc_info:
        client._read_all_v2("app/secret", version)
    return str(exc_info.value)


def test_version_not_found_reports_missing_version() -> None:
    client = make_kv2_client(
        read_secret_metadata={
            "data": {
                "current_version": 2,
                "versions": {
                    "1": {"deletion_time": "", "destroyed": False},
                    "2": {"deletion_time": "", "destroyed": False},
                },
            }
        }
    )

    msg = read_all_v2(client, 3)

    assert "requested version 3 does not exist." in msg
    assert "current version 2." in msg


def test_version_not_found_reports_destroyed_version() -> None:
    client = make_kv2_client(
        read_secret_metadata={
            "data": {
                "current_version": 2,
                "versions": {
                    "1": {"deletion_time": "", "destroyed": False},
                    "2": {"deletion_time": "", "destroyed": True},
                },
            }
        }
    )

    msg = read_all_v2(client, 2)

    assert "requested version 2 is destroyed." in msg
    assert "current version 2." in msg


def test_version_not_found_int_version_matches_string_keys() -> None:
    """Regression: Vault metadata keys versions by string ("1"), while the
    requested version arrives as an int from GQL. A destroyed version must
    not be misreported as "does not exist"."""
    client = make_kv2_client(
        read_secret_metadata={
            "data": {
                "current_version": 2,
                "versions": {"1": {"destroyed": True}, "2": {}},
            }
        }
    )

    msg = read_all_v2(client, 1)

    assert "requested version 1 is destroyed." in msg
    assert "does not exist" not in msg


def test_version_not_found_reports_soft_deleted_version() -> None:
    client = make_kv2_client(
        read_secret_metadata={
            "data": {
                "current_version": 2,
                "versions": {
                    "1": {
                        "deletion_time": "2026-12-01T09:00:00Z",
                        "destroyed": False,
                    },
                    "2": {"deletion_time": "", "destroyed": False},
                },
            }
        }
    )

    msg = read_all_v2(client, 1)

    assert "requested version 1 is soft-deleted at 2026-12-01T09:00:00Z." in msg
    assert "current version 2." in msg


def test_version_not_found_zero_deletion_time_is_not_deleted() -> None:
    client = make_kv2_client(
        read_secret_metadata={
            "data": {
                "current_version": 1,
                "total_versions": 1,
                "versions": {
                    "1": {
                        "deletion_time": "0001-01-01T00:00:00Z",
                        "destroyed": False,
                    }
                },
            }
        }
    )

    msg = read_all_v2(client, 2)

    assert "soft-deleted" not in msg
    assert "requested version 2 does not exist." in msg
    assert "current version 1." in msg


def test_version_not_found_secret_metadata_gone() -> None:
    client = make_kv2_client(
        read_secret_metadata_side_effect=hvac.exceptions.InvalidPath()
    )

    msg = read_all_v2(client, 1)

    assert "metadata was not found either" in msg


def test_version_not_found_metadata_unreadable() -> None:
    client = make_kv2_client(
        read_secret_metadata_side_effect=hvac.exceptions.Forbidden()
    )

    msg = read_all_v2(client, 1)

    assert "metadata could not be read" in msg
    assert "permission denied" in msg


def test_version_not_found_metadata_unparseable() -> None:
    # a non-dict metadata payload degrades gracefully
    client = make_kv2_client(read_secret_metadata=["not", "a", "dict"])

    msg = read_all_v2(client, 1)

    assert "metadata could not be parsed" in msg


def test_version_not_found_latest_reports_metadata_without_version_state() -> None:
    client = make_kv2_client(
        read_secret_metadata={
            "data": {
                "current_version": 1,
                "versions": {"1": {"deletion_time": "", "destroyed": False}},
            }
        }
    )

    msg = read_all_v2(client, None)

    assert "requested version" not in msg
    assert "current version 1." in msg


def test_successful_read_does_not_read_secret_metadata() -> None:
    with patch("reconcile.utils.vault.VaultClient.__init__", return_value=None):
        client = vault.VaultClient()
        client._client = MagicMock()
        client._client.secrets.kv.v2.read_secret_version.return_value = {
            "data": {"data": {"key": "value"}, "metadata": {"version": 1}}
        }
        client._read_pinned_v2 = lru_cache(maxsize=2048)(client._fetch_all_v2)

    result = client._read_all_v2("app/secret", 1)

    assert result == ({"key": "value"}, 1)
    client._client.secrets.kv.v2.read_secret_metadata.assert_not_called()


def make_v1_client(read_return: Any = None) -> vault.VaultClient:
    with patch("reconcile.utils.vault.VaultClient.__init__", return_value=None):
        client = vault.VaultClient()
        client._client = MagicMock()
        client._client.read.return_value = read_return
    return client


def read_all_v1(client: vault.VaultClient) -> str:
    with pytest.raises(vault.SecretNotFoundError) as exc_info:
        client._read_all_v1("app/folder/secret")
    return str(exc_info.value)


def test_v1_not_found_raises_plain_error_without_listing() -> None:
    """The v1 not-found error keeps its historical shape: a plain
    SecretNotFoundError raised with the path, and the parent path is never
    listed (the production approle policy grants no list capability)."""
    client = make_v1_client(read_return=None)

    msg = read_all_v1(client)

    assert msg == "app/folder/secret"
    client._client.list.assert_not_called()


def test_v1_successful_read_does_not_list() -> None:
    client = make_v1_client(read_return={"data": {"key": "value"}})

    result = client._read_all_v1("app/folder/secret")

    assert result == {"key": "value"}
    client._client.list.assert_not_called()


def _auth_client_with_flaky_refresh(
    monkeypatch: pytest.MonkeyPatch,
    error: Exception | None,
    failures: int = 1,
) -> tuple[dict[str, int], vault.VaultClient | Exception, MagicMock]:
    """Construct a VaultClient whose _refresh_client_auth raises `error`
    for the first `failures` calls and succeeds afterwards. Returns the
    call counter, the client (or the exception the constructor raised),
    and the sleep mock (the module's own time binding is patched so
    backoff is instant)."""
    hvac_client = MagicMock()
    hvac_client.is_authenticated.return_value = True
    monkeypatch.setattr(vault.hvac, "Client", MagicMock(return_value=hvac_client))
    monkeypatch.setattr(vault, "get_config", lambda: {"vault": {}})
    sleep = MagicMock()
    monkeypatch.setattr(vault, "time", SimpleNamespace(sleep=sleep))
    calls = {"n": 0}

    def flaky_refresh(self: vault.VaultClient) -> None:
        calls["n"] += 1
        if calls["n"] <= failures and error is not None:
            raise error

    monkeypatch.setattr(vault.VaultClient, "_refresh_client_auth", flaky_refresh)
    try:
        client: vault.VaultClient | Exception = vault.VaultClient(
            server="https://vault.example.com",
            role_id="role",
            secret_id="secret",
            auto_refresh=False,
        )
    except Exception as exc:
        client = exc
    return calls, client, sleep


def test_auth_fails_fast_on_credential_errors(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Permanent auth failures (403 Forbidden) must not be retried: the
    original error propagates on the first attempt, without backoff,
    instead of being retried or wrapped."""
    calls, outcome, sleep = _auth_client_with_flaky_refresh(
        monkeypatch, hvac.exceptions.Forbidden("denied"), failures=99
    )

    assert isinstance(outcome, hvac.exceptions.Forbidden)
    assert calls["n"] == 1
    sleep.assert_not_called()


_LOGIN_OK = {"auth": {"client_token": "tok", "lease_duration": 60}}
_LOOKUP_OK = {"data": {"id": "tok", "ttl": 60, "policies": []}}


def _stub_urllib3_sleep(monkeypatch: pytest.MonkeyPatch) -> MagicMock:
    """Stub the sleep used by urllib3's Retry backoff so retries are
    instant. The module's own `time` binding is replaced rather than the
    shared `time` module."""
    sleep = MagicMock()
    monkeypatch.setattr("urllib3.util.retry.time", SimpleNamespace(sleep=sleep))
    return sleep


class _FakeVaultServer:
    """A local HTTP server playing Vault. Login requests are answered
    from a (status, json-body) plan consumed left to right, with the
    last entry repeating; every other request (e.g. token lookup-self)
    gets a 200 success body. Serves plain HTTP so tests exercise the
    real requests/urllib3/hvac stack, including the Retry policy."""

    def __init__(
        self,
        login_plan: list[tuple[int, dict]],
        kv_plan: list[tuple[int, dict]] | None = None,
    ) -> None:
        self.login_requests = 0
        self.kv_requests = 0
        outer = self

        class Handler(BaseHTTPRequestHandler):
            def _respond(self) -> None:
                if "login" in self.path:
                    outer.login_requests += 1
                    status, body = login_plan[
                        min(outer.login_requests - 1, len(login_plan) - 1)
                    ]
                elif kv_plan is not None and "/data/" in self.path:
                    outer.kv_requests += 1
                    status, body = kv_plan[min(outer.kv_requests - 1, len(kv_plan) - 1)]
                else:
                    status, body = 200, _LOOKUP_OK
                payload = json.dumps(body).encode()
                self.send_response(status)
                self.send_header("Content-Type", "application/json")
                self.send_header("Content-Length", str(len(payload)))
                self.end_headers()
                self.wfile.write(payload)

            do_GET = do_POST = _respond  # ruff: ignore[mixed-case-variable-in-class-scope] - http.server entry points

            def log_message(self, *_: object) -> None:
                pass

        self.httpd = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
        threading.Thread(
            target=self.httpd.serve_forever, daemon=True, name="fake-vault"
        ).start()

    @property
    def url(self) -> str:
        host_bytes, port = self.httpd.server_address[:2]
        host = host_bytes.decode() if isinstance(host_bytes, bytes) else host_bytes
        return f"http://{host}:{port}"

    def stop(self) -> None:
        self.httpd.shutdown()
        self.httpd.server_close()


@contextmanager
def _fake_vault(
    monkeypatch: pytest.MonkeyPatch,
    login_plan: list[tuple[int, dict]],
    kv_plan: list[tuple[int, dict]] | None = None,
) -> Generator[_FakeVaultServer]:
    _stub_urllib3_sleep(monkeypatch)
    monkeypatch.setattr(vault, "get_config", lambda: {"vault": {}})
    server = _FakeVaultServer(login_plan, kv_plan)
    try:
        yield server
    finally:
        server.stop()


def _approle_client(url: str) -> vault.VaultClient:
    return vault.VaultClient(
        server=url,
        role_id="role",
        secret_id="secret",
        auto_refresh=False,
    )


@pytest.mark.parametrize("status", [429, 500, 502, 503, 504])
def test_auth_retries_transient_gateway_statuses(
    monkeypatch: pytest.MonkeyPatch, status: int
) -> None:
    """Transient responses to login (throttling, Vault down, and the
    5xx gateway statuses proxies emit) are retried transparently by the
    urllib3 Retry inside HTTPAdapter.send -- hvac only sees the final
    200, exactly as against a flapping server that recovers."""
    with _fake_vault(
        monkeypatch,
        [
            (status, {"errors": ["transient"]}),
            (status, {"errors": ["transient"]}),
            (200, _LOGIN_OK),
        ],
    ) as server:
        client = _approle_client(server.url)
        assert client._client.is_authenticated()

    assert server.login_requests == 3


def test_auth_exhaustion_raises_vault_connection_error(
    monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture
) -> None:
    """When every transport retry is spent (VAULT_AUTH_MAX_ATTEMPTS
    login requests in total) the constructor raises
    VaultConnectionError, chains the concrete final error, and logs an
    explicit 'retries exhausted' message naming it."""
    with (
        _fake_vault(monkeypatch, [(503, {"errors": ["down"]})]) as server,
        caplog.at_level(logging.ERROR),
        pytest.raises(vault.VaultConnectionError) as raised,
    ):
        _approle_client(server.url)

    assert server.login_requests == vault.VAULT_AUTH_MAX_ATTEMPTS
    # urllib3 surfaces exhausted status retries as requests RetryError
    # ("too many 503 error responses")
    assert isinstance(raised.value.__cause__, requests.exceptions.RetryError)
    assert "503" in str(raised.value.__cause__)
    assert "retries exhausted" in caplog.text


def test_auth_connection_error_exhaustion(
    monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture
) -> None:
    """Connection failures are retried by urllib3 just like status
    errors; once spent, the concrete requests exception is logged and
    chained into VaultConnectionError."""
    # a port with nothing listening: every connect is refused
    sock = socket.socket()
    sock.bind(("127.0.0.1", 0))
    port = sock.getsockname()[1]
    sock.close()

    monkeypatch.setattr(vault, "get_config", lambda: {"vault": {}})
    with (
        caplog.at_level(logging.ERROR),
        pytest.raises(vault.VaultConnectionError) as raised,
    ):
        _approle_client(f"http://127.0.0.1:{port}")

    assert isinstance(raised.value.__cause__, requests.exceptions.ConnectionError)
    assert "retries exhausted" in caplog.text


def test_get_instance_recovers_from_retry_error_auth_check(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Regression test for the get_instance auth-check recovery path:
    when lookup-self exhausts its status retries urllib3 raises
    MaxRetryError, which requests surfaces as RetryError -- a sibling
    of ConnectionError, not a subclass -- so without catching it the
    error escapes the auth check and the stale cached client is never
    replaced. The recovery must close the stale client and cache a
    fresh one, exactly like the ConnectionError path."""
    hvac_client = MagicMock()
    hvac_client.is_authenticated.return_value = True
    monkeypatch.setattr(vault.hvac, "Client", MagicMock(return_value=hvac_client))
    monkeypatch.setattr(
        vault,
        "get_config",
        lambda: {
            "vault": {
                "server": "https://vault.example.com",
                "role_id": "role",
                "secret_id": "secret",
            }
        },
    )
    monkeypatch.setattr(
        vault.VaultClient, "_auto_refresh_client_auth", lambda self: None
    )
    stale = MagicMock()
    stale._client.is_authenticated.side_effect = requests.exceptions.RetryError(
        "too many 503 error responses"
    )
    monkeypatch.setattr(vault.VaultClient, "_instance", stale)

    client = vault.VaultClient.get_instance()

    stale.close.assert_called_once()
    assert client is not stale


@pytest.mark.parametrize(
    "status, expected_error",
    [
        (403, hvac.exceptions.Forbidden),
        (405, hvac.exceptions.UnexpectedError),
        (422, hvac.exceptions.UnexpectedError),
    ],
)
def test_auth_fails_fast_on_permanent_statuses(
    monkeypatch: pytest.MonkeyPatch, status: int, expected_error: type[Exception]
) -> None:
    """Permanent login failures -- credential errors (403) and unmapped
    non-gateway statuses (405, 422) -- are not in the retry forcelist:
    the hvac error propagates after exactly one request, not wrapped in
    VaultConnectionError."""
    with (
        _fake_vault(monkeypatch, [(status, {"errors": ["nope"]})]) as server,
        pytest.raises(expected_error),
    ):
        _approle_client(server.url)

    assert server.login_requests == 1


def test_auth_retries_are_scoped_to_the_auth_prefix(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """The auth retry policy (status forcelist + POST allowlist) must
    only be mounted on the server's /v1/auth/ prefix; both schemes and
    any trailing slash form of the server URL get the default adapter
    with the plain transport retry, so non-auth requests keep the
    previous behavior."""
    with _fake_vault(monkeypatch, [(200, _LOGIN_OK)]) as server:
        for url in (server.url, server.url + "/"):
            client = _approle_client(url)
            adapters = client._client.session.adapters
            assert set(adapters) == {
                f"{server.url}/v1/auth/",
                "https://",
                "http://",
            }
            auth_retry = adapters[f"{server.url}/v1/auth/"].max_retries
            assert isinstance(auth_retry, Urllib3Retry)
            assert auth_retry.status_forcelist is not None
            assert auth_retry.allowed_methods is not None
            assert "POST" in auth_retry.allowed_methods
            for scheme in ("https://", "http://"):
                default_retry = adapters[scheme].max_retries
                assert isinstance(default_retry, Urllib3Retry)
                assert default_retry.total == 3
                assert default_retry.connect == 3
                assert default_retry.backoff_factor == 0.5
                # no status retry: a 504 on a non-auth request must not
                # be retried (status_forcelist normalizes to empty set)
                assert default_retry.status is None
                assert not default_retry.status_forcelist


def test_kv2_write_504_is_not_retried(monkeypatch: pytest.MonkeyPatch) -> None:
    """A 504 from a KV v2 create/update POST must result in exactly one
    request: the status forcelist and the POST allowlist live on the
    auth-prefix adapter only, so a non-auth write fails straight
    through. Login still retries per the auth policy."""
    with _fake_vault(
        monkeypatch,
        [(504, {"errors": ["transient"]}), (200, _LOGIN_OK)],
        kv_plan=[(504, {"errors": ["gateway timeout"]})],
    ) as server:
        client = _approle_client(server.url)
        assert client._client.is_authenticated()
        # login retried the first 504, so the auth policy is live
        assert server.login_requests == 2

        with (
            patch.object(
                client,
                "_fetch_all_v2",
                side_effect=vault.SecretVersionNotFoundError("not found"),
            ),
            pytest.raises(hvac.exceptions.VaultError),
        ):
            client._write_v2("kv/mysecret", {"key": "value"})

    assert server.kv_requests == 1


def test_transport_retry_policy() -> None:
    """The urllib3 Retry that owns transport retries is built strictly
    from the validated env settings: retry counts mean total requests
    minus one, login POSTs are retryable (urllib3 excludes POST by
    default), the sleeps are the configured exponential backoff, and
    the forcelist covers exactly the transient statuses."""
    retry = vault._auth_transport_retry()

    assert retry.total == vault.VAULT_AUTH_MAX_ATTEMPTS - 1
    assert set(retry.status_forcelist) == {429, 500, 502, 503, 504}
    assert retry.allowed_methods is not None
    assert "POST" in retry.allowed_methods
    assert retry.backoff_max == vault.VAULT_AUTH_BACKOFF_MAX
    assert retry.backoff_factor == vault.VAULT_AUTH_BACKOFF_BASE / 2
    # jitter must be set explicitly: without it every pod follows the
    # same deterministic retry schedule (thundering herd)
    assert retry.backoff_jitter == vault.VAULT_AUTH_BACKOFF_BASE / 2


_ENV_NAMES = (
    "VAULT_AUTO_REFRESH_INTERVAL",
    "VAULT_AUTH_MAX_ATTEMPTS",
    "VAULT_AUTH_BACKOFF_BASE",
    "VAULT_AUTH_BACKOFF_MAX",
)


def _reload_vault_clean(monkeypatch: pytest.MonkeyPatch) -> None:
    """Reload the vault module without any of the retry-related env
    vars set, leaving it in its default state for later tests."""
    for name in _ENV_NAMES:
        monkeypatch.delenv(name, raising=False)
    importlib.reload(vault)


@pytest.mark.parametrize("value", ["0", "-3", "two"])
def test_env_max_attempts_must_be_valid(
    monkeypatch: pytest.MonkeyPatch, value: str
) -> None:
    monkeypatch.setenv("VAULT_AUTH_MAX_ATTEMPTS", value)
    try:
        with pytest.raises(ValueError, match="VAULT_AUTH_MAX_ATTEMPTS"):
            importlib.reload(vault)
    finally:
        _reload_vault_clean(monkeypatch)


@pytest.mark.parametrize("name", ["VAULT_AUTH_BACKOFF_BASE", "VAULT_AUTH_BACKOFF_MAX"])
@pytest.mark.parametrize("value", ["0", "-1", "fast"])
def test_env_backoff_must_be_positive(
    monkeypatch: pytest.MonkeyPatch, name: str, value: str
) -> None:
    monkeypatch.setenv(name, value)
    try:
        with pytest.raises(ValueError, match=name):
            importlib.reload(vault)
    finally:
        _reload_vault_clean(monkeypatch)


def test_env_backoff_max_must_be_at_least_base(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setenv("VAULT_AUTH_BACKOFF_BASE", "60")
    monkeypatch.setenv("VAULT_AUTH_BACKOFF_MAX", "30")
    try:
        with pytest.raises(ValueError, match="VAULT_AUTH_BACKOFF_MAX"):
            importlib.reload(vault)
    finally:
        _reload_vault_clean(monkeypatch)


def test_env_attempts_override_is_honored(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("VAULT_AUTH_MAX_ATTEMPTS", "3")
    try:
        importlib.reload(vault)
        assert vault.VAULT_AUTH_MAX_ATTEMPTS == 3
        assert vault._auth_transport_retry().total == 2
    finally:
        _reload_vault_clean(monkeypatch)


def test_env_auto_refresh_interval_must_be_valid(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setenv("VAULT_AUTO_REFRESH_INTERVAL", "never")
    try:
        with pytest.raises(ValueError, match="VAULT_AUTO_REFRESH_INTERVAL"):
            importlib.reload(vault)
    finally:
        _reload_vault_clean(monkeypatch)
