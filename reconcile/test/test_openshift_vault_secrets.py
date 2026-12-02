from __future__ import annotations

import logging
from pathlib import Path
from typing import TYPE_CHECKING, Any
from unittest.mock import MagicMock

import pytest
import yaml

from reconcile import openshift_base as ob
from reconcile import openshift_vault_secrets as sut
from reconcile.utils.oc import FieldIsImmutableError, StatusCodeError
from reconcile.utils.openshift_resource import OpenshiftResource, ResourceInventory

if TYPE_CHECKING:
    from pytest_mock import MockerFixture

MR_215615_BASE_SHA = "f61443f7bc33331624205356f2e7ddf98bf2b754"
MR_215615_HEAD_SHA = "ebcc96f4ad7a0e0af5a810e1dad6ec2aabe17412"
MR_215615_FIXTURES = Path(__file__).parent / "fixtures/openshift_vault_secrets"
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


def _managed_secret(name: str) -> OpenshiftResource:
    return OpenshiftResource(
        body={
            "apiVersion": "v1",
            "kind": "Secret",
            "metadata": {"name": name},
        },
        integration=sut.QONTRACT_INTEGRATION,
        integration_version=sut.QONTRACT_INTEGRATION_VERSION,
        validate_k8s_object=False,
    ).annotate(canonicalize=False)


def _namespace(uid: str = "namespace-uid") -> dict[str, Any]:
    return {"apiVersion": "v1", "kind": "Namespace", "metadata": {"uid": uid}}


def _stable_namespace(
    oc: MagicMock,
    namespace_uid: str = "namespace-uid",
    secret_uid: str = "secret-uid",
) -> None:
    oc.get.side_effect = lambda _namespace, kind, _name: _namespace_object_for_kind(
        kind, namespace_uid, secret_uid
    )


def _namespace_object_for_kind(
    kind: str, namespace_uid: str, secret_uid: str
) -> dict[str, Any]:
    if kind == "Secret":
        return {"apiVersion": "v1", "kind": "Secret", "metadata": {"uid": secret_uid}}
    return _namespace(namespace_uid)


@pytest.mark.parametrize(
    "pod_spec",
    [
        pytest.param(
            {
                "containers": [],
                "volumes": [{"secret": {"secretName": SECRET_NAME, "optional": True}}],
            },
            id="secret-volume",
        ),
        pytest.param(
            {
                "containers": [],
                "volumes": [
                    {
                        "projected": {
                            "sources": [
                                {"secret": {"name": SECRET_NAME, "optional": True}}
                            ]
                        }
                    }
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
                    {
                        "envFrom": [
                            {
                                "secretRef": {
                                    "name": SECRET_NAME,
                                    "optional": True,
                                }
                            }
                        ]
                    },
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
                                        "optional": True,
                                    }
                                }
                            }
                        ]
                    },
                ),
            )
        ],
        pytest.param(
            {
                "containers": [],
                "imagePullSecrets": [{"name": SECRET_NAME}],
            },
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
            {
                "containers": [],
                "volumes": [{"csi": {"nodePublishSecretRef": {}}}],
            },
            id="csi-name-missing",
        ),
        pytest.param(
            {"containers": [{"envFrom": [{"secretRef": "invalid"}]}]},
            id="env-from-not-object",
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


def test_secret_in_use_gate_blocks_live_consumer(
    caplog: pytest.LogCaptureFixture,
) -> None:
    oc = MagicMock()
    _stable_namespace(oc)
    oc.get_items.return_value = [_pod("consumer", SECRET_NAME)]

    assert not sut.SecretInUseDeletionGate().get_deletion_decision(
        oc=oc,
        cluster="cluster",
        namespace="namespace",
        resource_type="Secret",
        resource_name=SECRET_NAME,
    )
    assert "Deletion blocked: Secret referenced-secret" in caplog.text
    assert "Pod/consumer" in caplog.text


@pytest.mark.parametrize("phase", ["Failed", "Succeeded"])
def test_secret_in_use_gate_ignores_terminal_pods(phase: str) -> None:
    oc = MagicMock()
    _stable_namespace(oc)
    oc.get_items.return_value = [_pod("consumer", SECRET_NAME, phase)]

    assert sut.SecretInUseDeletionGate().get_deletion_decision(
        oc=oc,
        cluster="cluster",
        namespace="namespace",
        resource_type="Secret",
        resource_name=SECRET_NAME,
    )


@pytest.mark.parametrize("phase", [None, "Pending", "Running", "Unknown"])
def test_secret_in_use_gate_blocks_every_non_terminal_phase(
    phase: str | None,
) -> None:
    oc = MagicMock()
    _stable_namespace(oc)
    oc.get_items.return_value = [_pod("consumer", SECRET_NAME, phase)]

    assert not sut.SecretInUseDeletionGate().get_deletion_decision(
        oc=oc,
        cluster="cluster",
        namespace="namespace",
        resource_type="Secret",
        resource_name=SECRET_NAME,
    )


def test_secret_in_use_gate_allows_verified_unreferenced_secret() -> None:
    oc = MagicMock()
    _stable_namespace(oc)
    oc.get_items.return_value = [_pod("consumer", "another-secret")]

    decision = sut.SecretInUseDeletionGate().get_deletion_decision(
        oc=oc,
        cluster="cluster",
        namespace="namespace",
        resource_type="Secret",
        resource_name=SECRET_NAME,
    )
    assert decision
    assert decision.uid_precondition == "secret-uid"


def test_secret_in_use_gate_preserves_inventory_failure() -> None:
    oc = MagicMock()
    _stable_namespace(oc)
    oc.get_items.side_effect = RuntimeError("sensitive provider detail")

    with pytest.raises(RuntimeError, match="sensitive provider detail"):
        sut.SecretInUseDeletionGate().get_deletion_decision(
            oc=oc,
            cluster="cluster",
            namespace="namespace",
            resource_type="Secret",
            resource_name=SECRET_NAME,
        )


def test_secret_in_use_gate_rejects_missing_namespace() -> None:
    oc = MagicMock()
    oc.get.side_effect = StatusCodeError("namespace not found")

    with pytest.raises(StatusCodeError, match="namespace not found"):
        sut.SecretInUseDeletionGate().get_deletion_decision(
            oc=oc,
            cluster="cluster",
            namespace="namespace",
            resource_type="Secret",
            resource_name=SECRET_NAME,
        )

    oc.get_items.assert_not_called()


def test_secret_in_use_gate_rejects_namespace_recreated_during_inventory() -> None:
    oc = MagicMock()
    oc.get.side_effect = [
        _namespace("before"),
        {"metadata": {"uid": "secret-uid"}},
        _namespace("after"),
    ]
    oc.get_items.return_value = []

    with pytest.raises(sut.PodInventoryChangedError):
        sut.SecretInUseDeletionGate().get_deletion_decision(
            oc=oc,
            cluster="cluster",
            namespace="namespace",
            resource_type="Secret",
            resource_name=SECRET_NAME,
        )


def test_secret_in_use_gate_ignores_non_secret_deletions() -> None:
    oc = MagicMock()

    assert sut.SecretInUseDeletionGate().get_deletion_decision(
        oc=oc,
        cluster="cluster",
        namespace="namespace",
        resource_type="ConfigMap",
        resource_name="unrelated",
    )
    oc.get_items.assert_not_called()


@pytest.mark.parametrize("dry_run", [True, False])
def test_regular_delete_checks_final_inventory_immediately_before_delete(
    dry_run: bool,
) -> None:
    events: list[str] = []
    oc = MagicMock()

    def get(_namespace_name: str | None, kind: str, _name: str) -> dict[str, Any]:
        if kind == "Secret":
            events.append("secret-identity")
            return {"metadata": {"uid": "secret-uid"}}
        events.append("namespace-identity")
        return _namespace()

    def get_items(*_args: Any, **_kwargs: Any) -> list[Any]:
        events.append("inventory")
        return []

    oc.get.side_effect = get
    oc.get_items.side_effect = get_items
    oc.delete.side_effect = lambda *args, **kwargs: events.append("delete")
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
        deletion_gate=sut.SecretInUseDeletionGate(),
    )

    expected = [
        "namespace-identity",
        "secret-identity",
        "inventory",
        "namespace-identity",
    ]
    if not dry_run:
        expected.append("delete")
    assert events == expected
    if not dry_run:
        oc.delete.assert_called_once_with(
            "namespace", "Secret", SECRET_NAME, uid_precondition="secret-uid"
        )


def test_regular_delete_fails_closed_without_exposing_inventory_error(
    caplog: pytest.LogCaptureFixture,
) -> None:
    oc = MagicMock()
    _stable_namespace(oc)
    oc.get_items.side_effect = RuntimeError("sensitive provider detail")
    oc_map = MagicMock()
    oc_map.get_cluster.return_value = oc

    with pytest.raises(ob.ResourceDeletionGateCheckError):
        ob.delete(
            dry_run=False,
            oc_map=oc_map,
            cluster="cluster",
            namespace="namespace",
            resource_type="Secret",
            name=SECRET_NAME,
            enable_deletion=True,
            deletion_gate=sut.SecretInUseDeletionGate(),
        )

    oc.delete.assert_not_called()
    assert "ResourceDeletion" not in caplog.text
    assert "RuntimeError" in caplog.text
    assert "sensitive provider detail" not in caplog.text


def test_regular_delete_fails_closed_on_malformed_supported_reference(
    caplog: pytest.LogCaptureFixture,
) -> None:
    oc = MagicMock()
    _stable_namespace(oc)
    oc.get_items.return_value = [
        {
            "metadata": {"name": "malformed-consumer"},
            "spec": {"containers": [], "volumes": [{"secret": {}}]},
        }
    ]
    oc_map = MagicMock()
    oc_map.get_cluster.return_value = oc

    with pytest.raises(ob.ResourceDeletionGateCheckError):
        ob.delete(
            dry_run=False,
            oc_map=oc_map,
            cluster="cluster",
            namespace="namespace",
            resource_type="Secret",
            name=SECRET_NAME,
            enable_deletion=True,
            deletion_gate=sut.SecretInUseDeletionGate(),
        )

    oc.delete.assert_not_called()
    assert "pod_index=0" in caplog.text
    assert "field=spec.volumes[0].secret.secretName" in caplog.text


def test_uid_precondition_prevents_deleting_recreated_secret() -> None:
    ri = ResourceInventory()
    current = _managed_secret(SECRET_NAME)
    oc = MagicMock()
    _stable_namespace(oc, secret_uid="original-secret-uid")
    oc.get_items.return_value = []
    oc.delete.side_effect = StatusCodeError("UID precondition conflict")
    oc_map = MagicMock()
    oc_map.get_cluster.return_value = oc
    options = ob.ApplyOptions(
        dry_run=False,
        no_dry_run_skip_compare=False,
        wait_for_namespace=False,
        recycle_pods=True,
        take_over=False,
        override_enable_deletion=None,
        caller=None,
        all_callers=None,
        privileged=False,
        enable_deletion=True,
        deletion_gate=sut.SecretInUseDeletionGate(),
    )

    actions = ob.handle_deleted_resources(
        oc_map=oc_map,
        ri=ri,
        deleted_resources={SECRET_NAME: current},
        cluster="cluster",
        namespace="namespace",
        resource_type="Secret",
        options=options,
    )

    assert actions == []
    assert ri.has_error_registered()
    assert ri.has_deletion_blocking_error_registered()
    oc.delete.assert_called_once_with(
        "namespace",
        "Secret",
        SECRET_NAME,
        uid_precondition="original-secret-uid",
    )


def test_deletion_guard_is_snapshot_based_not_atomic() -> None:
    """A reference admitted after inventory remains outside this guarantee."""
    pods: list[dict[str, Any]] = []
    events: list[str] = []
    oc = MagicMock()
    _stable_namespace(oc)

    def get_items(*_args: Any, **_kwargs: Any) -> list[dict[str, Any]]:
        events.append("inventory")
        return list(pods)

    def delete(*_args: Any, **_kwargs: Any) -> None:
        pods.append(_pod("late-consumer", SECRET_NAME))
        events.append("delete")

    oc.get_items.side_effect = get_items
    oc.delete.side_effect = delete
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
        deletion_gate=sut.SecretInUseDeletionGate(),
    )

    assert events == ["inventory", "delete"]
    assert pods == [_pod("late-consumer", SECRET_NAME)]


def test_immutable_secret_replacement_checks_immediately_before_delete() -> None:
    events: list[str] = []
    oc = MagicMock()
    _stable_namespace(oc)
    oc.project_exists.return_value = True

    def apply(*args: Any, **kwargs: Any) -> None:
        events.append("apply")
        if events == ["apply"]:
            raise FieldIsImmutableError

    def get_items(*_args: Any, **_kwargs: Any) -> list[Any]:
        events.append("inventory")
        return []

    oc.apply.side_effect = apply
    oc.get_items.side_effect = get_items
    oc.delete.side_effect = lambda *args, **kwargs: events.append("delete")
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
        deletion_gate=sut.SecretInUseDeletionGate(),
    )

    assert events == ["apply", "inventory", "delete", "apply"]


def test_immutable_secret_replacement_is_blocked_for_live_consumer() -> None:
    oc = MagicMock()
    _stable_namespace(oc)
    oc.project_exists.return_value = True
    oc.apply.side_effect = FieldIsImmutableError
    oc.get_items.return_value = [_pod("consumer", SECRET_NAME)]
    oc_map = MagicMock()
    oc_map.get_cluster.return_value = oc

    with pytest.raises(ob.ResourceDeletionBlockedError):
        ob.apply(
            dry_run=False,
            oc_map=oc_map,
            cluster="cluster",
            namespace="namespace",
            resource_type="Secret",
            resource=_managed_secret(SECRET_NAME),
            wait_for_namespace=False,
            recycle_pods=False,
            deletion_gate=sut.SecretInUseDeletionGate(),
        )

    oc.delete.assert_not_called()
    assert oc.apply.call_count == 1


def test_blocked_secret_does_not_prevent_later_safe_secret_check() -> None:
    referenced = _managed_secret("referenced")
    safe = _managed_secret("safe")
    ri = ResourceInventory()
    ri.initialize_resource_type("cluster", "namespace", "Secret")
    ri.add_current("cluster", "namespace", "Secret", "referenced", referenced)
    ri.add_current("cluster", "namespace", "Secret", "safe", safe)
    oc = MagicMock()
    _stable_namespace(oc)
    oc.get_items.return_value = [_pod("consumer", "referenced")]
    oc_map = MagicMock()
    oc_map.get_cluster.return_value = oc

    actions = ob.realize_data(
        dry_run=True,
        oc_map=oc_map,
        ri=ri,
        thread_pool_size=1,
        deletion_gate=sut.SecretInUseDeletionGate(),
    )

    assert [action["name"] for action in actions] == ["safe"]
    assert ri.has_error_registered()
    assert not ri.has_error_registered(cluster="cluster")
    assert not ri.has_deletion_blocking_error_registered()
    assert oc.get_items.call_count == 2


def test_inventory_failure_stops_later_mutations_in_realization_item() -> None:
    first = _managed_secret("first")
    second = _managed_secret("second")
    ri = ResourceInventory()
    ri.initialize_resource_type("cluster", "namespace", "Secret")
    ri.add_current("cluster", "namespace", "Secret", "first", first)
    ri.add_current("cluster", "namespace", "Secret", "second", second)
    oc = MagicMock()
    _stable_namespace(oc)
    oc.get_items.side_effect = RuntimeError("inventory unavailable")
    oc_map = MagicMock()
    oc_map.get_cluster.return_value = oc

    actions = ob.realize_data(
        dry_run=False,
        oc_map=oc_map,
        ri=ri,
        thread_pool_size=1,
        deletion_gate=sut.SecretInUseDeletionGate(),
    )

    assert actions == []
    assert ri.has_error_registered()
    assert not ri.has_error_registered(cluster="cluster")
    assert not ri.has_deletion_blocking_error_registered()
    oc.delete.assert_not_called()
    oc.get_items.assert_called_once()


@pytest.mark.parametrize(
    ("safe_cluster", "safe_namespace"),
    [
        pytest.param("cluster", "safe-namespace", id="same-cluster"),
        pytest.param("other-cluster", "safe-namespace", id="other-cluster"),
    ],
)
def test_blocked_item_does_not_suppress_independently_checked_deletion(
    safe_cluster: str,
    safe_namespace: str,
) -> None:
    ri = ResourceInventory()
    ri.initialize_resource_type("cluster", "blocked-namespace", "Secret")
    ri.add_current(
        "cluster",
        "blocked-namespace",
        "Secret",
        "referenced",
        _managed_secret("referenced"),
    )
    ri.initialize_resource_type(safe_cluster, safe_namespace, "Secret")
    ri.add_current(
        safe_cluster,
        safe_namespace,
        "Secret",
        "safe",
        _managed_secret("safe"),
    )
    oc = MagicMock()
    oc.get.side_effect = lambda _ignored_namespace, _kind, name: _namespace(
        f"uid-{name}"
    )
    oc.get_items.side_effect = lambda _kind, namespace: (
        [_pod("consumer", "referenced")] if namespace == "blocked-namespace" else []
    )
    oc_map = MagicMock()
    oc_map.get_cluster.return_value = oc

    actions = ob.realize_data(
        dry_run=False,
        oc_map=oc_map,
        ri=ri,
        thread_pool_size=1,
        deletion_gate=sut.SecretInUseDeletionGate(),
    )

    assert [action["name"] for action in actions] == ["safe"]
    assert ri.has_error_registered()
    assert not ri.has_deletion_blocking_error_registered()
    oc.delete.assert_called_once_with(
        safe_namespace, "Secret", "safe", uid_precondition="uid-safe"
    )


def test_inventory_failure_does_not_suppress_independent_item() -> None:
    ri = ResourceInventory()
    for namespace, name in (("unavailable", "first"), ("available", "second")):
        ri.initialize_resource_type("cluster", namespace, "Secret")
        ri.add_current("cluster", namespace, "Secret", name, _managed_secret(name))
    oc = MagicMock()
    oc.get.side_effect = lambda _ignored_namespace, _kind, name: _namespace(
        f"uid-{name}"
    )

    def get_items(_kind: str, namespace: str) -> list[Any]:
        if namespace == "unavailable":
            raise RuntimeError("inventory unavailable")
        return []

    oc.get_items.side_effect = get_items
    oc_map = MagicMock()
    oc_map.get_cluster.return_value = oc

    actions = ob.realize_data(
        dry_run=False,
        oc_map=oc_map,
        ri=ri,
        thread_pool_size=1,
        deletion_gate=sut.SecretInUseDeletionGate(),
    )

    assert [action["name"] for action in actions] == ["second"]
    assert ri.has_error_registered()
    assert not ri.has_deletion_blocking_error_registered()
    oc.delete.assert_called_once_with(
        "available", "Secret", "second", uid_precondition="uid-second"
    )


@pytest.mark.parametrize("dry_run", [True, False])
def test_mr_215615_base_to_head_causal_replay_blocks_unsafe_deletion(
    caplog: pytest.LogCaptureFixture,
    dry_run: bool,
) -> None:
    """Replay MR 215615's causal fixture through the real deletion boundary."""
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
    removed_paths = set(base_secrets) - head_paths
    expected_path = (
        "insights/secrets/insights-prod/playbook-dispatcher-prod/"
        "auth-psk-config-manager"
    )
    assert removed_paths == {expected_path}
    secret_name = expected_path.rsplit("/", maxsplit=1)[-1]
    current = _managed_secret(secret_name)

    baseline_ri = ResourceInventory()
    baseline_oc = MagicMock()
    baseline_oc_map = MagicMock()
    baseline_oc_map.get_cluster.return_value = baseline_oc
    baseline_options = ob.ApplyOptions(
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
    )
    baseline_actions = ob.handle_deleted_resources(
        oc_map=baseline_oc_map,
        ri=baseline_ri,
        deleted_resources={secret_name: current},
        cluster=base["cluster"],
        namespace=base["name"],
        resource_type="Secret",
        options=baseline_options,
    )
    assert [action["name"] for action in baseline_actions] == [secret_name]
    if dry_run:
        baseline_oc.delete.assert_not_called()
    else:
        baseline_oc.delete.assert_called_once_with(base["name"], "Secret", secret_name)

    protected_ri = ResourceInventory()
    protected_oc = MagicMock()
    _stable_namespace(protected_oc)
    protected_oc.get_items.return_value = [
        _pod("playbook-dispatcher-api-abc123", secret_name)
    ]
    protected_oc_map = MagicMock()
    protected_oc_map.get_cluster.return_value = protected_oc
    protected_options = ob.ApplyOptions(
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
        deletion_gate=sut.SecretInUseDeletionGate(),
    )
    protected_actions = ob.handle_deleted_resources(
        oc_map=protected_oc_map,
        ri=protected_ri,
        deleted_resources={secret_name: current},
        cluster=base["cluster"],
        namespace=base["name"],
        resource_type="Secret",
        options=protected_options,
    )

    assert protected_actions == []
    assert protected_ri.has_error_registered()
    assert not protected_ri.has_error_registered(cluster=base["cluster"])
    assert not protected_ri.has_deletion_blocking_error_registered()
    protected_oc.delete.assert_not_called()
    logging.info(
        "MR 215615 replay: base=%s head=%s removed=%s baseline=delete "
        "protected=blocked consumer=Pod/playbook-dispatcher-api-abc123",
        MR_215615_BASE_SHA,
        MR_215615_HEAD_SHA,
        expected_path,
    )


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
        run.call_args.kwargs["deletion_gate"], sut.SecretInUseDeletionGate
    )
