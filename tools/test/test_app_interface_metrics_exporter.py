from __future__ import annotations

from collections import Counter
from typing import TYPE_CHECKING

import pytest
from click.testing import CliRunner

from tools.app_interface_metrics_exporter import (
    OverviewOnboardingStatus,
    VaultSecretInventoryMetric,
    main,
)
from tools.cli_commands.secret_inventory import SecretInventoryMetricBucket

if TYPE_CHECKING:
    from pytest_mock import MockerFixture


@pytest.fixture
def onboarding_status() -> Counter:
    return Counter({
        "OnBoarded": 2,
    })


@pytest.fixture
def repo_inventory() -> Counter:
    return Counter({
        "app-sre": 5,
    })


@pytest.fixture
def secret_inventory_buckets() -> Counter[SecretInventoryMetricBucket]:
    return Counter({
        SecretInventoryMetricBucket(
            mount="osd-sre",
            kv_version="kv-v2",
            owner_source="vault-rbac-write",
            classified="false",
            shared="false",
        ): 3,
    })


def test_app_interface_metrics_exporter_main(
    mocker: MockerFixture,
    onboarding_status: Counter,
    repo_inventory: Counter,
) -> None:
    mocked_metrics = mocker.patch("tools.app_interface_metrics_exporter.metrics")
    mocked_init_env = mocker.patch("tools.app_interface_metrics_exporter.init_env")
    mocker.patch("tools.app_interface_metrics_exporter.gql")
    mocker.patch(
        "tools.app_interface_metrics_exporter.get_onboarding_status",
        return_value=onboarding_status,
    )
    mocker.patch(
        "tools.app_interface_metrics_exporter.get_tf_repo_inventory",
        return_value=repo_inventory,
    )
    mocked_query_inventory = mocker.patch(
        "tools.app_interface_metrics_exporter.query_inventory_data",
    )

    result = CliRunner().invoke(
        main,
        ["--config", "config.toml", "--log-level", "DEBUG"],
    )

    assert result.exit_code == 0
    mocked_query_inventory.assert_not_called()
    mocked_metrics.set_gauge.assert_any_call(
        OverviewOnboardingStatus(
            integration="app-interface-metrics-exporter",
            status="OnBoarded",
        ),
        2,
    )
    mocked_init_env.assert_called_with(
        config_file="config.toml",
        log_level="DEBUG",
    )


def test_app_interface_metrics_exporter_with_vault_instance(
    mocker: MockerFixture,
    onboarding_status: Counter,
    repo_inventory: Counter,
    secret_inventory_buckets: Counter[SecretInventoryMetricBucket],
) -> None:
    mocked_metrics = mocker.patch("tools.app_interface_metrics_exporter.metrics")
    mocker.patch("tools.app_interface_metrics_exporter.init_env")
    mocker.patch("tools.app_interface_metrics_exporter.gql")
    mocker.patch(
        "tools.app_interface_metrics_exporter.get_onboarding_status",
        return_value=onboarding_status,
    )
    mocker.patch(
        "tools.app_interface_metrics_exporter.get_tf_repo_inventory",
        return_value=repo_inventory,
    )
    mocker.patch(
        "tools.app_interface_metrics_exporter.get_configured_vault_server",
        return_value="https://vault.devshift.net",
    )
    mocker.patch(
        "tools.app_interface_metrics_exporter.query_inventory_data",
        return_value={},
    )
    mocker.patch(
        "tools.app_interface_metrics_exporter.build_inventory",
        return_value=[],
    )
    mocker.patch(
        "tools.app_interface_metrics_exporter.compute_metric_buckets",
        return_value=secret_inventory_buckets,
    )

    result = CliRunner().invoke(
        main,
        [
            "--config",
            "config.toml",
            "--vault-instance",
            "https://vault.devshift.net",
        ],
    )

    assert result.exit_code == 0
    mocked_metrics.set_gauge.assert_any_call(
        VaultSecretInventoryMetric(
            integration="app-interface-metrics-exporter",
            mount="osd-sre",
            kv_version="kv-v2",
            owner_source="vault-rbac-write",
            classified="false",
            shared="false",
        ),
        3,
    )
