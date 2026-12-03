from __future__ import annotations

import logging
from concurrent.futures import Future, ThreadPoolExecutor
from pathlib import Path
from threading import Event
from typing import TYPE_CHECKING, Any
from unittest.mock import MagicMock

import pytest
import yaml

from reconcile import openshift_base as ob
from reconcile import openshift_vault_secrets as sut
from reconcile.utils.oc import BoundedResourceItems, FieldIsImmutableError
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


def _set_pods(
    oc: MagicMock,
    pods: list[dict[str, Any]],
    *,
    truncated: bool = False,
) -> None:
    oc.get_pods_bounded.return_value = BoundedResourceItems(
        items=pods,
        truncated=truncated,
    )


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


def test_secret_in_use_gate_warns_for_live_consumer(
    caplog: pytest.LogCaptureFixture,
) -> None:
    oc = MagicMock()
    _set_pods(oc, [_pod("consumer", SECRET_NAME)])

    sut.SecretInUseDeletionGate().check_before_delete(
        oc=oc,
        cluster="cluster",
        namespace="namespace",
        resource_type="Secret",
        resource_name=SECRET_NAME,
    )

    assert "Secret referenced-secret is referenced" in caplog.text
    assert "Pod/consumer" in caplog.text
    assert "deletion will continue" in caplog.text


def test_secret_in_use_gate_reuses_bounded_namespace_snapshot(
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
    gate = sut.SecretInUseDeletionGate()

    for secret_name in ("first-secret", "second-secret"):
        gate.check_before_delete(
            oc=oc,
            cluster="cluster",
            namespace="namespace",
            resource_type="Secret",
            resource_name=secret_name,
        )

    oc.get_pods_bounded.assert_called_once_with(
        namespace="namespace", limit=sut.MAX_PODS_PER_SNAPSHOT
    )
    assert "Pod/first-consumer" in caplog.text
    assert "Pod/second-consumer" in caplog.text


def test_secret_in_use_gate_single_flights_concurrent_snapshot_builds(
    mocker: MockerFixture,
) -> None:
    inventory_started = Event()
    release_inventory = Event()
    second_worker_waiting = Event()
    oc = MagicMock()

    class SignalingFuture(Future[Any]):
        def result(self, timeout: float | None = None) -> Any:
            second_worker_waiting.set()
            return super().result(timeout=timeout)

    def get_pods_bounded(**_kwargs: Any) -> BoundedResourceItems:
        inventory_started.set()
        assert release_inventory.wait(timeout=10)
        return BoundedResourceItems(
            items=[_pod("consumer", SECRET_NAME)],
            truncated=False,
        )

    oc.get_pods_bounded.side_effect = get_pods_bounded
    mocker.patch.object(sut, "Future", SignalingFuture)
    gate = sut.SecretInUseDeletionGate()

    def check_reference() -> None:
        gate.check_before_delete(
            oc=oc,
            cluster="cluster",
            namespace="namespace",
            resource_type="Secret",
            resource_name=SECRET_NAME,
        )

    with ThreadPoolExecutor(max_workers=2) as executor:
        first = executor.submit(check_reference)
        assert inventory_started.wait(timeout=5)
        second = executor.submit(check_reference)
        try:
            assert second_worker_waiting.wait(timeout=5)
        finally:
            release_inventory.set()
        first.result(timeout=5)
        second.result(timeout=5)

    oc.get_pods_bounded.assert_called_once_with(
        namespace="namespace", limit=sut.MAX_PODS_PER_SNAPSHOT
    )


def test_secret_in_use_gate_bounds_consumer_samples_and_sanitizes_names(
    caplog: pytest.LogCaptureFixture,
    mocker: MockerFixture,
) -> None:
    mocker.patch.object(sut, "MAX_CONSUMER_SAMPLES", 2)
    oc = MagicMock()
    _set_pods(
        oc,
        [
            _pod("first\nforged", SECRET_NAME),
            _pod("second", SECRET_NAME),
            _pod("not-logged", SECRET_NAME),
        ],
    )

    sut.SecretInUseDeletionGate().check_before_delete(
        oc=oc,
        cluster="cluster",
        namespace="namespace",
        resource_type="Secret",
        resource_name=SECRET_NAME,
    )

    assert "referenced by 3 non-terminal Pod(s)" in caplog.text
    assert "Pod/first?forged" in caplog.text
    assert "Pod/second" in caplog.text
    assert "not-logged" not in caplog.text
    assert "first\nforged" not in caplog.text


def test_secret_in_use_gate_bounds_snapshot_work(
    caplog: pytest.LogCaptureFixture,
    mocker: MockerFixture,
) -> None:
    mocker.patch.object(sut, "MAX_PODS_PER_SNAPSHOT", 1)
    oc = MagicMock()
    _set_pods(oc, [_pod("first", "first-secret")], truncated=True)
    gate = sut.SecretInUseDeletionGate()

    gate.check_before_delete(
        oc=oc,
        cluster="cluster",
        namespace="namespace",
        resource_type="Secret",
        resource_name="first-secret",
    )
    gate.check_before_delete(
        oc=oc,
        cluster="cluster",
        namespace="namespace",
        resource_type="Secret",
        resource_name="second-secret",
    )

    assert "inspected at most 1 Pods; additional Pods exist" in caplog.text
    assert "Secret first-secret is referenced" in caplog.text
    assert "Secret second-secret is referenced" not in caplog.text
    oc.get_pods_bounded.assert_called_once_with(namespace="namespace", limit=1)


def test_secret_in_use_gate_bounds_reference_associations(
    caplog: pytest.LogCaptureFixture,
    mocker: MockerFixture,
) -> None:
    mocker.patch.object(sut, "MAX_REFERENCE_ASSOCIATIONS_PER_SNAPSHOT", 1)
    oc = MagicMock()
    pod = _pod("consumer", "first-secret")
    pod["spec"]["volumes"].append({"secret": {"secretName": "second-secret"}})
    _set_pods(oc, [pod])
    gate = sut.SecretInUseDeletionGate()

    for secret_name in ("first-secret", "second-secret"):
        gate.check_before_delete(
            oc=oc,
            cluster="cluster",
            namespace="namespace",
            resource_type="Secret",
            resource_name=secret_name,
        )

    assert "reached its 1-reference limit" in caplog.text
    assert caplog.text.count("non-terminal Pod(s)") == 1
    oc.get_pods_bounded.assert_called_once_with(
        namespace="namespace", limit=sut.MAX_PODS_PER_SNAPSHOT
    )


def test_secret_in_use_gate_bounds_malformed_pod_warnings(
    caplog: pytest.LogCaptureFixture,
    mocker: MockerFixture,
) -> None:
    mocker.patch.object(sut, "MAX_PARSE_WARNING_SAMPLES", 1)
    oc = MagicMock()
    _set_pods(
        oc,
        [
            {"metadata": {"name": f"malformed-{index}"}, "spec": {}}
            for index in range(3)
        ],
    )

    sut.SecretInUseDeletionGate().check_before_delete(
        oc=oc,
        cluster="cluster",
        namespace="namespace",
        resource_type="Secret",
        resource_name=SECRET_NAME,
    )

    assert caplog.text.count("pod_index=") == 1
    assert "Suppressed 2 additional malformed-Pod advisory warnings" in caplog.text


@pytest.mark.parametrize("phase", ["Failed", "Succeeded"])
def test_secret_in_use_gate_ignores_terminal_pods(
    phase: str,
    caplog: pytest.LogCaptureFixture,
) -> None:
    oc = MagicMock()
    _set_pods(oc, [_pod("consumer", SECRET_NAME, phase)])

    sut.SecretInUseDeletionGate().check_before_delete(
        oc=oc,
        cluster="cluster",
        namespace="namespace",
        resource_type="Secret",
        resource_name=SECRET_NAME,
    )

    assert "referenced" not in caplog.text


@pytest.mark.parametrize("phase", [None, "Pending", "Running", "Unknown"])
def test_secret_in_use_gate_warns_for_every_non_terminal_phase(
    phase: str | None,
    caplog: pytest.LogCaptureFixture,
) -> None:
    oc = MagicMock()
    _set_pods(oc, [_pod("consumer", SECRET_NAME, phase)])

    sut.SecretInUseDeletionGate().check_before_delete(
        oc=oc,
        cluster="cluster",
        namespace="namespace",
        resource_type="Secret",
        resource_name=SECRET_NAME,
    )

    assert "Secret referenced-secret is referenced" in caplog.text


def test_secret_in_use_gate_ignores_unreferenced_secret(
    caplog: pytest.LogCaptureFixture,
) -> None:
    oc = MagicMock()
    _set_pods(oc, [_pod("consumer", "another-secret")])

    sut.SecretInUseDeletionGate().check_before_delete(
        oc=oc,
        cluster="cluster",
        namespace="namespace",
        resource_type="Secret",
        resource_name=SECRET_NAME,
    )

    assert "referenced" not in caplog.text


def test_secret_in_use_gate_ignores_non_secret_deletions() -> None:
    oc = MagicMock()

    sut.SecretInUseDeletionGate().check_before_delete(
        oc=oc,
        cluster="cluster",
        namespace="namespace",
        resource_type="ConfigMap",
        resource_name="unrelated",
    )

    oc.get_pods_bounded.assert_not_called()


@pytest.mark.parametrize("dry_run", [True, False])
def test_regular_delete_runs_advisory_immediately_before_delete(
    dry_run: bool,
) -> None:
    events: list[str] = []
    oc = MagicMock()

    def get_pods_bounded(*_args: Any, **_kwargs: Any) -> BoundedResourceItems:
        events.append("inventory")
        return BoundedResourceItems(items=[], truncated=False)

    oc.get_pods_bounded.side_effect = get_pods_bounded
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
        deletion_gate=sut.SecretInUseDeletionGate(),
    )

    assert events == (["inventory"] if dry_run else ["inventory", "delete"])


def test_regular_delete_continues_without_exposing_inventory_error(
    caplog: pytest.LogCaptureFixture,
) -> None:
    oc = MagicMock()
    oc.get_pods_bounded.side_effect = RuntimeError("sensitive provider detail")
    oc_map = MagicMock()
    oc_map.get_cluster.return_value = oc
    gate = sut.SecretInUseDeletionGate()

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

    assert oc.get_pods_bounded.call_count == 1
    assert oc.delete.call_count == 2
    assert "SecretReferenceInventoryUnavailableError" in caplog.text
    assert "sensitive provider detail" not in caplog.text
    assert "deletion will continue" in caplog.text


def test_regular_delete_warns_with_safe_path_for_malformed_reference(
    caplog: pytest.LogCaptureFixture,
) -> None:
    oc = MagicMock()
    _set_pods(
        oc,
        [
            {
                "metadata": {"name": "malformed-consumer"},
                "spec": {"containers": [], "volumes": [{"secret": {}}]},
            }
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
        deletion_gate=sut.SecretInUseDeletionGate(),
    )

    oc.delete.assert_called_once_with("namespace", "Secret", SECRET_NAME)
    assert "pod_index=0" in caplog.text
    assert "field=spec.volumes[0].secret.secretName" in caplog.text
    assert "deletion will continue" in caplog.text


def test_immutable_secret_replacement_runs_advisory_before_delete() -> None:
    events: list[str] = []
    oc = MagicMock()
    oc.project_exists.return_value = True

    def apply(*_args: Any, **_kwargs: Any) -> None:
        events.append("apply")
        if events == ["apply"]:
            raise FieldIsImmutableError

    def get_pods_bounded(*_args: Any, **_kwargs: Any) -> BoundedResourceItems:
        events.append("inventory")
        return BoundedResourceItems(items=[], truncated=False)

    oc.apply.side_effect = apply
    oc.get_pods_bounded.side_effect = get_pods_bounded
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
        deletion_gate=sut.SecretInUseDeletionGate(),
    )

    assert events == ["apply", "inventory", "delete", "apply"]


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
        deletion_gate=sut.SecretInUseDeletionGate(),
    )

    oc.delete.assert_called_once_with(
        namespace="namespace",
        kind="Secret",
        name=SECRET_NAME,
    )
    assert oc.apply.call_count == 2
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
        deletion_gate=sut.SecretInUseDeletionGate(),
    )

    assert sorted(action["name"] for action in actions) == ["referenced", "safe"]
    assert not ri.has_error_registered()
    assert oc.get_pods_bounded.call_count == 1
    assert "Secret referenced is referenced" in caplog.text


@pytest.mark.parametrize("dry_run", [True, False])
def test_mr_215615_base_to_head_replay_emits_advisory_without_blocking(
    caplog: pytest.LogCaptureFixture,
    dry_run: bool,
) -> None:
    """Replay MR 215615 through the real advisory and deletion boundary."""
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
    expected_path = (
        "insights/secrets/insights-prod/playbook-dispatcher-prod/"
        "auth-psk-config-manager"
    )
    assert set(base_secrets) - head_paths == {expected_path}
    secret_name = expected_path.rsplit("/", maxsplit=1)[-1]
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
            deletion_gate=sut.SecretInUseDeletionGate(),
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
        "MR 215615 advisory replay: base=%s head=%s removed=%s "
        "behavior=warn-and-delete",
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
        run.call_args.kwargs["deletion_gate"],
        sut.SecretInUseDeletionGate,
    )
