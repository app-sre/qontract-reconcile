from __future__ import annotations

from typing import TYPE_CHECKING

import pytest
import yaml

from reconcile.gql_definitions.integrations.integrations import (
    AWSAccountShardSpecOverrideV1,
    IntegrationSpecExtraEnvV1,
    IntegrationSpecLogsV1,
)
from reconcile.integrations_manager import (
    HelmIntegrationSpec,
    ShardSpec,
    build_helm_values,
)
from reconcile.test.fixtures import Fixtures
from reconcile.utils import helm

if TYPE_CHECKING:
    from collections.abc import (
        Callable,
        Sequence,
    )

fxt = Fixtures("helm")


@pytest.fixture
def helm_integration_specs(
    gql_class_factory: Callable[..., HelmIntegrationSpec],
) -> list[HelmIntegrationSpec]:
    i1 = gql_class_factory(
        HelmIntegrationSpec,
        {
            "name": "integ",
            "resources": {
                "requests": {
                    "cpu": "123",
                    "memory": "45Mi",
                },
                "limits": {
                    "memory": "90Mi",
                },
            },
            "shard_specs": [
                {
                    "shard_id": "0",
                    "shards": "1",
                    "shard_name_suffix": "",
                }
            ],
        },
    )
    return [i1]


def test_template_basic(helm_integration_specs: Sequence[HelmIntegrationSpec]) -> None:
    template = helm.template(build_helm_values(helm_integration_specs))
    expected = yaml.safe_load(fxt.get("basic.yml"))
    assert template == expected


def test_template_cache(helm_integration_specs: Sequence[HelmIntegrationSpec]) -> None:
    helm_integration_specs[0].cache = True
    template = helm.template(build_helm_values(helm_integration_specs))
    expected = yaml.safe_load(fxt.get("cache.yml"))
    assert template == expected


def test_template_cache_storage_vars(
    helm_integration_specs: Sequence[HelmIntegrationSpec],
) -> None:
    helm_integration_specs[0].cache = True
    helm_integration_specs[0].storage = "25Gi"
    helm_integration_specs[0].storage_class_name = "gp2-csi"
    template = helm.template(build_helm_values(helm_integration_specs))
    expected = yaml.safe_load(fxt.get("cache_storage_vars.yml"))
    assert template == expected


def test_template_command(
    helm_integration_specs: Sequence[HelmIntegrationSpec],
) -> None:
    helm_integration_specs[0].command = "app-interface-metrics-exporter"
    template = helm.template(build_helm_values(helm_integration_specs))
    expected = yaml.safe_load(fxt.get("command.yml"))
    assert template == expected


def test_template_disable_unleash(
    helm_integration_specs: Sequence[HelmIntegrationSpec],
) -> None:
    helm_integration_specs[0].disable_unleash = True
    template = helm.template(build_helm_values(helm_integration_specs))
    expected = yaml.safe_load(fxt.get("disable_unleash.yml"))
    assert template == expected


def test_template_enable_google_chat(
    helm_integration_specs: Sequence[HelmIntegrationSpec],
) -> None:
    helm_integration_specs[0].logs = IntegrationSpecLogsV1(
        slack=None, googleChat=True, slackErrorFilter=None, govSlack=None
    )
    template = helm.template(build_helm_values(helm_integration_specs))
    expected = yaml.safe_load(fxt.get("enable_google_chat.yml"))
    assert template == expected


def test_template_extra_args(
    helm_integration_specs: Sequence[HelmIntegrationSpec],
) -> None:
    helm_integration_specs[0].shard_specs[0].extra_args = "--test-extra-args"
    template = helm.template(build_helm_values(helm_integration_specs))
    expected = yaml.safe_load(fxt.get("extra_args.yml"))
    assert template == expected


def test_template_extra_args_with_embedded_quotes(
    helm_integration_specs: Sequence[HelmIntegrationSpec],
) -> None:
    """extra_args values containing literal double quotes (e.g. embedded JSON, as used
    by --keycloak-instances) must not break the rendered YAML."""
    extra_args = (
        '--keycloak-instances \'[{"url": "https://sso.example.com", '
        '"secret": {"secret_manager_url": "https://vault.example.com:8200", '
        '"path": "some/path"}}]\''
    )
    helm_integration_specs[0].shard_specs[0].extra_args = extra_args
    template = helm.template(build_helm_values(helm_integration_specs))
    expected = yaml.safe_load(fxt.get("extra_args_with_embedded_quotes.yml"))
    assert template == expected


def test_template_extra_env(
    helm_integration_specs: Sequence[HelmIntegrationSpec],
) -> None:
    helm_integration_specs[0].extra_env = [
        IntegrationSpecExtraEnvV1(
            name=None, value=None, secretName="secret", secretKey="key"
        ),
        IntegrationSpecExtraEnvV1(
            name="name",
            value="value",
            secretName=None,
            secretKey=None,
        ),
    ]
    template = helm.template(build_helm_values(helm_integration_specs))
    expected = yaml.safe_load(fxt.get("extra_env.yml"))
    assert template == expected


def test_template_internal_certificates(
    helm_integration_specs: Sequence[HelmIntegrationSpec],
) -> None:
    helm_integration_specs[0].internal_certificates = True
    template = helm.template(build_helm_values(helm_integration_specs))
    expected = yaml.safe_load(fxt.get("internal_certificates.yml"))
    assert template == expected


def test_template_logs_slack(
    helm_integration_specs: Sequence[HelmIntegrationSpec],
) -> None:
    helm_integration_specs[0].logs = IntegrationSpecLogsV1(
        slack=True, googleChat=None, slackErrorFilter=None, govSlack=None
    )
    template = helm.template(build_helm_values(helm_integration_specs))
    expected = yaml.safe_load(fxt.get("logs_slack.yml"))
    assert template == expected


@pytest.mark.parametrize(
    ("trigger", "slack", "webhook_variable", "secret_key"),
    [
        (False, False, "SLACK_WEBHOOK_URL", "slack.webhook_url"),
        (True, False, "SLACK_TRIGGERS_WEBHOOK_URL", "slack.triggers_url"),
        (False, True, "SLACK_WEBHOOK_URL", "slack.webhook_url"),
    ],
)
def test_template_logs_gov_slack(
    helm_integration_specs: Sequence[HelmIntegrationSpec],
    trigger: bool,
    slack: bool,
    webhook_variable: str,
    secret_key: str,
) -> None:
    integration = helm_integration_specs[0]
    integration.trigger = trigger
    integration.logs = IntegrationSpecLogsV1(
        slack=slack, googleChat=None, slackErrorFilter=None, govSlack=True
    )
    template = helm.template(build_helm_values(helm_integration_specs))
    deployment = next(obj for obj in template["objects"] if obj["kind"] == "Deployment")
    pod = deployment["spec"]["template"]["spec"]

    containers = {container["name"]: container for container in pod["containers"]}
    assert any(env["name"] == "LOG_FILE" for env in containers["int"]["env"])
    assert any(
        mount["name"] == "logs" for mount in containers["fluentd"]["volumeMounts"]
    )

    config = next(c for c in pod["initContainers"] if c["name"] == "config")
    env = {entry["name"]: entry for entry in config["env"]}
    assert env[webhook_variable]["valueFrom"]["secretKeyRef"] == {
        "name": "app-interface",
        "key": secret_key,
    }
    assert f"webhook_url ${{{webhook_variable}}}" in config["args"][0]
    assert config["args"][0].count("@type slack") == 1


def test_template_shards(
    gql_class_factory: Callable[..., ShardSpec],
    helm_integration_specs: Sequence[HelmIntegrationSpec],
) -> None:
    helm_integration_specs[0].shard_specs = [
        gql_class_factory(
            ShardSpec,
            {
                "shard_id": "0",
                "shards": "2",
                "shard_name_suffix": "-0",
            },
        ),
        gql_class_factory(
            ShardSpec,
            {
                "shard_id": "1",
                "shards": "2",
                "shard_name_suffix": "-1",
            },
        ),
    ]
    template = helm.template(build_helm_values(helm_integration_specs))
    expected = yaml.safe_load(fxt.get("shards.yml"))
    assert template == expected


def test_template_aws_account_shards(
    gql_class_factory: Callable[..., ShardSpec],
    helm_integration_specs: Sequence[HelmIntegrationSpec],
) -> None:
    helm_integration_specs[0].shard_specs = [
        gql_class_factory(
            ShardSpec,
            {
                "shard_id": "0",
                "shards": "2",
                "shard_name_suffix": "-acc-1",
                "extra_args": "--account-name acc-1",
            },
        ),
        gql_class_factory(
            ShardSpec,
            {
                "shard_id": "1",
                "shards": "2",
                "shard_name_suffix": "-acc-2",
                "extra_args": "--account-name acc-2",
            },
        ),
    ]
    template = helm.template(build_helm_values(helm_integration_specs))
    expected = yaml.safe_load(fxt.get("aws_account_shards.yml"))
    assert template == expected


@pytest.fixture
def aws_shard_spec_override(
    gql_class_factory: Callable[..., AWSAccountShardSpecOverrideV1],
) -> AWSAccountShardSpecOverrideV1:
    return gql_class_factory(
        AWSAccountShardSpecOverrideV1,
        {
            "shard": {"name": "acc-2"},
            "imageRef": "foobar",
            "resources": {
                "requests": {"cpu": "200m", "memory": "200Mi"},
                "limits": {"memory": "300Mi"},
            },
        },
    )


def test_template_aws_account_shard_spec_override(
    aws_shard_spec_override: AWSAccountShardSpecOverrideV1,
    gql_class_factory: Callable[..., ShardSpec],
    helm_integration_specs: Sequence[HelmIntegrationSpec],
) -> None:
    helm_integration_specs[0].shard_specs = [
        gql_class_factory(
            ShardSpec,
            {
                "shard_id": "0",
                "shards": "2",
                "shard_name_suffix": "-acc-1",
                "extra_args": "--account-name acc-1",
            },
        ),
        gql_class_factory(
            ShardSpec,
            {
                "shard_id": "1",
                "shards": "2",
                "shard_name_suffix": "-acc-2",
                "extra_args": "--account-name acc-2",
            },
        ),
    ]

    helm_integration_specs[0].shard_specs[
        1
    ].shard_spec_overrides = aws_shard_spec_override
    template = helm.template(build_helm_values(helm_integration_specs))
    expected = yaml.safe_load(fxt.get("aws_account_shard_spec_override.yml"))
    assert template == expected


def test_template_aws_account_shard_disabled(
    aws_shard_spec_override: AWSAccountShardSpecOverrideV1,
    gql_class_factory: Callable[..., ShardSpec],
    helm_integration_specs: Sequence[HelmIntegrationSpec],
) -> None:
    helm_integration_specs[0].shard_specs = [
        gql_class_factory(
            ShardSpec,
            {
                "shard_id": "0",
                "shards": "2",
                "shard_name_suffix": "-acc-1",
                "extra_args": "--account-name acc-1",
            },
        ),
        gql_class_factory(
            ShardSpec,
            {
                "shard_id": "1",
                "shards": "2",
                "shard_name_suffix": "-acc-2",
                "extra_args": "--account-name acc-2",
            },
        ),
    ]
    aws_shard_spec_override.image_ref = None
    aws_shard_spec_override.resources = None
    aws_shard_spec_override.disabled = True

    helm_integration_specs[0].shard_specs[
        1
    ].shard_spec_overrides = aws_shard_spec_override

    template = helm.template(build_helm_values(helm_integration_specs))
    expected = yaml.safe_load(fxt.get("aws_account_shard_disabled.yml"))
    assert template == expected


def test_template_sleep_duration(
    helm_integration_specs: Sequence[HelmIntegrationSpec],
) -> None:
    helm_integration_specs[0].sleep_duration_secs = "29"
    template = helm.template(build_helm_values(helm_integration_specs))
    expected = yaml.safe_load(fxt.get("sleep_duration.yml"))
    assert template == expected


def test_template_state(helm_integration_specs: Sequence[HelmIntegrationSpec]) -> None:
    helm_integration_specs[0].state = True
    template = helm.template(build_helm_values(helm_integration_specs))
    expected = yaml.safe_load(fxt.get("state.yml"))
    assert template == expected


def test_template_storage(
    helm_integration_specs: Sequence[HelmIntegrationSpec],
) -> None:
    helm_integration_specs[0].storage = "13Mi"
    template = helm.template(build_helm_values(helm_integration_specs))
    expected = yaml.safe_load(fxt.get("storage.yml"))
    assert template == expected


def test_template_trigger(
    helm_integration_specs: Sequence[HelmIntegrationSpec],
) -> None:
    helm_integration_specs[0].trigger = True
    template = helm.template(build_helm_values(helm_integration_specs))
    expected = yaml.safe_load(fxt.get("trigger.yml"))
    assert template == expected


def test_template_exclude_service(
    helm_integration_specs: Sequence[HelmIntegrationSpec],
) -> None:
    values = build_helm_values(helm_integration_specs)
    values["excludeService"] = True
    template = helm.template(values)
    expected = yaml.safe_load(fxt.get("exclude_service.yml"))
    assert template == expected


def test_template_integrations_manager(
    helm_integration_specs: Sequence[HelmIntegrationSpec],
) -> None:
    helm_integration_specs[0].name = "integrations-manager"
    template = helm.template(build_helm_values(helm_integration_specs))
    expected = yaml.safe_load(fxt.get("integrations_manager.yml"))
    assert template == expected


def test_template_environment_aware(
    helm_integration_specs: Sequence[HelmIntegrationSpec],
) -> None:
    helm_integration_specs[0].environment_aware = True
    template = helm.template(build_helm_values(helm_integration_specs))
    expected = yaml.safe_load(fxt.get("environment_aware.yml"))
    assert template == expected


@pytest.fixture
def helm_integration_specs_cron(
    gql_class_factory: Callable[..., HelmIntegrationSpec],
) -> list[HelmIntegrationSpec]:
    c1 = gql_class_factory(
        HelmIntegrationSpec,
        {
            "name": "integ",
            "resources": {
                "requests": {
                    "cpu": "123",
                    "memory": "45Mi",
                },
                "limits": {
                    "memory": "90Mi",
                },
            },
            "cron": "* * * * *",
        },
    )
    return [c1]


def test_template_cron(
    helm_integration_specs_cron: Sequence[HelmIntegrationSpec],
) -> None:
    template = helm.template(build_helm_values(helm_integration_specs_cron))
    expected = yaml.safe_load(fxt.get("cron.yml"))
    assert template == expected


def test_template_cron_dashdotdb(
    helm_integration_specs_cron: Sequence[HelmIntegrationSpec],
) -> None:
    helm_integration_specs_cron[0].dashdotdb = True
    template = helm.template(build_helm_values(helm_integration_specs_cron))
    expected = yaml.safe_load(fxt.get("dashdotdb.yml"))
    assert template == expected


def test_template_cron_concurrency_policy(
    helm_integration_specs_cron: Sequence[HelmIntegrationSpec],
) -> None:
    helm_integration_specs_cron[0].concurrency_policy = "Forbid"
    template = helm.template(build_helm_values(helm_integration_specs_cron))
    expected = yaml.safe_load(fxt.get("concurrency_policy.yml"))
    assert template == expected


def test_template_cron_restart_policy(
    helm_integration_specs_cron: Sequence[HelmIntegrationSpec],
) -> None:
    helm_integration_specs_cron[0].restart_policy = "Always"
    template = helm.template(build_helm_values(helm_integration_specs_cron))
    expected = yaml.safe_load(fxt.get("restart_policy.yml"))
    assert template == expected


def test_template_cron_success_history(
    helm_integration_specs_cron: Sequence[HelmIntegrationSpec],
) -> None:
    helm_integration_specs_cron[0].successful_job_history_limit = 42
    template = helm.template(build_helm_values(helm_integration_specs_cron))
    expected = yaml.safe_load(fxt.get("success_history.yml"))
    assert template == expected


def test_template_cron_failure_history(
    helm_integration_specs_cron: Sequence[HelmIntegrationSpec],
) -> None:
    helm_integration_specs_cron[0].failed_job_history_limit = 24
    template = helm.template(build_helm_values(helm_integration_specs_cron))
    expected = yaml.safe_load(fxt.get("failure_history.yml"))
    assert template == expected


def test_template_cron_enable_pushgateway(
    helm_integration_specs_cron: Sequence[HelmIntegrationSpec],
) -> None:
    helm_integration_specs_cron[0].enable_pushgateway = True
    template = helm.template(build_helm_values(helm_integration_specs_cron))
    expected = yaml.safe_load(fxt.get("enable_pushgateway.yml"))
    assert template == expected
