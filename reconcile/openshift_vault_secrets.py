from __future__ import annotations

import logging
from collections import defaultdict
from collections.abc import Mapping, Sequence
from typing import TYPE_CHECKING, Any

from deepdiff import DeepHash

import reconcile.openshift_base as ob
import reconcile.openshift_resources_base as orb
from reconcile.utils.constants import DEFAULT_THREAD_POOL_SIZE
from reconcile.utils.oc import PROJECT_KIND
from reconcile.utils.runtime.integration import DesiredStateShardConfig
from reconcile.utils.semver_helper import make_semver

if TYPE_CHECKING:
    from collections.abc import Callable

    from reconcile.utils.oc import OCCli

QONTRACT_INTEGRATION = "openshift-vault-secrets"
QONTRACT_INTEGRATION_VERSION = make_semver(1, 9, 3)
PROVIDERS = ["vault-secret"]
TERMINAL_POD_PHASES = frozenset({"Failed", "Succeeded"})


class SecretReferenceParseError(ValueError):
    """A supported Pod Secret-reference form is malformed or ambiguous."""

    def __init__(self, location: str, problem: str) -> None:
        self.location = location
        self.problem = problem
        super().__init__(f"{location} {problem}")


class PodInventoryChangedError(RuntimeError):
    """The namespace identity changed while its Pod inventory was collected."""


def _mapping(value: object, location: str) -> Mapping[str, Any]:
    if not isinstance(value, Mapping):
        raise SecretReferenceParseError(location, "must be an object")
    return value


def _sequence_field(
    parent: Mapping[str, Any],
    field: str,
    location: str,
    *,
    required: bool = False,
) -> Sequence[Any]:
    if field not in parent:
        if required:
            raise SecretReferenceParseError(f"{location}.{field}", "is required")
        return ()
    value = parent[field]
    if not isinstance(value, Sequence) or isinstance(value, str | bytes):
        raise SecretReferenceParseError(f"{location}.{field}", "must be a list")
    return value


def _string_field(parent: Mapping[str, Any], field: str, location: str) -> str:
    value = parent.get(field)
    if not isinstance(value, str) or not value:
        raise SecretReferenceParseError(
            f"{location}.{field}", "must be a non-empty string"
        )
    return value


def _projected_sources(projected: Mapping[str, Any], location: str) -> Sequence[Any]:
    """Return projected sources; Kubernetes accepts missing, null, and empty."""
    if projected.get("sources") is None:
        return ()
    return _sequence_field(projected, "sources", location)


def _image_pull_secret_name(reference: Mapping[str, Any], location: str) -> str | None:
    """Match Kubernetes' LocalObjectReference visitor empty-name behavior."""
    if "name" not in reference:
        return None
    if isinstance(reference["name"], str) and not reference["name"]:
        return None
    return _string_field(reference, "name", location)


def _optional_reference_name(
    parent: Mapping[str, Any], field: str, location: str
) -> str | None:
    if field not in parent:
        return None
    reference = _mapping(parent[field], f"{location}.{field}")
    return _string_field(reference, "name", f"{location}.{field}")


def get_secret_references_for_deletion_guard(
    pod_spec: Mapping[str, Any],
) -> frozenset[str]:
    """Return every supported same-namespace Secret reference in a Pod spec.

    This deliberately has a broader contract than
    ``OCCli.get_resources_used_in_pod_spec``. It is private to the Vault Secret
    deletion policy so adding safety-relevant paths cannot change planned
    resource validation or Pod recycling behavior.
    """
    spec = _mapping(pod_spec, "spec")
    references: set[str] = set()

    for volume_index, raw_volume in enumerate(_sequence_field(spec, "volumes", "spec")):
        location = f"spec.volumes[{volume_index}]"
        volume = _mapping(raw_volume, location)

        if "secret" in volume:
            secret = _mapping(volume["secret"], f"{location}.secret")
            references.add(_string_field(secret, "secretName", f"{location}.secret"))

        if "projected" in volume:
            projected = _mapping(volume["projected"], f"{location}.projected")
            for source_index, raw_source in enumerate(
                _projected_sources(projected, f"{location}.projected")
            ):
                source_location = f"{location}.projected.sources[{source_index}]"
                source = _mapping(raw_source, source_location)
                if "secret" in source:
                    secret = _mapping(source["secret"], f"{source_location}.secret")
                    references.add(
                        _string_field(secret, "name", f"{source_location}.secret")
                    )

        if "azureFile" in volume:
            azure_file = _mapping(volume["azureFile"], f"{location}.azureFile")
            references.add(
                _string_field(azure_file, "secretName", f"{location}.azureFile")
            )

        for plugin in (
            "cephfs",
            "cinder",
            "flexVolume",
            "iscsi",
            "rbd",
            "scaleIO",
            "storageos",
        ):
            if plugin not in volume:
                continue
            plugin_source = _mapping(volume[plugin], f"{location}.{plugin}")
            if secret_name := _optional_reference_name(
                plugin_source, "secretRef", f"{location}.{plugin}"
            ):
                references.add(secret_name)

        if "csi" in volume:
            csi = _mapping(volume["csi"], f"{location}.csi")
            if secret_name := _optional_reference_name(
                csi, "nodePublishSecretRef", f"{location}.csi"
            ):
                references.add(secret_name)

    for container_field in (
        "containers",
        "initContainers",
        "ephemeralContainers",
    ):
        for container_index, raw_container in enumerate(
            _sequence_field(
                spec,
                container_field,
                "spec",
                required=container_field == "containers",
            )
        ):
            location = f"spec.{container_field}[{container_index}]"
            container = _mapping(raw_container, location)
            for source_index, raw_source in enumerate(
                _sequence_field(container, "envFrom", location)
            ):
                source_location = f"{location}.envFrom[{source_index}]"
                source = _mapping(raw_source, source_location)
                if secret_name := _optional_reference_name(
                    source, "secretRef", source_location
                ):
                    references.add(secret_name)
            for env_index, raw_env in enumerate(
                _sequence_field(container, "env", location)
            ):
                env_location = f"{location}.env[{env_index}]"
                env = _mapping(raw_env, env_location)
                if "valueFrom" not in env:
                    continue
                value_from = _mapping(env["valueFrom"], f"{env_location}.valueFrom")
                if secret_name := _optional_reference_name(
                    value_from,
                    "secretKeyRef",
                    f"{env_location}.valueFrom",
                ):
                    references.add(secret_name)

    for reference_index, raw_reference in enumerate(
        _sequence_field(spec, "imagePullSecrets", "spec")
    ):
        location = f"spec.imagePullSecrets[{reference_index}]"
        reference = _mapping(raw_reference, location)
        if secret_name := _image_pull_secret_name(reference, location):
            references.add(secret_name)

    return frozenset(references)


class SecretInUseDeletionGate:
    """Protect managed Secrets referenced by non-terminal Pods."""

    @staticmethod
    def _object_uid(
        oc: OCCli,
        namespace: str | None,
        kind: str,
        name: str,
        location: str,
    ) -> str:
        resource = _mapping(oc.get(namespace, kind, name), location)
        metadata = _mapping(resource.get("metadata"), f"{location}.metadata")
        return _string_field(metadata, "uid", f"{location}.metadata")

    def get_deletion_decision(
        self,
        *,
        oc: OCCli,
        cluster: str,
        namespace: str,
        resource_type: str,
        resource_name: str,
    ) -> ob.ResourceDeletionDecision:
        if resource_type != "Secret":
            return ob.ResourceDeletionDecision(allowed=True)

        namespace_kind = (
            PROJECT_KIND if oc.is_kind_supported(PROJECT_KIND) else "Namespace"
        )
        namespace_uid = self._object_uid(
            oc, None, namespace_kind, namespace, "namespace"
        )
        secret_uid = self._object_uid(oc, namespace, "Secret", resource_name, "secret")
        pods = oc.get_items("Pod", namespace=namespace)

        consumers: list[str] = []
        for pod_index, raw_pod in enumerate(pods):
            pod_location = f"pods[{pod_index}]"
            try:
                pod = _mapping(raw_pod, pod_location)
                status = _mapping(pod.get("status") or {}, f"{pod_location}.status")
                phase = status.get("phase")
                if phase is not None and not isinstance(phase, str):
                    raise SecretReferenceParseError(
                        f"{pod_location}.status.phase", "must be a string"
                    )
                if phase in TERMINAL_POD_PHASES:
                    continue
                spec = _mapping(pod.get("spec"), f"{pod_location}.spec")
                references = get_secret_references_for_deletion_guard(spec)
                if resource_name not in references:
                    continue
                metadata = _mapping(pod.get("metadata"), f"{pod_location}.metadata")
                consumers.append(
                    f"Pod/{_string_field(metadata, 'name', f'{pod_location}.metadata')}"
                )
            except SecretReferenceParseError as e:
                logging.error(
                    "[%s/%s] Deletion blocked: malformed Pod inventory at "
                    "pod_index=%s field=%s (%s)",
                    cluster,
                    namespace,
                    pod_index,
                    e.location,
                    e.problem,
                )
                raise

        if (
            self._object_uid(oc, None, namespace_kind, namespace, "namespace")
            != namespace_uid
        ):
            raise PodInventoryChangedError(
                "namespace identity changed during Pod inventory"
            )

        if not consumers:
            return ob.ResourceDeletionDecision(
                allowed=True, uid_precondition=secret_uid
            )

        logging.error(
            "[%s/%s] Deletion blocked: Secret %s is referenced by %s. "
            "Remove the reference, complete the workload rollout, wait for old "
            "Pods to terminate, and retry.",
            cluster,
            namespace,
            resource_name,
            ", ".join(consumers),
        )
        return ob.ResourceDeletionDecision(allowed=False)


def run(
    dry_run: bool,
    thread_pool_size: int = DEFAULT_THREAD_POOL_SIZE,
    internal: bool | None = None,
    cluster_name: str | None = None,
    namespace_name: str | None = None,
    defer: Callable | None = None,
) -> None:
    orb.QONTRACT_INTEGRATION = QONTRACT_INTEGRATION
    orb.QONTRACT_INTEGRATION_VERSION = QONTRACT_INTEGRATION_VERSION

    orb.run(
        dry_run=dry_run,
        thread_pool_size=thread_pool_size,
        internal=internal,
        providers=PROVIDERS,
        cluster_name=cluster_name,
        namespace_name=namespace_name,
        deletion_gate=SecretInUseDeletionGate(),
    )


def early_exit_desired_state(*args: Any, **kwargs: Any) -> dict[str, Any]:
    namespaces, _ = orb.get_namespaces(PROVIDERS)

    state_for_clusters = defaultdict(list)
    for ns in namespaces:
        state_for_clusters[ns["cluster"]["name"]].append(ns)

    return {
        "state": {
            cluster: {"shard": cluster, "hash": DeepHash(state).get(state)}
            for cluster, state in state_for_clusters.items()
        }
    }


def desired_state_shard_config() -> DesiredStateShardConfig:
    return DesiredStateShardConfig(
        shard_arg_name="cluster_name",
        shard_path_selectors={
            "state.*.shard",
        },
        sharded_run_review=lambda proposal: len(proposal.proposed_shards) <= 2,
    )
