from __future__ import annotations

import importlib
import json
import logging
import os
from types import SimpleNamespace
from typing import TYPE_CHECKING
from unittest.mock import (
    MagicMock,
    call,
    patch,
)

import hvac.exceptions
import pytest
import requests

from reconcile.utils import vault

if TYPE_CHECKING:
    from collections.abc import Iterator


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
    # re-raised so the auth retry loop can record and report it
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


@pytest.mark.parametrize(
    "error",
    [
        hvac.exceptions.BadGateway,
        hvac.exceptions.VaultDown,
        hvac.exceptions.InternalServerError,
        hvac.exceptions.RateLimitExceeded,
    ],
)
def test_auth_retries_transient_vault_gateway_errors(
    monkeypatch: pytest.MonkeyPatch,
    error: type[Exception],
) -> None:
    """hvac raises status-mapped exceptions (502 BadGateway, 503 VaultDown,
    500 InternalServerError, 429 RateLimitExceeded) from kube/approle
    login when Vault sits behind a flapping gateway. These enter the same
    retry and backoff path as connection errors instead of aborting the
    constructor on the first attempt."""
    calls, _, sleep = _auth_client_with_flaky_refresh(monkeypatch, error("gateway"))

    assert calls["n"] == 2
    sleep.assert_called_once()


def test_auth_fails_fast_on_credential_errors(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Permanent auth failures (403 Forbidden) must not be retried: the
    original error propagates after the first attempt with no backoff,
    instead of being retried or wrapped."""
    calls, outcome, sleep = _auth_client_with_flaky_refresh(
        monkeypatch, hvac.exceptions.Forbidden("denied"), failures=99
    )

    assert isinstance(outcome, hvac.exceptions.Forbidden)
    assert calls["n"] == 1
    sleep.assert_not_called()


def _http_response(status: int, body: dict) -> requests.Response:
    """A real requests.Response with canned status and JSON body, so the
    session's response hook and hvac's status mapping behave exactly as
    against a live server."""
    resp = requests.Response()
    resp.status_code = status
    resp.headers["Content-Type"] = "application/json"
    resp._content = json.dumps(body).encode()
    resp.url = "https://vault.example.com/v1/auth/approle/login"
    resp.request = requests.Request("POST", resp.url).prepare()
    return resp


def _patch_adapter_send(
    monkeypatch: pytest.MonkeyPatch,
    plan: dict[str, list[tuple[int, dict]]],
) -> dict[str, int]:
    """Patch HTTPAdapter.send to return canned HTTP responses per URL
    suffix, consuming each suffix's plan left to right (last entry
    repeats). Returns the per-suffix call counter."""
    counters: dict[str, int] = {}

    def fake_send(
        self: object, request: requests.Request, **_: object
    ) -> requests.Response:
        url = str(getattr(request, "url", ""))
        for suffix, responses in plan.items():
            if url.endswith(suffix):
                idx = counters.get(suffix, 0)
                counters[suffix] = idx + 1
                return _http_response(*responses[min(idx, len(responses) - 1)])
        raise AssertionError(f"unexpected request url: {url}")

    monkeypatch.setattr(vault.HTTPAdapter, "send", fake_send)
    return counters


_LOGIN_OK = {"auth": {"client_token": "tok", "lease_duration": 60}}
_LOOKUP_OK = {"data": {"id": "tok", "ttl": 60, "policies": []}}


def test_auth_retries_504_http_response(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A real 504 from Vault's login endpoint (hvac raises
    UnexpectedError, the unmapped-status fallback) retries with backoff
    and succeeds on the second attempt."""
    monkeypatch.setattr(vault, "get_config", lambda: {"vault": {}})
    sleep = MagicMock()
    monkeypatch.setattr(vault, "time", SimpleNamespace(sleep=sleep))
    counters = _patch_adapter_send(
        monkeypatch,
        {
            "auth/approle/login": [
                (504, {"errors": ["request timed out"]}),
                (200, _LOGIN_OK),
            ],
            "auth/token/lookup-self": [(200, _LOOKUP_OK)],
        },
    )

    client = vault.VaultClient(
        server="https://vault.example.com",
        role_id="role",
        secret_id="secret",
        auto_refresh=False,
    )

    assert counters["auth/approle/login"] == 2
    sleep.assert_called_once()
    assert client._client.is_authenticated()


@pytest.mark.parametrize("status", [405, 422])
def test_auth_fails_fast_on_permanent_unmapped_statuses(
    monkeypatch: pytest.MonkeyPatch, status: int
) -> None:
    """Unmapped statuses that are NOT gateway transients (405, 422 --
    also UnexpectedError in hvac) must fail fast on the first attempt
    with no backoff."""
    monkeypatch.setattr(vault, "get_config", lambda: {"vault": {}})
    sleep = MagicMock()
    monkeypatch.setattr(vault, "time", SimpleNamespace(sleep=sleep))
    counters = _patch_adapter_send(
        monkeypatch,
        {"auth/approle/login": [(status, {"errors": ["nope"]})]},
    )

    try:
        vault.VaultClient(
            server="https://vault.example.com",
            role_id="role",
            secret_id="secret",
            auto_refresh=False,
        )
        outcome: Exception | None = None
    except Exception as exc:
        outcome = exc

    assert isinstance(outcome, hvac.exceptions.UnexpectedError)
    assert counters["auth/approle/login"] == 1
    sleep.assert_not_called()
