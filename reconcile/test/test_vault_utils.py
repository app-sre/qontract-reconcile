from __future__ import annotations

import importlib
import json
import logging
import os
from functools import lru_cache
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
