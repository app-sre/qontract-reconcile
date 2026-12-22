from __future__ import annotations

import logging
import sys
from operator import itemgetter
from typing import TYPE_CHECKING, Any

from deepdiff import DeepHash

import reconcile.openshift_base as ob
from reconcile.gql_definitions.openshift_network_policies.namespaces import (
    NamespaceV1,
    query,
)
from reconcile.utils import gql
from reconcile.utils.constants import DEFAULT_THREAD_POOL_SIZE
from reconcile.utils.defer import defer
from reconcile.utils.openshift_resource import OpenshiftResource as OR
from reconcile.utils.openshift_resource import ResourceInventory
from reconcile.utils.runtime.integration import DesiredStateShardConfig
from reconcile.utils.semver_helper import make_semver
from reconcile.utils.sharding import is_in_shard

if TYPE_CHECKING:
    from collections.abc import Callable, Iterable

QONTRACT_INTEGRATION = "openshift-network-policies"
QONTRACT_INTEGRATION_VERSION = make_semver(0, 1, 0)


def desired_state_shard_config() -> DesiredStateShardConfig:
    return DesiredStateShardConfig(
        shard_arg_name="cluster_name",
        shard_arg_is_collection=True,
        shard_path_selectors={"state.*.shard"},
        sharded_run_review=lambda proposal: len(proposal.proposed_shards) <= 2,
    )


def get_candidate_namespaces(query_func: Callable) -> list[NamespaceV1]:
    """Namespaces with network policy definitions, from a single GQL query.

    Shared by run() (which applies the static and dynamic shard filters and
    builds the desired resources) and early_exit_desired_state() (which only
    projects and hashes them), so the early-exit snapshot and the real run
    cannot drift apart."""
    return [
        ns
        for ns in query(query_func=query_func).namespaces or []
        if not ns.delete and ns.network_policies_allow
    ]


def early_exit_desired_state(*args: Any, **kwargs: Any) -> dict[str, Any]:
    """Desired state for early exit: the app interface network policy
    definitions per cluster, derived from the same candidate-namespace
    helper the real run uses, without any additional requests. Used to
    detect early-exit eligibility and the affected clusters (shards) in
    MR checks."""
    if not (query_func := kwargs.get("query_func")):
        query_func = gql.get_api().query

    state_for_clusters: dict[str, list[dict[str, Any]]] = {}
    for ns in get_candidate_namespaces(query_func):
        cluster_state = state_for_clusters.setdefault(ns.cluster.name, [])
        cluster_state.append({
            "namespace": ns.name,
            "cluster_admin": bool(ns.cluster_admin),
            "network_policies_allow": [
                {
                    "namespace": source.name,
                    "cluster": source.cluster.name,
                }
                for source in ns.network_policies_allow or []
            ],
        })

    for cluster_state in state_for_clusters.values():
        cluster_state.sort(key=itemgetter("namespace"))

    return {
        "state": {
            cluster: {"shard": cluster, "hash": DeepHash(state).get(state)}
            for cluster, state in state_for_clusters.items()
        }
    }


def construct_oc_resource(name: str, source_ns: str) -> OR:
    body = {
        "apiVersion": "networking.k8s.io/v1",
        "kind": "NetworkPolicy",
        "metadata": {"name": name},
        "spec": {
            "ingress": [
                {
                    "from": [
                        {
                            "namespaceSelector": {
                                "matchLabels": {
                                    "kubernetes.io/metadata.name": source_ns
                                }
                            }
                        }
                    ]
                }
            ],
            "podSelector": {},
            "policyTypes": ["Ingress"],
        },
    }
    return OR(
        body, QONTRACT_INTEGRATION, QONTRACT_INTEGRATION_VERSION, error_details=name
    )


def fetch_desired_state(
    namespaces: Iterable[NamespaceV1],
    ri: ResourceInventory,
    oc_map: ob.ClusterMap,
) -> None:
    for namespace_info in namespaces:
        namespace = namespace_info.name
        cluster = namespace_info.cluster.name
        privileged = bool(namespace_info.cluster_admin)
        if not oc_map.get(cluster, privileged):
            continue
        source_namespaces = namespace_info.network_policies_allow or []
        for source_namespace_info in source_namespaces:
            source_namespace = source_namespace_info.name
            source_cluster = source_namespace_info.cluster.name
            if cluster != source_cluster:
                ri.register_error()
                msg = f"[{cluster}/{namespace}] Network Policy from cluster '{source_cluster}' not allowed."
                logging.error(msg)
                continue
            resource_name = f"allow-from-{source_namespace}-namespace"
            oc_resource = construct_oc_resource(resource_name, source_namespace)
            ri.add_desired(
                cluster,
                namespace,
                "NetworkPolicy",
                resource_name,
                oc_resource,
                privileged=privileged,
            )


@defer
def run(
    dry_run: bool,
    thread_pool_size: int = DEFAULT_THREAD_POOL_SIZE,
    internal: bool | None = None,
    defer: Callable | None = None,
    *,
    cluster_name: Iterable[str] | None = None,
) -> None:
    gqlapi = gql.get_api()

    cluster_names = set(cluster_name or ())
    namespaces = []
    for namespace_info in get_candidate_namespaces(gqlapi.query):
        if cluster_names and namespace_info.cluster.name not in cluster_names:
            continue

        shard_key = f"{namespace_info.cluster.name}/{namespace_info.name}"

        if not is_in_shard(shard_key):
            continue

        namespaces.append(namespace_info)

    if not namespaces:
        return

    privilege_resolver = ob.NamespacePrivilegeResolver({
        (ns.cluster.name, ns.name): bool(ns.cluster_admin) for ns in namespaces
    })

    ri, oc_map = ob.fetch_current_state(
        namespaces=[ns.model_dump(by_alias=True) for ns in namespaces],
        thread_pool_size=thread_pool_size,
        integration=QONTRACT_INTEGRATION,
        integration_version=QONTRACT_INTEGRATION_VERSION,
        override_managed_types=["NetworkPolicy"],
        internal=internal,
    )
    if defer:
        defer(oc_map.cleanup)
    fetch_desired_state(namespaces, ri, oc_map)
    ob.publish_metrics(ri, QONTRACT_INTEGRATION)
    ob.realize_data(
        dry_run,
        oc_map,
        ri,
        thread_pool_size,
        privilege_resolver=privilege_resolver,
    )

    if ri.has_error_registered():
        sys.exit(1)
