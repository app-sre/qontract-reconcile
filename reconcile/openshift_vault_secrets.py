from __future__ import annotations

import logging
import re
from collections import OrderedDict, defaultdict
from collections.abc import Mapping, Sequence
from concurrent.futures import Future
from dataclasses import dataclass
from threading import Lock
from typing import TYPE_CHECKING, Any

from deepdiff import DeepHash

import reconcile.openshift_resources_base as orb
from reconcile.utils.constants import DEFAULT_THREAD_POOL_SIZE
from reconcile.utils.runtime.integration import DesiredStateShardConfig
from reconcile.utils.semver_helper import make_semver

if TYPE_CHECKING:
    from collections.abc import Callable

    from reconcile.utils.oc import OCCli

QONTRACT_INTEGRATION = "openshift-vault-secrets"
QONTRACT_INTEGRATION_VERSION = make_semver(1, 9, 3)
PROVIDERS = ["vault-secret"]
TERMINAL_POD_PHASES = frozenset({"Failed", "Succeeded"})
MAX_CACHED_NAMESPACE_SNAPSHOTS = 64
MAX_PODS_PER_SNAPSHOT = 5_000
MAX_REFERENCE_ASSOCIATIONS_PER_SNAPSHOT = 20_000
MAX_CONSUMER_SAMPLES = 10
MAX_PARSE_WARNING_SAMPLES = 10
MAX_LOG_IDENTIFIER_LENGTH = 253
_UNSAFE_LOG_IDENTIFIER_CHARACTER = re.compile(r"[^A-Za-z0-9_.-]")


class SecretReferenceParseError(ValueError):
    """A supported Pod Secret-reference form is malformed or ambiguous."""

    def __init__(self, location: str, problem: str) -> None:
        self.location = location
        self.problem = problem
        super().__init__(f"{location} {problem}")


class SecretReferenceInventoryUnavailableError(RuntimeError):
    """The cached Pod inventory could not be obtained for an advisory check."""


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
    parent: Mapping[str, Any],
    field: str,
    location: str,
    *,
    empty_is_absent: bool = False,
) -> str | None:
    if field not in parent:
        return None
    raw_reference = parent[field]
    if empty_is_absent and raw_reference is None:
        return None
    reference = _mapping(raw_reference, f"{location}.{field}")
    reference_name = reference.get("name")
    if empty_is_absent and (
        reference_name is None
        or (isinstance(reference_name, str) and not reference_name)
    ):
        return None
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
                plugin_source,
                "secretRef",
                f"{location}.{plugin}",
                empty_is_absent=True,
            ):
                references.add(secret_name)

        if "csi" in volume:
            csi = _mapping(volume["csi"], f"{location}.csi")
            if secret_name := _optional_reference_name(
                csi,
                "nodePublishSecretRef",
                f"{location}.csi",
                empty_is_absent=True,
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


@dataclass(frozen=True)
class _SecretConsumerSummary:
    count: int
    samples: tuple[str, ...]


@dataclass(frozen=True)
class _NamespaceReferenceSnapshot:
    consumers_by_secret: Mapping[str, _SecretConsumerSummary]
    inventory_error: bool = False


def _safe_log_identifier(value: str) -> str:
    """Return a bounded single-line representation of a Kubernetes identifier."""
    bounded = value[:MAX_LOG_IDENTIFIER_LENGTH]
    return _UNSAFE_LOG_IDENTIFIER_CHARACTER.sub("?", bounded)


class SecretInUseDeletionGate:
    """Warn from a bounded namespace snapshot when Secrets are Pod references."""

    def __init__(self) -> None:
        self._snapshots: OrderedDict[
            tuple[int, str, str], _NamespaceReferenceSnapshot
        ] = OrderedDict()
        self._snapshots_in_flight: dict[
            tuple[int, str, str], Future[_NamespaceReferenceSnapshot]
        ] = {}
        self._snapshot_lock = Lock()

    def _get_snapshot(
        self,
        *,
        oc: OCCli,
        cluster: str,
        namespace: str,
    ) -> _NamespaceReferenceSnapshot:
        cache_key = (id(oc), cluster, namespace)
        with self._snapshot_lock:
            if snapshot := self._snapshots.get(cache_key):
                self._snapshots.move_to_end(cache_key)
                return snapshot
            if future := self._snapshots_in_flight.get(cache_key):
                build_snapshot = False
            else:
                future = Future()
                self._snapshots_in_flight[cache_key] = future
                build_snapshot = True

        if not build_snapshot:
            return future.result()

        try:
            snapshot = self._build_snapshot(
                oc=oc,
                cluster=cluster,
                namespace=namespace,
            )
        except BaseException as e:
            with self._snapshot_lock:
                self._snapshots_in_flight.pop(cache_key, None)
            future.set_exception(e)
            raise

        with self._snapshot_lock:
            self._snapshots_in_flight.pop(cache_key, None)
            self._snapshots[cache_key] = snapshot
            if len(self._snapshots) > MAX_CACHED_NAMESPACE_SNAPSHOTS:
                self._snapshots.popitem(last=False)
        future.set_result(snapshot)
        return snapshot

    @staticmethod
    def _build_snapshot(
        *,
        oc: OCCli,
        cluster: str,
        namespace: str,
    ) -> _NamespaceReferenceSnapshot:
        try:
            bounded_pods = oc.get_pods_bounded(
                namespace=namespace,
                limit=MAX_PODS_PER_SNAPSHOT,
            )
        except Exception:
            return _NamespaceReferenceSnapshot(
                consumers_by_secret={},
                inventory_error=True,
            )
        pods = bounded_pods.items
        consumer_counts: dict[str, int] = defaultdict(int)
        consumer_samples: dict[str, list[str]] = defaultdict(list)
        parse_warning_count = 0
        reference_association_count = 0
        reference_limit_reached = False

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
                if not references:
                    continue
                metadata = _mapping(pod.get("metadata"), f"{pod_location}.metadata")
                pod_name = _safe_log_identifier(
                    _string_field(metadata, "name", f"{pod_location}.metadata")
                )
            except SecretReferenceParseError as e:
                parse_warning_count += 1
                if parse_warning_count <= MAX_PARSE_WARNING_SAMPLES:
                    logging.warning(
                        "[%s/%s] Unable to inspect Secret references at "
                        "pod_index=%s field=%s (%s); deletion will continue",
                        cluster,
                        namespace,
                        pod_index,
                        e.location,
                        e.problem,
                    )
                continue

            for secret_name in references:
                if (
                    reference_association_count
                    >= MAX_REFERENCE_ASSOCIATIONS_PER_SNAPSHOT
                ):
                    reference_limit_reached = True
                    break
                reference_association_count += 1
                consumer_counts[secret_name] += 1
                samples = consumer_samples[secret_name]
                if len(samples) < MAX_CONSUMER_SAMPLES:
                    samples.append(f"Pod/{pod_name}")
            else:
                continue
            break

        if bounded_pods.truncated:
            logging.warning(
                "[%s/%s] Secret-reference advisory inspected at most %s Pods; "
                "additional Pods exist and deletion will continue with the "
                "bounded snapshot",
                cluster,
                namespace,
                MAX_PODS_PER_SNAPSHOT,
            )
        if reference_limit_reached:
            logging.warning(
                "[%s/%s] Secret-reference advisory reached its %s-reference "
                "limit; deletion will continue with the bounded snapshot",
                cluster,
                namespace,
                MAX_REFERENCE_ASSOCIATIONS_PER_SNAPSHOT,
            )
        if parse_warning_count > MAX_PARSE_WARNING_SAMPLES:
            logging.warning(
                "[%s/%s] Suppressed %s additional malformed-Pod advisory "
                "warnings; deletion will continue",
                cluster,
                namespace,
                parse_warning_count - MAX_PARSE_WARNING_SAMPLES,
            )

        return _NamespaceReferenceSnapshot(
            consumers_by_secret={
                secret_name: _SecretConsumerSummary(
                    count=count,
                    samples=tuple(consumer_samples[secret_name]),
                )
                for secret_name, count in consumer_counts.items()
            }
        )

    def check_before_delete(
        self,
        *,
        oc: OCCli,
        cluster: str,
        namespace: str,
        resource_type: str,
        resource_name: str,
    ) -> None:
        if resource_type != "Secret":
            return

        snapshot = self._get_snapshot(
            oc=oc,
            cluster=cluster,
            namespace=namespace,
        )
        if snapshot.inventory_error:
            raise SecretReferenceInventoryUnavailableError from None
        if not (summary := snapshot.consumers_by_secret.get(resource_name)):
            return

        logging.warning(
            "[%s/%s] Secret %s is referenced by %s non-terminal Pod(s); "
            "sample=%s; deletion will continue because this check is advisory",
            cluster,
            namespace,
            _safe_log_identifier(resource_name),
            summary.count,
            ", ".join(summary.samples),
        )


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
