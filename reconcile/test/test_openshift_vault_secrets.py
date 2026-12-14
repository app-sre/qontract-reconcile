from __future__ import annotations

import logging
from pathlib import Path
from typing import TYPE_CHECKING, Any
from unittest.mock import MagicMock, call

import pytest
import yaml

from reconcile import openshift_base as ob
from reconcile import openshift_resources_base as orb
from reconcile import openshift_vault_secrets as sut
from reconcile.utils.oc import FieldIsImmutableError
from reconcile.utils.openshift_resource import OpenshiftResource, ResourceInventory

if TYPE_CHECKING:
    from pytest_mock import MockerFixture

MR_215615_BASE_SHA = "f61443f7bc33331624205356f2e7ddf98bf2b754"
MR_215615_HEAD_SHA = "ebcc96f4ad7a0e0af5a810e1dad6ec2aabe17412"
MR_215615_FIXTURES = Path(__file__).parent / "fixtures/openshift_vault_secrets"
MR_215615_REMOVED_PATH = (
    "insights/secrets/insights-prod/playbook-dispatcher-prod/auth-psk-config-manager"
)
MR_215615_RETAINED_CONTROL_PATH = (
    "insights/secrets/insights-prod/playbook-dispatcher-prod/retained-sibling-control"
)
SECRET_NAME = "referenced-secret"


def _pod(name: str, secret_name: str, phase: str | None = None) -> dict[str, Any]:
    pod: dict[str, Any] = {
        "apiVersion": "v1",
        "kind": "Pod",
        "metadata": {"name": name},
        "spec": {
            "volumes": [{"name": "data", "secret": {"secretName": secret_name}}],
            "containers": [{"name": "consumer"}],
        },
    }
    if phase is not None:
        pod["status"] = {"phase": phase}
    return pod


def _desired_secret(name: str) -> OpenshiftResource:
    return OpenshiftResource(
        body={
            "apiVersion": "v1",
            "kind": "Secret",
            "metadata": {"name": name},
        },
        integration=sut.QONTRACT_INTEGRATION,
        integration_version=sut.QONTRACT_INTEGRATION_VERSION,
        validate_k8s_object=False,
    )


def _managed_secret(name: str) -> OpenshiftResource:
    return _desired_secret(name).annotate(canonicalize=False)


def _set_pods(oc: MagicMock, pods: list[dict[str, Any]]) -> None:
    oc.get.return_value = {"items": pods}


def _apply_options(
    *,
    dry_run: bool,
    deletion_gate: ob.ResourceDeletionGate | None,
) -> ob.ApplyOptions:
    return ob.ApplyOptions(
        dry_run=dry_run,
        no_dry_run_skip_compare=False,
        wait_for_namespace=False,
        recycle_pods=True,
        take_over=False,
        override_enable_deletion=None,
        caller=None,
        all_callers=None,
        privileged=False,
        enable_deletion=True,
        deletion_gate=deletion_gate,
    )


@pytest.mark.parametrize(
    "pod_spec",
    [
        pytest.param(
            {
                "containers": [],
                "volumes": [{"secret": {"secretName": SECRET_NAME}}],
            },
            id="secret-volume",
        ),
        pytest.param(
            {
                "containers": [],
                "volumes": [
                    {"projected": {"sources": [{"secret": {"name": SECRET_NAME}}]}}
                ],
            },
            id="projected-secret",
        ),
        pytest.param(
            {
                "containers": [],
                "volumes": [{"azureFile": {"secretName": SECRET_NAME}}],
            },
            id="azure-file",
        ),
        *[
            pytest.param(
                {
                    "containers": [],
                    "volumes": [{plugin: {"secretRef": {"name": SECRET_NAME}}}],
                },
                id=plugin,
            )
            for plugin in (
                "cephfs",
                "cinder",
                "flexVolume",
                "iscsi",
                "rbd",
                "scaleIO",
                "storageos",
            )
        ],
        pytest.param(
            {
                "containers": [],
                "volumes": [{"csi": {"nodePublishSecretRef": {"name": SECRET_NAME}}}],
            },
            id="csi-node-publish-secret",
        ),
        *[
            pytest.param(
                {
                    "containers": [] if field != "containers" else [container],
                    **({field: [container]} if field != "containers" else {}),
                },
                id=f"{field}-{reference_id}",
            )
            for field in ("containers", "initContainers", "ephemeralContainers")
            for reference_id, container in (
                (
                    "env-from",
                    {"envFrom": [{"secretRef": {"name": SECRET_NAME}}]},
                ),
                (
                    "env",
                    {
                        "env": [
                            {
                                "valueFrom": {
                                    "secretKeyRef": {
                                        "name": SECRET_NAME,
                                        "key": "value",
                                    }
                                }
                            }
                        ]
                    },
                ),
            )
        ],
        pytest.param(
            {"containers": [], "imagePullSecrets": [{"name": SECRET_NAME}]},
            id="image-pull-secret",
        ),
    ],
)
def test_deletion_detector_covers_every_supported_reference_path(
    pod_spec: dict[str, Any],
) -> None:
    assert sut.get_secret_references_for_deletion_guard(pod_spec) == {SECRET_NAME}


def test_deletion_detector_ignores_unrelated_reference_forms() -> None:
    pod_spec = {
        "containers": [
            {
                "envFrom": [{"configMapRef": {"name": "config"}}],
                "env": [{"valueFrom": {"fieldRef": {"fieldPath": "metadata.name"}}}],
            }
        ],
        "volumes": [{"configMap": {"name": "config"}}],
    }

    assert sut.get_secret_references_for_deletion_guard(pod_spec) == set()


@pytest.mark.parametrize(
    "pod_spec",
    [
        pytest.param(
            {"containers": [], "volumes": [{"projected": {}}]},
            id="projected-sources-missing",
        ),
        pytest.param(
            {"containers": [], "volumes": [{"projected": {"sources": None}}]},
            id="projected-sources-null",
        ),
        pytest.param(
            {"containers": [], "volumes": [{"projected": {"sources": []}}]},
            id="projected-sources-empty",
        ),
        pytest.param(
            {"containers": [], "imagePullSecrets": [{}]},
            id="image-pull-name-missing",
        ),
        pytest.param(
            {"containers": [], "imagePullSecrets": [{"name": ""}]},
            id="image-pull-name-empty",
        ),
        *[
            pytest.param(
                {"containers": [], "volumes": [{plugin: {"secretRef": value}}]},
                id=f"{plugin}-secret-ref-{shape}",
            )
            for plugin in (
                "cephfs",
                "cinder",
                "flexVolume",
                "iscsi",
                "rbd",
                "scaleIO",
                "storageos",
            )
            for value, shape in (
                (None, "null"),
                ({}, "missing-name"),
                ({"name": ""}, "empty-name"),
            )
        ],
        *[
            pytest.param(
                {
                    "containers": [],
                    "volumes": [{"csi": {"nodePublishSecretRef": value}}],
                },
                id=f"csi-node-publish-secret-ref-{shape}",
            )
            for value, shape in (
                (None, "null"),
                ({}, "missing-name"),
                ({"name": ""}, "empty-name"),
            )
        ],
    ],
)
def test_deletion_detector_accepts_kubernetes_no_reference_shapes(
    pod_spec: dict[str, Any],
) -> None:
    assert sut.get_secret_references_for_deletion_guard(pod_spec) == set()


@pytest.mark.parametrize(
    "pod_spec",
    [
        pytest.param(
            {"containers": [], "volumes": [{"secret": {}}]},
            id="secret-name-missing",
        ),
        pytest.param(
            {
                "containers": [],
                "volumes": [{"projected": {"sources": [{"secret": {}}]}}],
            },
            id="projected-name-missing",
        ),
        pytest.param(
            {"containers": [{"envFrom": [{"secretRef": "invalid"}]}]},
            id="env-from-not-object",
        ),
        pytest.param(
            {"containers": [{"envFrom": [{"secretRef": {}}]}]},
            id="env-from-name-missing",
        ),
        pytest.param(
            {"containers": [{"env": [{"valueFrom": {"secretKeyRef": {"name": ""}}}]}]},
            id="secret-key-ref-name-empty",
        ),
        pytest.param(
            {
                "containers": [],
                "volumes": [{"csi": {"nodePublishSecretRef": {"name": 1}}}],
            },
            id="csi-name-not-string",
        ),
        pytest.param(
            {"containers": [], "imagePullSecrets": [{"name": None}]},
            id="image-pull-name-not-string",
        ),
        pytest.param({"containers": "invalid"}, id="containers-not-list"),
    ],
)
def test_deletion_detector_rejects_malformed_supported_references(
    pod_spec: dict[str, Any],
) -> None:
    with pytest.raises(sut.SecretReferenceParseError):
        sut.get_secret_references_for_deletion_guard(pod_spec)


def test_secret_usage_advisory_warns_for_live_consumer(
    caplog: pytest.LogCaptureFixture,
) -> None:
    oc = MagicMock()
    _set_pods(oc, [_pod("consumer", SECRET_NAME)])

    sut.SecretUsageAdvisory().check_before_delete(
        oc=oc,
        cluster="cluster",
        namespace="namespace",
        resource_type="Secret",
        resource_name=SECRET_NAME,
    )

    assert "Secret referenced-secret is referenced" in caplog.text
    assert "Pod/consumer" in caplog.text
    assert "deletion will continue" in caplog.text
    oc.get.assert_called_once_with("namespace", "Pod")
    oc.project_exists.assert_not_called()


def test_secret_usage_advisory_scans_for_each_secret(
    caplog: pytest.LogCaptureFixture,
) -> None:
    oc = MagicMock()
    _set_pods(
        oc,
        [
            _pod("first-consumer", "first-secret"),
            _pod("second-consumer", "second-secret"),
        ],
    )
    gate = sut.SecretUsageAdvisory()

    for secret_name in ("first-secret", "second-secret"):
        gate.check_before_delete(
            oc=oc,
            cluster="cluster",
            namespace="namespace",
            resource_type="Secret",
            resource_name=secret_name,
        )

    assert oc.get.call_count == 2
    oc.get.assert_has_calls([
        call("namespace", "Pod"),
        call("namespace", "Pod"),
    ])
    assert "Pod/first-consumer" in caplog.text
    assert "Pod/second-consumer" in caplog.text


def test_secret_usage_advisory_logs_all_consumers_and_sanitizes_names(
    caplog: pytest.LogCaptureFixture,
) -> None:
    oc = MagicMock()
    _set_pods(
        oc,
        [
            _pod("first\nforged", SECRET_NAME),
            _pod("second", SECRET_NAME),
            _pod("not-logged", SECRET_NAME),
        ],
    )

    sut.SecretUsageAdvisory().check_before_delete(
        oc=oc,
        cluster="cluster",
        namespace="namespace",
        resource_type="Secret",
        resource_name=SECRET_NAME,
    )

    assert "referenced by non-terminal Pods" in caplog.text
    assert "Pod/first?forged" in caplog.text
    assert "Pod/second" in caplog.text
    assert "Pod/not-logged" in caplog.text
    assert "first\nforged" not in caplog.text


@pytest.mark.parametrize("phase", ["Failed", "Succeeded"])
def test_secret_usage_advisory_ignores_terminal_pods(
    phase: str,
    caplog: pytest.LogCaptureFixture,
) -> None:
    oc = MagicMock()
    _set_pods(oc, [_pod("consumer", SECRET_NAME, phase)])

    sut.SecretUsageAdvisory().check_before_delete(
        oc=oc,
        cluster="cluster",
        namespace="namespace",
        resource_type="Secret",
        resource_name=SECRET_NAME,
    )

    assert "referenced" not in caplog.text


@pytest.mark.parametrize("phase", [None, "Pending", "Running", "Unknown"])
def test_secret_usage_advisory_warns_for_every_non_terminal_phase(
    phase: str | None,
    caplog: pytest.LogCaptureFixture,
) -> None:
    oc = MagicMock()
    _set_pods(oc, [_pod("consumer", SECRET_NAME, phase)])

    sut.SecretUsageAdvisory().check_before_delete(
        oc=oc,
        cluster="cluster",
        namespace="namespace",
        resource_type="Secret",
        resource_name=SECRET_NAME,
    )

    assert "Secret referenced-secret is referenced" in caplog.text


def test_secret_usage_advisory_ignores_unreferenced_secret(
    caplog: pytest.LogCaptureFixture,
) -> None:
    oc = MagicMock()
    _set_pods(oc, [_pod("consumer", "another-secret")])

    sut.SecretUsageAdvisory().check_before_delete(
        oc=oc,
        cluster="cluster",
        namespace="namespace",
        resource_type="Secret",
        resource_name=SECRET_NAME,
    )

    assert "referenced" not in caplog.text


def test_secret_usage_advisory_ignores_non_secret_deletions() -> None:
    oc = MagicMock()

    sut.SecretUsageAdvisory().check_before_delete(
        oc=oc,
        cluster="cluster",
        namespace="namespace",
        resource_type="ConfigMap",
        resource_name="unrelated",
    )

    oc.get.assert_not_called()


@pytest.mark.parametrize("dry_run", [True, False])
def test_regular_delete_runs_advisory_immediately_before_delete(
    dry_run: bool,
) -> None:
    events: list[str] = []
    oc = MagicMock()

    def get(*_args: Any, **_kwargs: Any) -> dict[str, list[dict[str, Any]]]:
        events.append("inventory")
        return {"items": []}

    oc.get.side_effect = get
    oc.delete.side_effect = lambda *_args, **_kwargs: events.append("delete")
    oc_map = MagicMock()
    oc_map.get_cluster.return_value = oc

    ob.delete(
        dry_run=dry_run,
        oc_map=oc_map,
        cluster="cluster",
        namespace="namespace",
        resource_type="Secret",
        name=SECRET_NAME,
        enable_deletion=True,
        deletion_gate=sut.SecretUsageAdvisory(),
    )

    assert events == (["inventory"] if dry_run else ["inventory", "delete"])
    oc.get.assert_called_once_with("namespace", "Pod")
    oc.project_exists.assert_not_called()


def test_regular_delete_continues_without_exposing_inventory_error(
    caplog: pytest.LogCaptureFixture,
) -> None:
    oc = MagicMock()
    oc.get.side_effect = RuntimeError("sensitive provider detail")
    oc_map = MagicMock()
    oc_map.get_cluster.return_value = oc
    gate = sut.SecretUsageAdvisory()

    for secret_name in (SECRET_NAME, "another-secret"):
        ob.delete(
            dry_run=False,
            oc_map=oc_map,
            cluster="cluster",
            namespace="namespace",
            resource_type="Secret",
            name=secret_name,
            enable_deletion=True,
            deletion_gate=gate,
        )

    assert oc.get.call_count == 2
    oc.get.assert_has_calls([
        call("namespace", "Pod"),
        call("namespace", "Pod"),
    ])
    assert oc.delete.call_count == 2
    assert "RuntimeError" in caplog.text
    assert "sensitive provider detail" not in caplog.text
    assert "deletion will continue" in caplog.text


def test_regular_delete_isolates_malformed_pod_and_warns_for_valid_consumer(
    caplog: pytest.LogCaptureFixture,
) -> None:
    oc = MagicMock()
    _set_pods(
        oc,
        [
            {
                "metadata": {"name": "malformed-consumer"},
                "spec": {"containers": [], "volumes": [{"secret": {}}]},
            },
            _pod("valid-consumer", SECRET_NAME),
        ],
    )
    oc_map = MagicMock()
    oc_map.get_cluster.return_value = oc

    ob.delete(
        dry_run=False,
        oc_map=oc_map,
        cluster="cluster",
        namespace="namespace",
        resource_type="Secret",
        name=SECRET_NAME,
        enable_deletion=True,
        deletion_gate=sut.SecretUsageAdvisory(),
    )

    oc.delete.assert_called_once_with("namespace", "Secret", SECRET_NAME)
    oc.get.assert_called_once_with("namespace", "Pod")
    assert "field=pods[0].spec.volumes[0].secret.secretName" in caplog.text
    assert "Pod/valid-consumer" in caplog.text
    assert "deletion will continue" in caplog.text


def test_immutable_secret_replacement_runs_advisory_before_delete() -> None:
    events: list[str] = []
    oc = MagicMock()
    oc.project_exists.return_value = True

    def apply(*_args: Any, **_kwargs: Any) -> None:
        events.append("apply")
        if events == ["apply"]:
            raise FieldIsImmutableError

    def get(*_args: Any, **_kwargs: Any) -> dict[str, list[dict[str, Any]]]:
        events.append("inventory")
        return {"items": []}

    oc.apply.side_effect = apply
    oc.get.side_effect = get
    oc.delete.side_effect = lambda *_args, **_kwargs: events.append("delete")
    oc_map = MagicMock()
    oc_map.get_cluster.return_value = oc

    ob.apply(
        dry_run=False,
        oc_map=oc_map,
        cluster="cluster",
        namespace="namespace",
        resource_type="Secret",
        resource=_managed_secret(SECRET_NAME),
        wait_for_namespace=False,
        recycle_pods=False,
        deletion_gate=sut.SecretUsageAdvisory(),
    )

    assert events == ["apply", "inventory", "delete", "apply"]
    oc.get.assert_called_once_with("namespace", "Pod")
    oc.project_exists.assert_called_once_with("namespace")
    annotated = oc.apply.call_args_list[0].args[1]
    assert oc.apply.call_args_list == [
        call("namespace", annotated),
        call(namespace="namespace", resource=annotated),
    ]


def test_immutable_secret_replacement_warns_and_continues_for_live_consumer(
    caplog: pytest.LogCaptureFixture,
) -> None:
    oc = MagicMock()
    oc.project_exists.return_value = True
    oc.apply.side_effect = [FieldIsImmutableError, None]
    _set_pods(oc, [_pod("consumer", SECRET_NAME)])
    oc_map = MagicMock()
    oc_map.get_cluster.return_value = oc

    ob.apply(
        dry_run=False,
        oc_map=oc_map,
        cluster="cluster",
        namespace="namespace",
        resource_type="Secret",
        resource=_managed_secret(SECRET_NAME),
        wait_for_namespace=False,
        recycle_pods=False,
        deletion_gate=sut.SecretUsageAdvisory(),
    )

    oc.delete.assert_called_once_with(
        namespace="namespace",
        kind="Secret",
        name=SECRET_NAME,
    )
    oc.get.assert_called_once_with("namespace", "Pod")
    oc.project_exists.assert_called_once_with("namespace")
    annotated = oc.apply.call_args_list[0].args[1]
    assert oc.apply.call_args_list == [
        call("namespace", annotated),
        call(namespace="namespace", resource=annotated),
    ]
    assert "deletion will continue" in caplog.text


def test_advisory_does_not_change_reconciliation_outcome(
    caplog: pytest.LogCaptureFixture,
) -> None:
    ri = ResourceInventory()
    ri.initialize_resource_type("cluster", "namespace", "Secret")
    for name in ("referenced", "safe"):
        ri.add_current(
            "cluster",
            "namespace",
            "Secret",
            name,
            _managed_secret(name),
        )
    oc = MagicMock()
    _set_pods(oc, [_pod("consumer", "referenced")])
    oc_map = MagicMock()
    oc_map.get_cluster.return_value = oc

    actions = ob.realize_data(
        dry_run=True,
        oc_map=oc_map,
        ri=ri,
        thread_pool_size=1,
        deletion_gate=sut.SecretUsageAdvisory(),
    )

    assert sorted(action["name"] for action in actions) == ["referenced", "safe"]
    assert not ri.has_error_registered()
    assert oc.get.call_count == 2
    oc.get.assert_has_calls([
        call("namespace", "Pod"),
        call("namespace", "Pod"),
    ])
    assert "Secret referenced is referenced" in caplog.text


@pytest.mark.parametrize("dry_run", [True, False])
def test_mr_215615_deletion_boundary_replay_emits_advisory_without_blocking(
    caplog: pytest.LogCaptureFixture,
    dry_run: bool,
) -> None:
    """Replay the MR 215615 delta directly at the deletion boundary."""
    caplog.set_level(logging.INFO)
    base = yaml.safe_load((MR_215615_FIXTURES / "mr_215615_base.yml").read_text())
    head = yaml.safe_load((MR_215615_FIXTURES / "mr_215615_head.yml").read_text())
    base_secrets = {
        item["path"]: item
        for item in base["openshiftResources"]
        if item["provider"] == "vault-secret"
    }
    head_paths = {
        item["path"]
        for item in head["openshiftResources"]
        if item["provider"] == "vault-secret"
    }
    assert set(base_secrets) - head_paths == {MR_215615_REMOVED_PATH}
    assert head_paths == {MR_215615_RETAINED_CONTROL_PATH}
    secret_name = MR_215615_REMOVED_PATH.rsplit("/", maxsplit=1)[-1]
    current = _managed_secret(secret_name)

    baseline_oc = MagicMock()
    baseline_oc_map = MagicMock()
    baseline_oc_map.get_cluster.return_value = baseline_oc
    baseline_actions = ob.handle_deleted_resources(
        oc_map=baseline_oc_map,
        ri=ResourceInventory(),
        deleted_resources={secret_name: current},
        cluster=base["cluster"],
        namespace=base["name"],
        resource_type="Secret",
        options=_apply_options(
            dry_run=dry_run,
            deletion_gate=None,
        ),
    )
    assert [action["name"] for action in baseline_actions] == [secret_name]

    advisory_ri = ResourceInventory()
    advisory_oc = MagicMock()
    _set_pods(advisory_oc, [_pod("playbook-dispatcher-api-abc123", secret_name)])
    advisory_oc_map = MagicMock()
    advisory_oc_map.get_cluster.return_value = advisory_oc
    advisory_actions = ob.handle_deleted_resources(
        oc_map=advisory_oc_map,
        ri=advisory_ri,
        deleted_resources={secret_name: current},
        cluster=base["cluster"],
        namespace=base["name"],
        resource_type="Secret",
        options=_apply_options(
            dry_run=dry_run,
            deletion_gate=sut.SecretUsageAdvisory(),
        ),
    )

    assert [action["name"] for action in advisory_actions] == [secret_name]
    assert not advisory_ri.has_error_registered()
    if dry_run:
        baseline_oc.delete.assert_not_called()
        advisory_oc.delete.assert_not_called()
    else:
        baseline_oc.delete.assert_called_once_with(base["name"], "Secret", secret_name)
        advisory_oc.delete.assert_called_once_with(base["name"], "Secret", secret_name)
    assert "Secret auth-psk-config-manager is referenced" in caplog.text
    assert "Pod/playbook-dispatcher-api-abc123" in caplog.text
    assert "deletion will continue" in caplog.text
    logging.info(
        "MR 215615 deletion-boundary replay: base=%s head=%s removed=%s "
        "behavior=warn-and-delete",
        MR_215615_BASE_SHA,
        MR_215615_HEAD_SHA,
        MR_215615_REMOVED_PATH,
    )


@pytest.mark.parametrize("dry_run", [True, False])
def test_mr_215615_selector_and_realization_reaches_advisory(
    caplog: pytest.LogCaptureFixture,
    mocker: MockerFixture,
    dry_run: bool,
) -> None:
    """Replay the MR 215615 delta through provider selection and realization."""
    caplog.set_level(logging.INFO)
    base = yaml.safe_load((MR_215615_FIXTURES / "mr_215615_base.yml").read_text())
    head = yaml.safe_load((MR_215615_FIXTURES / "mr_215615_head.yml").read_text())
    base_resources = {
        item["path"]: item
        for item in base["openshiftResources"]
        if item["provider"] == "vault-secret"
    }
    head_resources = {
        item["path"]: item
        for item in head["openshiftResources"]
        if item["provider"] == "vault-secret"
    }
    assert set(base_resources) - set(head_resources) == {MR_215615_REMOVED_PATH}
    assert set(head_resources) == {MR_215615_RETAINED_CONTROL_PATH}

    cluster = base["cluster"]
    namespace = base["name"]
    removed_secret_name = MR_215615_REMOVED_PATH.rsplit("/", maxsplit=1)[-1]
    inventory = ResourceInventory()
    inventory.initialize_resource_type(cluster, namespace, "Secret")
    for path in base_resources:
        name = path.rsplit("/", maxsplit=1)[-1]
        inventory.add_current(
            cluster,
            namespace,
            "Secret",
            name,
            _desired_secret(name).annotate(),
        )
    for path in head_resources:
        name = path.rsplit("/", maxsplit=1)[-1]
        inventory.add_desired(
            cluster,
            namespace,
            "Secret",
            name,
            _desired_secret(name),
        )

    gql_api = MagicMock()
    gql_api.query.return_value = {
        "namespaces": [
            {
                "name": namespace,
                "cluster": {"name": cluster},
                "clusterAdmin": False,
                "delete": False,
                "managedResourceTypes": [],
                "managedResourceTypeOverrides": [],
                "managedResourceNames": [],
                "sharedResources": [],
                "openshiftResources": list(head_resources.values()),
            }
        ]
    }
    mocker.patch.object(orb.gql, "get_api", return_value=gql_api)
    settings = MagicMock(repo_url="https://git.example.com/app-interface", vault=False)
    mocker.patch.object(
        orb,
        "get_openshift_resources_settings",
        return_value=settings,
    )
    mocker.patch.object(orb, "create_secret_reader", return_value=MagicMock())
    oc = MagicMock()
    _set_pods(
        oc,
        [_pod("playbook-dispatcher-api-abc123", removed_secret_name)],
    )
    oc_map = MagicMock()
    oc_map.get_cluster.return_value = oc
    fetch_data = mocker.patch.object(
        orb,
        "fetch_data",
        return_value=(oc_map, inventory),
    )
    mocker.patch.object(ob, "publish_metrics")
    realize_data = mocker.spy(ob, "realize_data")

    sut.run(dry_run=dry_run, thread_pool_size=1)

    selected_namespaces = fetch_data.call_args.args[0]
    assert len(selected_namespaces) == 1
    assert selected_namespaces[0]["name"] == namespace
    assert selected_namespaces[0]["cluster"]["name"] == cluster
    assert selected_namespaces[0]["openshiftResources"] == [
        head_resources[MR_215615_RETAINED_CONTROL_PATH]
    ]
    assert fetch_data.call_args.kwargs["overrides"] == ["Secret"]
    assert [action["name"] for action in realize_data.spy_return] == [
        removed_secret_name
    ]
    oc.get.assert_called_once_with(namespace, "Pod")
    if dry_run:
        oc.delete.assert_not_called()
    else:
        oc.delete.assert_called_once_with(namespace, "Secret", removed_secret_name)
    assert "Secret auth-psk-config-manager is referenced" in caplog.text
    assert "Pod/playbook-dispatcher-api-abc123" in caplog.text
    assert "deletion will continue" in caplog.text


def test_run_enables_gate_only_for_openshift_vault_secrets(
    mocker: MockerFixture,
) -> None:
    mocker.patch.object(sut.orb, "QONTRACT_INTEGRATION", sut.orb.QONTRACT_INTEGRATION)
    mocker.patch.object(
        sut.orb,
        "QONTRACT_INTEGRATION_VERSION",
        sut.orb.QONTRACT_INTEGRATION_VERSION,
    )
    run = mocker.patch.object(sut.orb, "run", autospec=True)

    sut.run(dry_run=True)

    assert isinstance(
        run.call_args.kwargs["deletion_gate"],
        sut.SecretUsageAdvisory,
    )
