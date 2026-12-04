from __future__ import annotations

import importlib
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


@pytest.mark.parametrize("version", [None, 0, "0"])
def test_kv2_latest_reads_use_version_zero(
    kv2_client: tuple[vault.VaultClient, MagicMock], version: int | str | None
) -> None:
    client, read_version = kv2_client
    read_version.side_effect = [
        {"data": {"data": {"key": "old"}, "metadata": {"version": 1}}},
        {"data": {"data": {"key": "new"}, "metadata": {"version": 2}}},
    ]

    assert client.read_all_with_version({"path": "test/secret"}) == ({"key": "old"}, 1)
    assert client.read_all_with_version({
        "path": "test/secret",
        "version": version,
    }) == (
        {"key": "new"},
        2,
    )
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


@pytest.mark.parametrize("version_argument", [{}, {"version": None}, {"version": 0}])
def test_kv2_single_field_read_defaults_to_latest(
    kv2_client: tuple[vault.VaultClient, MagicMock],
    version_argument: dict[str, int | None],
) -> None:
    client, read_version = kv2_client
    read_version.side_effect = [
        {"data": {"data": {"key": "old"}, "metadata": {"version": 1}}},
        {"data": {"data": {"key": "new"}, "metadata": {"version": 2}}},
    ]
    secret = {"path": "test/secret", "field": "key", **version_argument}

    assert client.read(secret) == "old"
    assert client.read(secret) == "new"
    assert read_version.call_args_list == [
        call(mount_point="test", path="secret", version=0),
        call(mount_point="test", path="secret", version=0),
    ]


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

    with caplog.at_level(logging.ERROR):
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
