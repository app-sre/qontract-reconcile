from __future__ import annotations

from collections import Counter
from typing import TYPE_CHECKING

import pytest
from click.testing import CliRunner

from reconcile.utils import metrics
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
    mocked_build = mocker.patch(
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
            "--vault-output-path",
            "app-sre/integrations-output",
        ],
    )

    assert result.exit_code == 0
    assert (
        mocked_build.call_args.kwargs["erv1_vault_output_path"]
        == "app-sre/integrations-output"
    )
    mocked_metrics.transactional_metrics.assert_called_once_with(
        "vault-secret-inventory"
    )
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


def test_app_interface_metrics_exporter_requires_vault_output_path_when_scoped(
    mocker: MockerFixture,
) -> None:
    mocker.patch("tools.app_interface_metrics_exporter.init_env")
    mocker.patch(
        "tools.app_interface_metrics_exporter.get_configured_vault_server",
        return_value="https://vault.devshift.net",
    )
    mocker.patch(
        "tools.app_interface_metrics_exporter.get_configured_vault_output_path",
        return_value=None,
    )
    mocked_query_inventory = mocker.patch(
        "tools.app_interface_metrics_exporter.query_inventory_data",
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

    assert result.exit_code != 0
    assert "--vault-output-path" in result.output
    mocked_query_inventory.assert_not_called()


def test_app_interface_metrics_exporter_transactional_metrics_replaces_stale_buckets(
    mocker: MockerFixture,
    onboarding_status: Counter,
    repo_inventory: Counter,
) -> None:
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

    unclassified = SecretInventoryMetricBucket(
        mount="osd-sre",
        kv_version="kv-v2",
        owner_source="vault-rbac-write",
        classified="false",
        shared="false",
    )
    classified = SecretInventoryMetricBucket(
        mount="osd-sre",
        kv_version="kv-v2",
        owner_source="vault-rbac-write",
        classified="true",
        shared="false",
    )
    mocked_buckets = mocker.patch(
        "tools.app_interface_metrics_exporter.compute_metric_buckets",
        side_effect=[
            Counter({unclassified: 3, classified: 1}),
            Counter({classified: 4}),
            Counter(),
        ],
    )

    container = metrics.MetricsContainer()
    previous = metrics._STATE.get_current_container()
    metrics._STATE.set_current_container(container)
    cli_args = [
        "--config",
        "config.toml",
        "--vault-instance",
        "https://vault.devshift.net",
        "--vault-output-path",
        "app-sre/integrations-output",
    ]
    try:

        def _collect_samples() -> dict[str, list[tuple[dict[str, str], float]]]:
            collected: dict[str, list[tuple[dict[str, str], float]]] = {}
            for metric in container.collect():
                collected[metric.name] = [
                    (dict(s.labels), s.value) for s in metric.samples
                ]
            return collected

        # Run 1: both unclassified and classified buckets published
        res1 = CliRunner().invoke(main, cli_args)
        assert res1.exit_code == 0, res1.output
        samples1 = _collect_samples()
        inv1 = samples1["qontract_reconcile_vault_secret_inventory"]
        assert len(inv1) == 2
        assert samples1["qontract_reconcile_onboarding_status"] == [
            (
                {
                    "integration": "app-interface-metrics-exporter",
                    "status": "OnBoarded",
                },
                2,
            )
        ]
        assert samples1["qontract_reconcile_terraform_repo_inventory"] == [
            (
                {
                    "integration": "app-interface-metrics-exporter",
                    "aws_account": "app-sre",
                },
                5,
            )
        ]

        # Run 2: unclassified bucket disappears, classified bucket updates to 4
        res2 = CliRunner().invoke(main, cli_args)
        assert res2.exit_code == 0, res2.output
        samples2 = _collect_samples()
        inv2 = samples2["qontract_reconcile_vault_secret_inventory"]
        assert len(inv2) == 1
        assert inv2[0][0]["classified"] == "true"
        assert inv2[0][1] == 4
        assert "qontract_reconcile_onboarding_status" in samples2
        assert "qontract_reconcile_terraform_repo_inventory" in samples2

        # Run 3: empty inventory removes all inventory buckets while preserving other metrics
        res3 = CliRunner().invoke(main, cli_args)
        assert res3.exit_code == 0, res3.output
        samples3 = _collect_samples()
        assert samples3.get("qontract_reconcile_vault_secret_inventory", []) == []
        assert "qontract_reconcile_onboarding_status" in samples3
        assert "qontract_reconcile_terraform_repo_inventory" in samples3
        assert mocked_buckets.call_count == 3
    finally:
        metrics._STATE.set_current_container(previous)
