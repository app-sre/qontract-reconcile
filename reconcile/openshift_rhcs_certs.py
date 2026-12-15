from __future__ import annotations

import logging
import sys
import time
from collections import defaultdict
from typing import TYPE_CHECKING, Any

from deepdiff import DeepHash

import reconcile.openshift_base as ob
import reconcile.openshift_resources_base as orb
from reconcile.gql_definitions.rhcs.certs import (
    NamespaceV1,
    OpenshiftResourceRhcsCert,
)
from reconcile.gql_definitions.rhcs.certs import (
    query as rhcs_certs_query,
)
from reconcile.typed_queries.app_interface_vault_settings import (
    get_app_interface_vault_settings,
)
from reconcile.typed_queries.rhcs_provider_settings import get_rhcs_provider_settings
from reconcile.utils import gql, metrics
from reconcile.utils.constants import DEFAULT_THREAD_POOL_SIZE
from reconcile.utils.defer import defer
from reconcile.utils.disabled_integrations import integration_is_enabled
from reconcile.utils.metrics import GaugeMetric, normalize_integration_name
from reconcile.utils.oc_map import init_oc_map_from_namespaces
from reconcile.utils.openshift_resource import OpenshiftResource as OR
from reconcile.utils.openshift_resource import (
    ResourceInventory,
    base64_encode_secret_field_value,
)
from reconcile.utils.rhcsv2_certs import (
    CertificateFormat,
    RhcsV2CertPem,
    RhcsV2CertPkcs12,
    generate_cert,
)
from reconcile.utils.runtime.integration import DesiredStateShardConfig
from reconcile.utils.secret_reader import create_secret_reader
from reconcile.utils.semver_helper import make_semver
from reconcile.utils.status import ExitCodes
from reconcile.utils.vault import SecretNotFoundError, VaultClient

if TYPE_CHECKING:
    from collections.abc import Callable, Iterable, Mapping

    from reconcile.gql_definitions.common.rhcs_provider_settings import (
        RhcsProviderSettingsV1,
    )

QONTRACT_INTEGRATION = "openshift-rhcs-certs"
QONTRACT_INTEGRATION_VERSION = make_semver(1, 9, 3)


def desired_state_shard_config() -> DesiredStateShardConfig:
    return DesiredStateShardConfig(
        shard_arg_name="cluster_name",
        shard_arg_is_collection=True,
        shard_path_selectors={
            "state.*.shard",
        },
        sharded_run_review=lambda proposal: len(proposal.proposed_shards) <= 2,
    )


class OpenshiftRhcsCertExpiration(GaugeMetric):
    """Expiration timestamp of RHCS certificate stored in Vault."""

    integration: str = normalize_integration_name(QONTRACT_INTEGRATION)
    cert_name: str
    cluster: str
    namespace: str
    renewal_threshold_days: str

    @classmethod
    def name(cls) -> str:
        return "qontract_reconcile_rhcs_cert_expiration_timestamp"


def _generate_placeholder_cert(
    cert_format: CertificateFormat,
) -> RhcsV2CertPem | RhcsV2CertPkcs12:
    match cert_format:
        case CertificateFormat.PKCS12:
            return RhcsV2CertPkcs12(
                pkcs12_keystore="PLACEHOLDER_KEYSTORE",
                pkcs12_truststore="PLACEHOLDER_TRUSTSTORE",
                expiration_timestamp=int(time.time()),
            )
        case CertificateFormat.PEM:
            return RhcsV2CertPem(
                certificate="PLACEHOLDER_CERT",
                private_key="PLACEHOLDER_PRIVATE_KEY",
                ca_cert="PLACEHOLDER_CA_CERT",
                expiration_timestamp=int(time.time()),
            )


def get_certificate_format(
    cert_resource: OpenshiftResourceRhcsCert,
) -> CertificateFormat:
    return CertificateFormat(cert_resource.certificate_format or "PEM")


def get_namespaces_with_rhcs_certs(
    query_func: Callable,
    cluster_name: Iterable[str] | None = None,
) -> list[NamespaceV1]:
    result: list[NamespaceV1] = []
    for ns in rhcs_certs_query(query_func=query_func).namespaces or []:
        ob.aggregate_shared_resources_typed(ns)
        if (
            integration_is_enabled(QONTRACT_INTEGRATION, ns.cluster)
            and not bool(ns.delete)
            and (not cluster_name or ns.cluster.name in cluster_name)
            and ns.openshift_resources
        ):
            result.append(ns)
    return result


def construct_rhcs_cert_oc_secret(
    secret_name: str,
    cert: Mapping[str, Any],
    annotations: Mapping[str, str],
    certificate_format: CertificateFormat,
) -> OR:
    body: dict[str, Any] = {
        "apiVersion": "v1",
        "kind": "Secret",
        "metadata": {"name": secret_name, "annotations": annotations},
    }
    match certificate_format:
        case CertificateFormat.PKCS12:
            body["type"] = "Opaque"
        case CertificateFormat.PEM:
            body["type"] = "kubernetes.io/tls"
    for k, v in cert.items():
        v = base64_encode_secret_field_value(v)
        body.setdefault("data", {})[k] = v
    return OR(body, QONTRACT_INTEGRATION, QONTRACT_INTEGRATION_VERSION)


def cert_expires_within_threshold(
    ns: NamespaceV1,
    cert_resource: OpenshiftResourceRhcsCert,
    vault_cert_secret: Mapping[str, Any],
) -> bool:
    auto_renew_threshold_days = cert_resource.auto_renew_threshold_days or 7
    expires_in = int(vault_cert_secret["expiration_timestamp"]) - time.time()
    threshold_in_seconds = 60 * 60 * 24 * auto_renew_threshold_days
    if expires_in < threshold_in_seconds:
        logging.info(
            f"Existing cert expires within threshold: cluster='{ns.cluster.name}', namespace='{ns.name}', secret='{cert_resource.secret_name}', threshold='{auto_renew_threshold_days} days'"
        )
        return True
    return False


def cert_format_mismatch(
    ns: NamespaceV1,
    cert_resource: OpenshiftResourceRhcsCert,
    vault_cert_secret: Mapping[str, Any],
) -> bool:
    """Check if the Vault secret's keys don't match the desired certificate_format."""
    desired_format = get_certificate_format(cert_resource)
    match desired_format:
        case CertificateFormat.PEM:
            is_mismatch = "tls.crt" not in vault_cert_secret
        case CertificateFormat.PKCS12:
            is_mismatch = "keystore.pkcs12.b64" not in vault_cert_secret
    if is_mismatch:
        logging.info(
            f"Certificate format mismatch: cluster='{ns.cluster.name}', namespace='{ns.name}', secret='{cert_resource.secret_name}', desired_format='{desired_format}'"
        )
    return is_mismatch


def get_vault_cert_secret(
    ns: NamespaceV1,
    cert_resource: OpenshiftResourceRhcsCert,
    vault: VaultClient,
    vault_base_path: str,
) -> dict | None:
    vault_cert_secret = None
    try:
        vault_cert_secret = vault.read_all({
            "path": f"{vault_base_path}/{ns.cluster.name}/{ns.name}/{cert_resource.secret_name}"
        })
    except SecretNotFoundError:
        logging.info(
            f"No existing cert found for cluster='{ns.cluster.name}', namespace='{ns.name}', secret='{cert_resource.secret_name}''"
        )
    return vault_cert_secret


def generate_vault_cert_secret(
    dry_run: bool,
    ns: NamespaceV1,
    cert_resource: OpenshiftResourceRhcsCert,
    vault: VaultClient,
    vault_base_path: str,
    issuer_url: str,
    ca_cert_url: str,
) -> dict:
    logging.info(
        f"Creating cert with service account credentials for '{cert_resource.service_account_name}'. cluster='{ns.cluster.name}', namespace='{ns.name}', secret='{cert_resource.secret_name}'"
    )
    sa_password = vault.read(cert_resource.service_account_password.model_dump())
    cert_format = get_certificate_format(cert_resource)

    if dry_run:
        rhcs_cert = _generate_placeholder_cert(cert_format)
    else:
        try:
            rhcs_cert = generate_cert(
                issuer_url=issuer_url,
                uid=cert_resource.service_account_name,
                pwd=sa_password,
                ca_url=ca_cert_url,
                cert_format=cert_format,
            )
        except ValueError as e:
            raise Exception(
                f"Certificate generation failed using service account '{cert_resource.service_account_name}': {e}"
            ) from None
        logging.info(
            f"Writing cert details to Vault at {vault_base_path}/{ns.cluster.name}/{ns.name}/{cert_resource.secret_name}"
        )
        vault.write(
            secret={
                "data": rhcs_cert.model_dump(by_alias=True, exclude_none=True),
                "path": f"{vault_base_path}/{ns.cluster.name}/{ns.name}/{cert_resource.secret_name}",
            },
            decode_base64=False,
        )
    return rhcs_cert.model_dump(by_alias=True, exclude_none=True)


def fetch_openshift_resource_for_cert_resource(
    dry_run: bool,
    ns: NamespaceV1,
    cert_resource: OpenshiftResourceRhcsCert,
    vault: VaultClient,
    rhcs_settings: RhcsProviderSettingsV1,
) -> OR:
    vault_base_path = f"{rhcs_settings.vault_base_path}/{QONTRACT_INTEGRATION}"
    vault_cert_secret = get_vault_cert_secret(ns, cert_resource, vault, vault_base_path)
    if (
        vault_cert_secret is None
        or cert_expires_within_threshold(ns, cert_resource, vault_cert_secret)
        or cert_format_mismatch(ns, cert_resource, vault_cert_secret)
    ):
        vault_cert_secret = generate_vault_cert_secret(
            dry_run,
            ns,
            cert_resource,
            vault,
            vault_base_path,
            rhcs_settings.issuer_url,
            rhcs_settings.ca_cert_url,
        )

    if not dry_run:
        metrics.set_gauge(
            OpenshiftRhcsCertExpiration(
                cert_name=cert_resource.secret_name,
                namespace=ns.name,
                cluster=ns.cluster.name,
                renewal_threshold_days=str(
                    cert_resource.auto_renew_threshold_days or 7
                ),
            ),
            int(vault_cert_secret["expiration_timestamp"]),
        )

    return construct_rhcs_cert_oc_secret(
        secret_name=cert_resource.secret_name,
        cert=vault_cert_secret,
        annotations=cert_resource.annotations or {},
        certificate_format=get_certificate_format(cert_resource),
    )


def fetch_desired_state(
    dry_run: bool,
    namespaces: list[NamespaceV1],
    ri: ResourceInventory,
    query_func: Callable,
) -> None:
    vault = VaultClient.get_instance()
    cert_provider = get_rhcs_provider_settings(query_func=query_func)
    for ns in namespaces:
        for cert_resource in ns.openshift_resources or []:
            ri.add_desired_resource(
                cluster=ns.cluster.name,
                namespace=ns.name,
                resource=fetch_openshift_resource_for_cert_resource(
                    dry_run, ns, cert_resource, vault, cert_provider
                ),
            )


@defer
def run(
    dry_run: bool,
    thread_pool_size: int = DEFAULT_THREAD_POOL_SIZE,
    internal: bool | None = None,
    cluster_name: Iterable[str] | None = None,
    defer: Callable | None = None,
) -> None:
    gql_api = gql.get_api()
    vault_settings = get_app_interface_vault_settings()
    secret_reader = create_secret_reader(use_vault=vault_settings.vault)
    namespaces = get_namespaces_with_rhcs_certs(gql_api.query, cluster_name)
    if not namespaces:
        logging.debug(
            f"No rhcs-cert definitions found in app-interface for {cluster_name}"
        )
        sys.exit(ExitCodes.SUCCESS)
    oc_map = init_oc_map_from_namespaces(
        namespaces=namespaces,
        integration=QONTRACT_INTEGRATION,
        secret_reader=secret_reader,
        internal=internal,
        thread_pool_size=thread_pool_size,
    )
    if defer:
        defer(oc_map.cleanup)
    ri = ResourceInventory()
    state_specs = ob.init_specs_to_fetch(
        ri,
        oc_map,
        namespaces=[ns.model_dump(by_alias=True) for ns in namespaces],
        override_managed_types=["Secret"],
    )
    for spec in state_specs:
        if isinstance(spec, ob.CurrentStateSpec):
            orb.fetch_current_state(
                spec.oc,
                ri,
                spec.cluster,
                spec.namespace,
                spec.kind,
                spec.resource_names,
            )
    fetch_desired_state(dry_run, namespaces, ri, gql_api.query)
    ob.realize_data(dry_run, oc_map, ri, thread_pool_size)
    ob.publish_metrics(ri, QONTRACT_INTEGRATION)
    if ri.has_error_registered():
        sys.exit(1)


def early_exit_desired_state(*args: Any, **kwargs: Any) -> dict[str, Any]:
    if not (query_func := kwargs.get("query_func")):
        query_func = gql.get_api().query

    cluster_name = kwargs.get("cluster_name")
    namespaces = get_namespaces_with_rhcs_certs(query_func, cluster_name)
    if not namespaces:
        return {"state": {}}

    # the provider settings are part of every cluster's state: a change to
    # them marks all clusters as affected, which makes the sharded run
    # review fall back to a full run
    cert_provider = get_rhcs_provider_settings(query_func=query_func).model_dump()

    state_for_clusters: dict[str, list[dict[str, Any]]] = defaultdict(list)
    for ns in namespaces:
        state_for_clusters[ns.cluster.name].append(ns.model_dump())

    state: dict[str, dict[str, Any]] = {}
    for cluster, cluster_state in state_for_clusters.items():
        # DeepHash keys unhashable objects by identity: the lookup must use
        # the exact object that was hashed, not an equal copy
        obj = (cert_provider, cluster_state)
        state[cluster] = {
            "shard": cluster,
            "hash": DeepHash(obj).get(obj),
        }
    return {"state": state}
