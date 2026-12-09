from __future__ import annotations

from pathlib import Path
from typing import TYPE_CHECKING

import pytest
from click.testing import CliRunner

from reconcile.gql_definitions.vault_secret_inventory.vault_secret_inventory import (
    VaultSecretInventoryQueryData,
)
from reconcile.utils.gitlab_api import GitLabApi
from reconcile.utils.mr.base import CancelMergeRequestError
from reconcile.utils.mr.vault_secret_inventory_report import (
    UpdateVaultSecretInventoryReport,
)
from tools.vault_secret_inventory_reporter import main

if TYPE_CHECKING:
    from pytest_mock import MockerFixture


def _empty_query_data() -> VaultSecretInventoryQueryData:
    return VaultSecretInventoryQueryData(
        vault_secret_engines=[],
        vault_policies=[],
        vault_roles=[],
        roles=[],
        external_resources_settings=[],
        external_resources_modules=[],
        namespaces=[],
    )


def test_mr_creates_file_when_missing(mocker: MockerFixture) -> None:
    gitlab_cli = mocker.MagicMock()
    gitlab_cli.get_file.return_value = None

    mr = UpdateVaultSecretInventoryReport(
        report_content="# Report\n",
        report_path=Path("vault-secret-inventory.md"),
    )
    mr.process(gitlab_cli)

    assert not mr.cancelled
    gitlab_cli.create_file.assert_called_once_with(
        branch_name=mr.branch,
        file_path="vault-secret-inventory.md",
        commit_message="create vault-secret-inventory.md",
        content="# Report\n",
    )
    gitlab_cli.update_file.assert_not_called()


def test_mr_updates_file_when_changed(mocker: MockerFixture) -> None:
    gitlab_cli = mocker.MagicMock()
    gitlab_cli.get_file.return_value = b"# Old Report\n"

    mr = UpdateVaultSecretInventoryReport(
        report_content="# New Report\n",
        report_path=Path("vault-secret-inventory.md"),
    )
    mr.process(gitlab_cli)

    assert not mr.cancelled
    gitlab_cli.update_file.assert_called_once_with(
        branch_name=mr.branch,
        file_path="vault-secret-inventory.md",
        commit_message="update vault-secret-inventory.md",
        content="# New Report\n",
    )
    gitlab_cli.create_file.assert_not_called()


def test_mr_preview_checks_duplicate_unchanged_create_and_update(
    mocker: MockerFixture,
) -> None:
    mr = UpdateVaultSecretInventoryReport(
        report_content="# New Report\n",
        report_path=Path("vault-secret-inventory.md"),
    )

    # Existing open MR short-circuits before reading the file
    gitlab_cli = mocker.MagicMock()
    gitlab_cli.main_branch = "master"
    gitlab_cli.mr_exists.return_value = True
    assert mr.preview(gitlab_cli) is None
    gitlab_cli.get_file.assert_not_called()

    # Unchanged file returns None
    gitlab_cli = mocker.MagicMock()
    gitlab_cli.main_branch = "master"
    gitlab_cli.mr_exists.return_value = False
    gitlab_cli.get_file.return_value = b"# New Report\n"
    assert mr.preview(gitlab_cli) is None

    # Missing file previews create without writing
    gitlab_cli = mocker.MagicMock()
    gitlab_cli.main_branch = "master"
    gitlab_cli.mr_exists.return_value = False
    gitlab_cli.get_file.return_value = None
    assert mr.preview(gitlab_cli) == "create"
    gitlab_cli.create_file.assert_not_called()

    # Changed file previews update without writing
    gitlab_cli = mocker.MagicMock()
    gitlab_cli.main_branch = "master"
    gitlab_cli.mr_exists.return_value = False
    gitlab_cli.get_file.return_value = b"# Old Report\n"
    assert mr.preview(gitlab_cli) == "update"
    gitlab_cli.update_file.assert_not_called()


def test_mr_cancels_when_unchanged(mocker: MockerFixture) -> None:
    gitlab_cli = mocker.MagicMock()
    gitlab_cli.get_file.return_value = b"# Same Report\n"

    mr = UpdateVaultSecretInventoryReport(
        report_content="# Same Report\n",
        report_path=Path("vault-secret-inventory.md"),
    )
    with pytest.raises(CancelMergeRequestError):
        mr.process(gitlab_cli)

    assert mr.cancelled
    gitlab_cli.create_file.assert_not_called()
    gitlab_cli.update_file.assert_not_called()


def test_reporter_cli_dry_run_delegates_to_preview_without_submit(
    mocker: MockerFixture,
) -> None:
    mocker.patch("tools.vault_secret_inventory_reporter.init_env")
    mocker.patch("tools.vault_secret_inventory_reporter.gql")
    mocker.patch(
        "tools.vault_secret_inventory_reporter.query_inventory_data",
        return_value=_empty_query_data(),
    )
    mock_submit = mocker.patch.object(UpdateVaultSecretInventoryReport, "submit")
    mock_mr_cli = mocker.MagicMock(spec=GitLabApi)
    mock_mr_cli.main_branch = "master"
    mock_mr_cli.mr_exists.return_value = False
    mock_mr_cli.get_file.return_value = None
    mock_gateway = mocker.patch(
        "tools.vault_secret_inventory_reporter.mr_client_gateway.init"
    )
    mock_gateway.return_value.__enter__.return_value = mock_mr_cli

    result = CliRunner().invoke(
        main,
        [
            "--config",
            "config.toml",
            "--gitlab-project-id",
            "1234",
            "--vault-instance",
            "https://vault.devshift.net",
            "--report-path",
            "reports/vault-secret-inventory.md",
            "--dry-run",
        ],
    )

    assert result.exit_code == 0
    mock_mr_cli.mr_exists.assert_called_once_with(
        title="[vault_secret_inventory_report_mr] update reports/vault-secret-inventory.md"
    )
    mock_mr_cli.get_file.assert_called_once_with(
        path="reports/vault-secret-inventory.md", ref="master"
    )
    mock_submit.assert_not_called()


def test_reporter_cli_dry_run_skips_when_mr_already_exists(
    mocker: MockerFixture,
) -> None:
    mocker.patch("tools.vault_secret_inventory_reporter.init_env")
    mocker.patch("tools.vault_secret_inventory_reporter.gql")
    mocker.patch(
        "tools.vault_secret_inventory_reporter.query_inventory_data",
        return_value=_empty_query_data(),
    )
    mock_submit = mocker.patch.object(UpdateVaultSecretInventoryReport, "submit")
    mock_mr_cli = mocker.MagicMock(spec=GitLabApi)
    mock_mr_cli.main_branch = "master"
    mock_mr_cli.mr_exists.return_value = True
    mock_gateway = mocker.patch(
        "tools.vault_secret_inventory_reporter.mr_client_gateway.init"
    )
    mock_gateway.return_value.__enter__.return_value = mock_mr_cli

    result = CliRunner().invoke(
        main,
        [
            "--config",
            "config.toml",
            "--gitlab-project-id",
            "1234",
            "--vault-instance",
            "https://vault.devshift.net",
            "--report-path",
            "reports/vault-secret-inventory.md",
            "--dry-run",
        ],
    )

    assert result.exit_code == 0
    mock_mr_cli.mr_exists.assert_called_once_with(
        title="[vault_secret_inventory_report_mr] update reports/vault-secret-inventory.md"
    )
    mock_mr_cli.get_file.assert_not_called()
    mock_submit.assert_not_called()


def test_reporter_cli_submits_mr_when_not_dry_run(mocker: MockerFixture) -> None:
    mocker.patch("tools.vault_secret_inventory_reporter.init_env")
    mocker.patch("tools.vault_secret_inventory_reporter.gql")
    mocker.patch(
        "tools.vault_secret_inventory_reporter.query_inventory_data",
        return_value=_empty_query_data(),
    )
    mock_mr_cls = mocker.patch(
        "tools.vault_secret_inventory_reporter.UpdateVaultSecretInventoryReport"
    )
    mock_gateway = mocker.patch(
        "tools.vault_secret_inventory_reporter.mr_client_gateway.init"
    )
    mock_mr_cli = mock_gateway.return_value.__enter__.return_value

    result = CliRunner().invoke(
        main,
        [
            "--config",
            "config.toml",
            "--gitlab-project-id",
            "1234",
            "--vault-instance",
            "https://vault.devshift.net",
            "--report-path",
            "reports/vault-secret-inventory.md",
            "--no-dry-run",
        ],
    )

    assert result.exit_code == 0
    mock_mr_cls.assert_called_once()
    kwargs = mock_mr_cls.call_args.kwargs
    assert kwargs["report_path"] == Path("reports/vault-secret-inventory.md")
    assert "# Vault Secret Inventory Report" in kwargs["report_content"]
    mock_mr_cls.return_value.submit.assert_called_once_with(cli=mock_mr_cli)
