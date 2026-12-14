"""OpenShift RoleBindings integration.

Manages namespace-scoped RoleBindings within OpenShift namespaces.
"""

from __future__ import annotations

import sys
from operator import itemgetter
from typing import TYPE_CHECKING, Any

from deepdiff import DeepHash

import reconcile.openshift_base as ob
from reconcile.openshift_bindings.constants import (
    OPENSHIFT_ROLEBINDINGS_INTEGRATION_NAME,
)
from reconcile.openshift_bindings.models import (
    BindingUser,
    RoleBindingRole,
    RoleBindingSpec,
)
from reconcile.openshift_bindings.utils import (
    is_valid_namespace,
)
from reconcile.typed_queries.app_interface_roles import get_app_interface_roles
from reconcile.typed_queries.namespaces import get_namespaces
from reconcile.utils import expiration
from reconcile.utils.constants import DEFAULT_THREAD_POOL_SIZE
from reconcile.utils.defer import defer
from reconcile.utils.membershipsources.resolver import (
    resolve_role_members,
)
from reconcile.utils.runtime.integration import (
    DesiredStateShardConfig,
    PydanticRunParams,
    QontractReconcileIntegration,
)
from reconcile.utils.semver_helper import make_semver

if TYPE_CHECKING:
    from collections.abc import Callable

    from reconcile.gql_definitions.common.app_interface_roles import (
        AccessV1,
        RoleV1,
    )
    from reconcile.utils.oc import OC_Map
    from reconcile.utils.openshift_resource import ResourceInventory

QONTRACT_INTEGRATION_VERSION = make_semver(0, 3, 0)
QONTRACT_INTEGRATION_MANAGED_TYPE = "RoleBinding.rbac.authorization.k8s.io"


def _is_relevant_access(access: AccessV1) -> bool:
    """Whether an access can produce a RoleBinding."""
    return bool(
        access.namespace
        and is_valid_namespace(access.namespace)
        and (access.role or access.cluster_role)
    )


def _get_role_candidates() -> list[RoleV1]:
    """Unresolved app-interface roles with at least one RoleBinding-relevant
    access. Shared by get_early_exit_desired_state() (which projects it) and
    fetch_desired_state() (which resolves memberships on the full candidate
    set before filtering generated bindings to allowed_clusters), so the
    early-exit snapshot and the real run cannot drift apart."""
    return [
        role
        for role in expiration.filter(get_app_interface_roles())
        if any(_is_relevant_access(access) for access in role.access or [])
    ]


class OpenShiftRoleBindingsIntegrationParams(PydanticRunParams):
    support_role_ref: bool = False
    enforced_user_keys: list[str] | None = None
    thread_pool_size: int = DEFAULT_THREAD_POOL_SIZE
    internal: bool | None = None
    cluster_name: list[str] | None = None


class OpenShiftRoleBindingsIntegration(
    QontractReconcileIntegration[OpenShiftRoleBindingsIntegrationParams],
):
    """Manages RoleBindings within OpenShift namespaces."""

    @defer
    def run(self, dry_run: bool, defer: Callable | None = None) -> None:
        ri, oc_map = self.fetch_current_state()
        if defer:
            defer(oc_map.cleanup)
        allowed_clusters = self._allowed_clusters(oc_map)
        self.fetch_desired_state(
            ri,
            support_role_ref=self.params.support_role_ref,
            enforced_user_keys=self.params.enforced_user_keys,
            allowed_clusters=allowed_clusters,
        )
        ob.publish_metrics(ri, self.name)
        ob.realize_data(dry_run, oc_map, ri, self.params.thread_pool_size)
        if ri.has_error_registered():
            sys.exit(1)

    @property
    def integration_version(self) -> str:
        return QONTRACT_INTEGRATION_VERSION

    @property
    def name(self) -> str:
        return OPENSHIFT_ROLEBINDINGS_INTEGRATION_NAME

    def _shard_clusters(self) -> set[str] | None:
        """The clusters of a sharded run, or None for an unsharded run."""
        if self.params.cluster_name:
            return set(self.params.cluster_name)
        return None

    def _allowed_clusters(self, oc_map: OC_Map) -> set[str] | None:
        shard_clusters = self._shard_clusters()
        reachable_clusters = set(oc_map.clusters())
        if shard_clusters is None:
            return reachable_clusters
        return reachable_clusters & shard_clusters

    def get_early_exit_desired_state(self) -> dict[str, Any]:
        """Desired state for early exit: the app-interface role
        configuration per cluster, derived from the same role candidate
        helper the real run uses, without resolving membership sources
        (no LDAP or other provider lookups). The comparison-bundle check
        therefore decides on app-interface configuration changes, not on
        membership-provider drift."""
        state_for_clusters: dict[str, list[dict[str, Any]]] = {}
        for role in _get_role_candidates():
            for access in role.access or []:
                if not _is_relevant_access(access):
                    continue
                namespace = access.namespace
                assert namespace is not None
                cluster_state = state_for_clusters.setdefault(
                    namespace.cluster.name, []
                )
                cluster_state.append({
                    "role": role.name,
                    "namespace": namespace.name,
                    "role_binding": access.role,
                    "cluster_role_binding": access.cluster_role,
                    "expiration_date": role.expiration_date,
                    "member_sources": [
                        ms.model_dump() for ms in role.member_sources or []
                    ],
                    "users": [u.model_dump() for u in role.users],
                    "bots": [b.model_dump() for b in role.bots],
                })

        for cluster_state in state_for_clusters.values():
            cluster_state.sort(key=itemgetter("namespace"))

        return {
            "state": {
                cluster: {"shard": cluster, "hash": DeepHash(state).get(state)}
                for cluster, state in state_for_clusters.items()
            }
        }

    def get_desired_state_shard_config(self) -> DesiredStateShardConfig:
        return DesiredStateShardConfig(
            shard_arg_name="cluster_name",
            shard_arg_is_collection=True,
            shard_path_selectors={"state.*.shard"},
            sharded_run_review=lambda proposal: len(proposal.proposed_shards) <= 2,
        )

    def fetch_current_state(self) -> tuple[ResourceInventory, OC_Map]:
        """Fetch current RoleBindings state from namespaces."""
        shard_clusters = self._shard_clusters()
        namespaces = [
            namespace.model_dump(by_alias=True, exclude={"openshift_resources"})
            for namespace in get_namespaces()
            if is_valid_namespace(namespace)
            and (shard_clusters is None or namespace.cluster.name in shard_clusters)
        ]
        return ob.fetch_current_state(
            namespaces=namespaces,
            thread_pool_size=self.params.thread_pool_size,
            integration=self.name,
            integration_version=self.integration_version,
            override_managed_types=[QONTRACT_INTEGRATION_MANAGED_TYPE],
            internal=self.params.internal,
        )

    def fetch_desired_state(
        self,
        ri: ResourceInventory | None,
        support_role_ref: bool = False,
        enforced_user_keys: list[str] | None = None,
        allowed_clusters: set[str] | None = None,
    ) -> None:
        if allowed_clusters is not None and not allowed_clusters:
            return
        if ri is None:
            return
        # Resolve memberships on the full candidate set (the same helper the
        # early-exit snapshot projects), then filter the generated bindings to
        # allowed_clusters below - do not exclude roles before resolution.
        roles = _get_role_candidates()
        resolved_roles = resolve_role_members(
            roles,
            user_cls=BindingUser,
            role_cls=RoleBindingRole,
        )
        for role in resolved_roles:
            rolebindings: list[RoleBindingSpec] = (
                RoleBindingSpec.create_rb_specs_from_role(
                    role,
                    enforced_user_keys,
                    support_role_ref,
                )
            )
            if allowed_clusters is not None:
                rolebindings = [
                    rolebinding
                    for rolebinding in rolebindings
                    if rolebinding.cluster.name in allowed_clusters
                ]
            for rolebinding in rolebindings:
                for oc_resource in rolebinding.get_openshift_resources(
                    self.name,
                    self.integration_version,
                    privileged=rolebinding.privileged,
                ):
                    if not ri.get_desired(
                        rolebinding.cluster.name,
                        rolebinding.namespace.name,
                        QONTRACT_INTEGRATION_MANAGED_TYPE,
                        oc_resource.resource_name,
                    ):
                        ri.add_desired(
                            cluster=rolebinding.cluster.name,
                            namespace=rolebinding.namespace.name,
                            resource_type=QONTRACT_INTEGRATION_MANAGED_TYPE,
                            name=oc_resource.resource_name,
                            value=oc_resource.resource,
                            privileged=oc_resource.privileged,
                        )
