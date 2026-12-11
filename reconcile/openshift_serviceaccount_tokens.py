from __future__ import annotations

import logging
import random
import sys
from operator import itemgetter
from typing import TYPE_CHECKING, Any

from deepdiff import DeepHash

import reconcile.openshift_base as ob
from reconcile.gql_definitions.openshift_serviceaccount_tokens.tokens import NamespaceV1
from reconcile.gql_definitions.openshift_serviceaccount_tokens.tokens import (
    query as serviceaccount_tokens_query,
)
from reconcile.utils import gql
from reconcile.utils.constants import DEFAULT_THREAD_POOL_SIZE
from reconcile.utils.defer import defer
from reconcile.utils.disabled_integrations import integration_is_enabled
from reconcile.utils.openshift_resource import OpenshiftResource as OR
from reconcile.utils.openshift_resource import ResourceInventory
from reconcile.utils.runtime.integration import DesiredStateShardConfig
from reconcile.utils.semver_helper import make_semver
from reconcile.utils.vault import VaultClient

if TYPE_CHECKING:
    from collections.abc import Callable, Iterable

    from reconcile.utils.oc import OC_Map

QONTRACT_INTEGRATION = "openshift-serviceaccount-tokens"
QONTRACT_INTEGRATION_VERSION = make_semver(0, 1, 0)


def desired_state_shard_config() -> DesiredStateShardConfig:
    return DesiredStateShardConfig(
        shard_arg_name="cluster_name",
        shard_arg_is_collection=True,
        shard_path_selectors={"state.*.shard"},
        sharded_run_review=lambda proposal: len(proposal.proposed_shards) <= 2,
    )


def early_exit_desired_state(*args: Any, **kwargs: Any) -> dict[str, Any]:
    """Desired state for early exit: the app interface service account
    token definitions per cluster, derived from a single GQL query without
    any additional requests. Used to detect early-exit eligibility and the
    affected clusters (shards) in MR checks."""
    if not (query_func := kwargs.get("query_func")):
        query_func = gql.get_api().query

    state_for_clusters: dict[str, list[dict[str, Any]]] = {}
    for ns in canonicalize_namespaces(
        get_namespaces_with_serviceaccount_tokens(query_func)
    ):
        cluster_state = state_for_clusters.setdefault(ns.cluster.name, [])
        cluster_state.append(ns.model_dump(by_alias=True))

    for cluster_state in state_for_clusters.values():
        cluster_state.sort(key=itemgetter("name"))

    return {
        "state": {
            cluster: {"shard": cluster, "hash": DeepHash(state).get(state)}
            for cluster, state in state_for_clusters.items()
        }
    }


def construct_sa_token_oc_resource(name: str, sa_token: str) -> OR:
    body = {
        "apiVersion": "v1",
        "kind": "Secret",
        "type": "Opaque",
        "metadata": {
            "name": name,
        },
        "data": {"token": sa_token},
    }
    return OR(
        body, QONTRACT_INTEGRATION, QONTRACT_INTEGRATION_VERSION, error_details=name
    )


def service_account_token_request(name: str) -> OR:
    """Create a service account token secret for a given service account."""
    body = {
        "apiVersion": "v1",
        "kind": "Secret",
        "type": "kubernetes.io/service-account-token",
        "metadata": {
            # service-account-name-<random-number>
            "name": f"{name}-token-{random.randrange(99999):05d}",
            "annotations": {
                "kubernetes.io/service-account.name": name,
            },
        },
    }
    return OR(
        body,
        # We are marking this token secret as "unmanaged" because we just want to create it
        # and not manage it in the future.
        # Openshift will delete this token secret automatically if the service account is deleted.
        f"{QONTRACT_INTEGRATION}-unmanaged",
        QONTRACT_INTEGRATION_VERSION,
        error_details=name,
    )


def get_tokens_for_service_account(
    service_account: str, tokens: list[dict]
) -> list[dict]:
    result = []
    for token in tokens:
        # if we start creating a dedicated token secret for this integration,
        # it could have a label or annotation we could rely on.
        if (
            token["metadata"]
            .get("annotations", {})
            .get("kubernetes.io/service-account.name")
            == service_account
            and token["type"] == "kubernetes.io/service-account-token"
        ):
            result.append(token)  # ruff: ignore[manual-list-comprehension]
    return result


def fetch_desired_state(
    namespaces: list[NamespaceV1], ri: ResourceInventory, oc_map: OC_Map
) -> None:
    for namespace in namespaces:
        if not namespace.openshift_service_account_tokens:
            continue

        oc = oc_map.get(namespace.cluster.name)
        if isinstance(oc, ob.OCLogMsg):
            logging.log(level=oc.log_level, msg=oc.message)
            continue

        for sat in namespace.openshift_service_account_tokens:
            oc = oc_map.get(sat.namespace.cluster.name)
            if isinstance(oc, ob.OCLogMsg):
                if oc.log_level >= logging.ERROR:
                    ri.register_error()
                logging.log(level=oc.log_level, msg=oc.message)
                continue

            namespace_secrets = oc.get_items(
                kind="Secret", namespace=sat.namespace.name
            )
            try:
                sa_tokens = get_tokens_for_service_account(
                    sat.service_account_name, namespace_secrets
                )
                if not sa_tokens:
                    # OpenShfit 4.16+ does not automatically create service account tokens anymore so we need to create them manually.
                    logging.info(
                        f"[{sat.namespace.cluster.name}/{sat.namespace.name}] Creating token for service account: {sat.service_account_name}"
                    )
                    # Be aware: The secret won't be created by OpenShift as long as the service account doesn't exist.
                    ri.add_desired_resource(
                        cluster=sat.namespace.cluster.name,
                        namespace=sat.namespace.name,
                        resource=service_account_token_request(
                            sat.service_account_name
                        ),
                    )
                    continue

                sa_tokens.sort(key=lambda t: t["metadata"]["name"])
                # take the first token found
                sa_token = sa_tokens[0]["data"]["token"]
            except KeyError:
                logging.error(
                    f"[{sat.namespace.cluster.name}/{sat.namespace.name}] Token not found for service account: {sat.service_account_name}"
                )
                raise

            oc_resource = construct_sa_token_oc_resource(
                name=(
                    sat.name
                    or f"{sat.namespace.cluster.name}-{sat.namespace.name}-{sat.service_account_name}"
                ),
                sa_token=sa_token,
            )
            ri.add_desired_resource(
                namespace.cluster.name,
                namespace.name,
                oc_resource,
            )


def write_outputs_to_vault(
    vault_client: VaultClient, vault_path: str, ri: ResourceInventory
) -> None:
    integration_name = QONTRACT_INTEGRATION.replace("_", "-")
    for cluster, namespace, _, data in ri:
        for name, d_item in data["desired"].items():
            if body_data := d_item.body.get("data"):
                # write secret to per-namespace location
                secret_path = (
                    f"{vault_path}/{integration_name}/{cluster}/{namespace}/{name}"
                )
                secret = {"path": secret_path, "data": body_data}
                vault_client.write(secret)
                # write secret to shared-resources location
                secret_path = f"{vault_path}/{integration_name}/shared-resources/{name}"
                secret = {"path": secret_path, "data": body_data}
                vault_client.write(secret)


def canonicalize_namespaces(namespaces: Iterable[NamespaceV1]) -> list[NamespaceV1]:
    canonicalized_namespaces: dict[str, NamespaceV1] = {}
    for namespace in namespaces:
        ob.aggregate_shared_resources_typed(namespace)
        if namespace.openshift_service_account_tokens:
            canonicalized_namespaces[f"{namespace.cluster.name}/{namespace.name}"] = (
                namespace
            )
    for namespace in list(canonicalized_namespaces.values()):
        for sat in namespace.openshift_service_account_tokens or []:
            key = f"{sat.namespace.cluster.name}/{sat.namespace.name}"
            if key not in canonicalized_namespaces:
                canonicalized_namespaces[key] = NamespaceV1(
                    **sat.namespace.model_dump(by_alias=True),
                    sharedResources=None,
                    openshiftServiceAccountTokens=None,
                )
    return list(canonicalized_namespaces.values())


def get_namespaces_with_serviceaccount_tokens(
    query_func: Callable,
) -> list[NamespaceV1]:
    return [
        namespace
        for namespace in serviceaccount_tokens_query(query_func=query_func).namespaces
        or []
        if integration_is_enabled(QONTRACT_INTEGRATION, namespace.cluster)
        and not bool(namespace.delete)
        and (
            namespace.openshift_service_account_tokens
            or any(
                sr.openshift_service_account_tokens
                for sr in namespace.shared_resources or []
            )
        )
    ]


@defer
def run(
    dry_run: bool,
    thread_pool_size: int = DEFAULT_THREAD_POOL_SIZE,
    internal: bool | None = None,
    vault_output_path: str = "",
    defer: Callable | None = None,
    *,
    cluster_name: Iterable[str] | None = None,
) -> None:
    gql_api = gql.get_api()
    token_namespaces = get_namespaces_with_serviceaccount_tokens(gql_api.query)
    # shard filter applies to the namespaces declaring tokens - the secrets
    # land there. canonicalize_namespaces then (re-)adds cross-cluster token
    # target namespaces, which are needed for OC reads and add no desired
    # state of their own.
    shard_clusters = set(cluster_name or [])
    if shard_clusters:
        token_namespaces = [
            ns for ns in token_namespaces if ns.cluster.name in shard_clusters
        ]
    namespaces = canonicalize_namespaces(token_namespaces)
    ri, oc_map = ob.fetch_current_state(
        namespaces=[ns.model_dump(by_alias=True) for ns in namespaces],
        thread_pool_size=thread_pool_size,
        integration=QONTRACT_INTEGRATION,
        integration_version=QONTRACT_INTEGRATION_VERSION,
        override_managed_types=["Secret"],
        internal=internal,
    )
    if defer:
        defer(oc_map.cleanup)
    fetch_desired_state(namespaces, ri, oc_map)
    ob.publish_metrics(ri, QONTRACT_INTEGRATION)
    ob.realize_data(dry_run, oc_map, ri, thread_pool_size)
    if not dry_run and vault_output_path:
        write_outputs_to_vault(VaultClient.get_instance(), vault_output_path, ri)

    if ri.has_error_registered():
        sys.exit(1)
