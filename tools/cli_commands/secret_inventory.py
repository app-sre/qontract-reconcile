"""Read-only Vault secret inventory using qontract-server GraphQL and Vault RBAC.

Derives secret ownership from Vault RBAC write policies and External Resource
specs, derives consumer pickup modes per consumer, and identifies metadata gaps
without ever reading Vault secret values (/data/*).

Phase 1 intentionally evaluates Vault policies offline from qontract-server
GraphQL (using python-hcl2 + JSON parsing) rather than calling Vault's native
``POST /v1/sys/capabilities`` API so the inventory join itself requires zero
live Vault API calls or credentials.
"""

from __future__ import annotations

import dataclasses
import functools
import json
import logging
import re
import textwrap
from collections import Counter, defaultdict
from collections.abc import Mapping
from typing import TYPE_CHECKING, Any, Protocol
from urllib.parse import urlsplit

import hcl2
from hcl2.utils import SerializationOptions
from lark.exceptions import LarkError
from tabulate import tabulate

from reconcile.gql_definitions.vault_secret_inventory.vault_secret_inventory import (
    NamespaceOpenshiftResourceVaultSecretV1,
    OidcPermissionVaultV1,
    SharedResourcesV1_NamespaceOpenshiftResourceV1_NamespaceOpenshiftResourceVaultSecretV1,
    VaultApproleOptionsV1,
    VaultRoleKubernetesOptionsV1,
    VaultRoleOidcOptionsV1,
    VaultSecretEngineOptionsKVV1,
    VaultSecretInventoryQueryData,
)
from reconcile.gql_definitions.vault_secret_inventory.vault_secret_inventory import (
    query as vault_secret_inventory_query,
)
from reconcile.utils import config
from reconcile.utils.expiration import date_expired
from reconcile.utils.external_resources import get_external_resource_specs

if TYPE_CHECKING:
    from collections.abc import Callable, Iterable, Sequence

    from reconcile.utils.external_resource_spec import ExternalResourceSpec

WRITE_CAPABILITIES = frozenset({"create", "update", "patch", "delete"})
_ERV2_SUPPORTED_AWS_PROVIDERS = frozenset({
    "rds",
    "rds-proxy",
    "elasticache",
    "msk",
    "msk-connect",
    "kms",
    "cloudwatch",
    "vpc-endpoint",
    "vpc-endpoint-service",
})
_LEGACY_POLICY_CAPABILITIES: dict[str, frozenset[str]] = {
    "deny": frozenset({"deny"}),
    "read": frozenset({"read", "list"}),
    "write": frozenset({"create", "read", "update", "delete", "list"}),
    "sudo": frozenset({"create", "read", "update", "delete", "list", "sudo"}),
}

_HCL2_SERIALIZATION_OPTIONS = SerializationOptions(
    with_comments=False,
    explicit_blocks=False,
    strip_string_quotes=True,
)

VaultSecretResource = (
    NamespaceOpenshiftResourceVaultSecretV1
    | SharedResourcesV1_NamespaceOpenshiftResourceV1_NamespaceOpenshiftResourceVaultSecretV1
)


class _VaultInstanceLike(Protocol):
    address: str


@dataclasses.dataclass(frozen=True)
class PolicyRule:
    policy_name: str
    instance_key: str
    raw_path: str
    capabilities: frozenset[str]

    @property
    def is_deny(self) -> bool:
        return "deny" in self.capabilities

    @property
    def is_write(self) -> bool:
        return not self.is_deny and bool(self.capabilities & WRITE_CAPABILITIES)


@dataclasses.dataclass(frozen=True)
class ConsumerRef:
    cluster: str
    namespace: str
    app: str
    app_code: str | None
    environment: str | None
    k8s_secret_name: str | None
    k8s_secret_type: str | None
    version: int | None
    via_shared_resource: str | None
    pickup_mode: str
    pickup_mode_source: str
    declared_metadata: dict[str, Any]
    service_phase: str = "unknown"
    service_owners: tuple[str, ...] = ()
    escalation_policy: str | None = None


@dataclasses.dataclass(frozen=True)
class SecretRecord:
    vault_path: str
    mount: str
    kv_version: str
    owners: tuple[str, ...]
    owner_source: str
    owner_app_code: str | None
    write_rbac_roles: tuple[str, ...]
    machine_write_roles: tuple[str, ...]
    producer: str
    producer_source: str
    credential_type: str
    credential_type_source: str
    exposure: str
    consumers: tuple[ConsumerRef, ...]
    is_shared_secret: bool
    is_opaque_unclassified: bool
    gaps: tuple[str, ...]
    stale_write_rbac_roles: tuple[str, ...] = ()
    rotation_path: str = "unassigned"
    rotation_ring: str = "unclassified"

    @property
    def service_phases(self) -> tuple[str, ...]:
        return tuple(
            sorted({
                c.service_phase
                for c in self.consumers
                if c.service_phase and c.service_phase != "unknown"
            })
        )

    @property
    def clusters(self) -> tuple[str, ...]:
        return tuple(sorted({c.cluster for c in self.consumers if c.cluster}))

    @property
    def env_scope(self) -> str:
        phases = self.service_phases
        if not phases:
            return "unknown"
        if phases == ("prod",):
            return "prod-only"
        if "prod" in phases:
            return "prod+non-prod"
        return "non-prod"

    @property
    def pinned_consumer_count(self) -> int:
        if self.kv_version != "kv-v2":
            return 0
        return sum(1 for c in self.consumers if c.version is not None and c.version > 0)

    @property
    def auto_recycle_consumer_count(self) -> int:
        return sum(1 for c in self.consumers if c.pickup_mode == "qontract-recycle")

    @property
    def has_pinned_consumers(self) -> bool:
        return self.pinned_consumer_count > 0

    @property
    def has_all_auto_recycle(self) -> bool:
        return bool(self.consumers) and self.auto_recycle_consumer_count == len(
            self.consumers
        )

    @property
    def has_active_vault_writers(self) -> bool:
        return bool(set(self.write_rbac_roles) - set(self.stale_write_rbac_roles))

    @property
    def rotation_readiness(self) -> str:
        if self.kv_version not in {"kv-v1", "kv-v2"}:
            return "unknown-mount-version"
        pinned = self.pinned_consumer_count
        total = len(self.consumers)
        if pinned == 0:
            if self.has_all_auto_recycle:
                return "auto-sync+recycle"
            return "auto-sync (manual restart)"
        if pinned < total:
            if self.has_all_auto_recycle:
                return "mixed-pin+recycle"
            return "mixed-pin (manual restart)"
        if self.has_all_auto_recycle:
            return "mr-pinned+recycle"
        return "mr-pinned (manual restart)"


@dataclasses.dataclass(frozen=True)
class SecretInventoryMetricBucket:
    mount: str
    kv_version: str
    owner_source: str
    classified: str
    shared: str


def normalize_vault_address(address: str) -> str:
    """Normalize a Vault endpoint URL (lowercase scheme/host, strip default port and trailing slash)."""
    raw = address.strip().rstrip("/")
    if not raw:
        return ""
    parsed = urlsplit(raw)
    if not parsed.scheme or not parsed.hostname:
        return raw
    scheme = parsed.scheme.lower()
    host = parsed.hostname.lower()
    if ":" in host:
        host = f"[{host}]"
    try:
        port = parsed.port
    except ValueError:
        return raw
    default_port = 443 if scheme == "https" else 80 if scheme == "http" else None
    netloc = host if port is None or port == default_port else f"{host}:{port}"
    path = parsed.path.rstrip("/")
    return f"{scheme}://{netloc}{path}"


def normalize_instance_key(instance: _VaultInstanceLike | None) -> str:
    if not instance:
        return "default"
    addr = normalize_vault_address(instance.address)
    ns = str(getattr(instance, "namespace", None) or "").strip("/")
    return f"{addr}/{ns}" if ns else addr


def _vault_api_path(secret_path: str, kv_version: str) -> str:
    """Convert a logical secret path to the Vault HTTP API path evaluated by ACL policies.

    For KV v2 mounts, secret data writes target ``<mount>/data/<subpath>``.
    For KV v1 mounts, secret data writes target ``<mount>/<subpath>`` directly.
    """
    cleaned = secret_path.strip("/")
    if kv_version == "kv-v1":
        return cleaned
    mount, sep, subpath = cleaned.partition("/")
    if not sep or not subpath:
        return cleaned
    return f"{mount}/data/{subpath}"


def _extract_capabilities(body: Any) -> frozenset[str] | None:
    if not isinstance(body, Mapping):
        return None
    raw_caps = body.get("capabilities")
    if isinstance(raw_caps, list):
        return frozenset(
            str(cap).strip().lower() for cap in raw_caps if isinstance(cap, str)
        )
    raw_policy = body.get("policy")
    if isinstance(raw_policy, str):
        return _LEGACY_POLICY_CAPABILITIES.get(raw_policy.strip().lower())
    return None


def _iter_policy_path_entries(parsed_doc: Any) -> Iterable[tuple[str, Any]]:
    if not isinstance(parsed_doc, Mapping):
        return
    raw_paths = parsed_doc.get("path")
    if isinstance(raw_paths, list):
        for block in raw_paths:
            if isinstance(block, Mapping):
                for raw_path, body in block.items():
                    if isinstance(raw_path, str):
                        yield raw_path, body
    elif isinstance(raw_paths, Mapping):
        for raw_path, body in raw_paths.items():
            if isinstance(raw_path, str):
                yield raw_path, body


def parse_vault_policy_hcl(
    policy_name: str, rules_hcl: str, instance_key: str = "default"
) -> list[PolicyRule]:
    """Parse Vault HCL or JSON policy rules into PolicyRule entries via python-hcl2."""
    stripped = (rules_hcl or "").strip()
    if not stripped:
        return []

    try:
        if stripped.startswith("{"):
            parsed_doc: Any = json.loads(stripped)
        else:
            parsed_doc = hcl2.loads(
                rules_hcl, serialization_options=_HCL2_SERIALIZATION_OPTIONS
            )
    except (json.JSONDecodeError, LarkError, ValueError) as exc:
        logging.warning(
            "Failed to parse Vault policy %r (%s): %s",
            policy_name,
            instance_key,
            exc,
        )
        return []

    parsed: list[PolicyRule] = []
    for raw_path, body in _iter_policy_path_entries(parsed_doc):
        caps = _extract_capabilities(body)
        if caps is None:
            continue
        parsed.append(
            PolicyRule(
                policy_name=policy_name,
                instance_key=instance_key,
                raw_path=raw_path,
                capabilities=caps,
            )
        )
    return parsed


@functools.lru_cache(maxsize=8192)
def _compile_vault_glob(pat: str) -> re.Pattern[str]:
    regex_parts: list[str] = ["^"]
    for ch in pat:
        if ch == "+":
            regex_parts.append(r"[^/]+")
        elif ch == "*":
            regex_parts.append(r".*")
        else:
            regex_parts.append(re.escape(ch))
    regex_parts.append("$")
    return re.compile("".join(regex_parts))


def vault_glob_matches(pattern: str, secret_path: str) -> bool:
    """Match a Vault path glob (supports '+' single-segment and '*' wildcard)."""
    pat = pattern.strip("/")
    target = secret_path.strip("/")
    if pat in {target, "*"}:
        return True
    return _compile_vault_glob(pat).match(target) is not None


def _policy_path_priority(pattern: str) -> tuple[int, int, int, int, int]:
    """Rank Vault policy path specificity per Vault ACL path-priority rules."""
    pat = pattern.strip("/")
    has_wildcard = "*" in pat or "+" in pat
    if not has_wildcard:
        return (1, len(pat), 1, 0, len(pat))
    first_wild = min(
        (i for i, ch in enumerate(pat) if ch in {"*", "+"}), default=len(pat)
    )
    no_trailing_star = 0 if pat.endswith("*") else 1
    neg_wild_weight = -(pat.count("*") * 2 + pat.count("+"))
    return (0, first_wild, no_trailing_star, neg_wild_weight, len(pat))


def policy_grants_write(
    rules: list[PolicyRule], secret_path: str, *, kv_version: str = "kv-v2"
) -> bool:
    """Evaluate write access using Vault path-priority rules and deny overrides."""
    target_api_path = _vault_api_path(secret_path, kv_version)
    matching: list[tuple[PolicyRule, str]] = []
    for r in rules:
        raw_pat = r.raw_path.strip("/")
        if raw_pat and vault_glob_matches(raw_pat, target_api_path):
            matching.append((r, raw_pat))
    if not matching:
        return False
    best_pattern = max(
        (pat for _, pat in matching),
        key=lambda pat: (_policy_path_priority(pat), pat),
    )
    winning = [r for r, pat in matching if pat == best_pattern]
    if any(r.is_deny for r in winning):
        return False
    return any(r.is_write for r in winning)


def _parse_json_field(value: Any) -> dict[str, Any]:
    if isinstance(value, dict):
        return value
    if isinstance(value, str) and value.strip():
        try:
            loaded = json.loads(value)
        except json.JSONDecodeError:
            return {}
        return loaded if isinstance(loaded, dict) else {}
    return {}


def derive_pickup_mode(
    annotations: Mapping[str, Any], declared_metadata: Mapping[str, Any]
) -> tuple[str, str]:
    """Derive consumer pickup mode from exact runtime annotations or declared metadata."""
    if annotations.get("qontract.recycle") == "true":
        return "qontract-recycle", "annotation:qontract.recycle"
    declared = declared_metadata.get("pickupMode")
    if declared:
        return str(declared), "declared-metadata"
    return "unknown", "unclassified"


def derive_producer(
    vault_path: str,
    er_match: Mapping[str, Any] | None,
    declared_metadata: Mapping[str, Any],
) -> tuple[str, str]:
    if er_match:
        return str(er_match["producer"]), "graphql-er-spec"
    parts = vault_path.strip("/").split("/")
    if "terraform-resources" in parts:
        return "terraform-resources", "path-convention"
    if "external-resources" in parts or "erv2" in parts:
        return "erv2", "path-convention"
    if "cluster-bots" in parts or "sa-tokens" in parts:
        return "cluster-bots", "path-convention"
    if "rhcs-certs" in parts or "certs" in parts:
        return "cert-manager", "path-convention"
    if declared := declared_metadata.get("producer"):
        return str(declared), "declared-metadata"
    return "unknown", "unclassified"


def derive_credential_type(
    consumers: Iterable[ConsumerRef],
    er_match: Mapping[str, Any] | None,
) -> tuple[str, str]:
    if er_match:
        provider_map = {
            "rds": "rds-password",
            "rds-proxy": "rds-password",
            "elasticache": "elasticache-auth",
            "msk": "msk-scram",
            "aws-iam-service-account": "aws-iam-key",
            "secrets-manager-service-account": "aws-iam-key",
        }
        er_provider = str(er_match.get("er_provider") or "")
        if er_provider in provider_map:
            return provider_map[er_provider], f"graphql-er-provider:{er_provider}"

    consumer_list = list(consumers)
    k8s_types = {c.k8s_secret_type for c in consumer_list if c.k8s_secret_type}
    if "kubernetes.io/tls" in k8s_types:
        return "tls-cert", "k8s-secret-type"
    if k8s_types & {"kubernetes.io/dockerconfigjson", "kubernetes.io/dockercfg"}:
        return "pull-secret", "k8s-secret-type"
    if "kubernetes.io/ssh-auth" in k8s_types:
        return "ssh-key", "k8s-secret-type"

    declared_types = sorted({
        str(c.declared_metadata["credentialType"])
        for c in consumer_list
        if c.declared_metadata.get("credentialType")
    })
    if len(declared_types) == 1:
        return declared_types[0], "declared-metadata"
    if len(declared_types) > 1:
        return ",".join(declared_types), "declared-metadata-conflict"

    return "unknown", "opaque-unclassified"


_P1_OUTER_CREDENTIAL_TYPES = frozenset({"aws-iam-key"})
_P2_INNER_CREDENTIAL_TYPES = frozenset({
    "rds-password",
    "elasticache-auth",
    "msk-scram",
    "pull-secret",
    "ssh-key",
})
_P3_LOW_CREDENTIAL_TYPES = frozenset({"tls-cert"})
_ROTATION_RING_CANONICAL: dict[str, str] = {
    "p1-outer": "P1-Outer",
    "p2-inner": "P2-Inner",
    "p3-low": "P3-Low",
}


def derive_rotation_path(
    owner_source: str,
    producer: str,
    machine_write_roles: Sequence[str],
) -> str:
    """Classify who can execute a rotation for a secret path."""
    if producer == "erv2":
        return "appsre-erv2"
    if producer == "terraform-resources":
        return "appsre-erv1"
    if producer in {"cluster-bots", "cert-manager"}:
        return "appsre-automation"
    if owner_source == "vault-rbac-write":
        return "self-service-vault-rbac"
    if machine_write_roles:
        return "appsre-automation"
    return "unassigned"


def derive_rotation_ring(
    credential_type: str,
    declared_metadata: Mapping[str, Any],
) -> str:
    """Derive incident rotation priority ring from declared metadata or credential type."""
    declared = str(declared_metadata.get("rotationRing") or "").strip()
    if declared:
        canonical = _ROTATION_RING_CANONICAL.get(declared.lower())
        if canonical:
            return canonical
        logging.warning(
            "Unrecognized declared rotationRing %r; falling back to credential type",
            declared,
        )
    if credential_type in _P1_OUTER_CREDENTIAL_TYPES:
        return "P1-Outer"
    if credential_type in _P2_INNER_CREDENTIAL_TYPES:
        return "P2-Inner"
    if credential_type in _P3_LOW_CREDENTIAL_TYPES:
        return "P3-Low"
    return "unclassified"


def _is_role_expired(
    expiration_date: str | None, *, role_name: str | None = None
) -> bool:
    if not expiration_date:
        return False
    try:
        return date_expired(expiration_date)
    except ValueError:
        logging.warning(
            "Role %s has unparseable expirationDate %r; treating as active",
            role_name or "<unknown>",
            expiration_date,
        )
        return False


def query_inventory_data(
    query_func: Callable[..., dict[str, Any]],
) -> VaultSecretInventoryQueryData:
    """Run the qenerate-typed Vault secret inventory GraphQL query."""
    return vault_secret_inventory_query(query_func=query_func)


def _er_vault_path(prefix: str, spec: ExternalResourceSpec) -> str:
    """Format the canonical Vault output path for an ExternalResourceSpec.

    Matches ``SecretsReconciler.secret_path`` (ERv2) and
    ``terraform_resources.py`` (ERv1, with ``prefix="terraform-resources"``).
    """
    return f"{prefix}/{spec.cluster_name}/{spec.namespace_name}/{spec.output_resource_name}"


def _extract_vault_role_policy_names(
    options: (
        VaultApproleOptionsV1
        | VaultRoleKubernetesOptionsV1
        | VaultRoleOidcOptionsV1
        | Any
    ),
) -> list[str]:
    if isinstance(options, VaultApproleOptionsV1):
        # Vault uses token_policies exclusively when set; legacy policies applies only as fallback.
        if options.token_policies:
            return [p.name for p in options.token_policies]
        return [p.name for p in options.policies]
    if isinstance(options, (VaultRoleKubernetesOptionsV1, VaultRoleOidcOptionsV1)):
        return [p.name for p in options.token_policies]
    return []


def get_configured_vault_server() -> str | None:
    """Return the normalized Vault server URL configured for reconcile's secret reader, if any."""
    vault_cfg = config.get_config().get("vault")
    if isinstance(vault_cfg, Mapping):
        server = vault_cfg.get("server")
        if isinstance(server, str) and server.strip():
            return normalize_vault_address(server)
    return None


def get_configured_vault_output_path() -> str | None:
    """Return the configured ERv1 Vault output path prefix from vault.output_path, if any."""
    vault_cfg = config.get_config().get("vault")
    if isinstance(vault_cfg, Mapping):
        output_path = vault_cfg.get("output_path")
        if isinstance(output_path, str):
            cleaned = output_path.strip().strip("/")
            if cleaned:
                return cleaned
    return None


def validate_scoped_consumer_vault(
    vault_instance: str | None,
    consumer_vault_instance: str | None,
) -> str | None:
    """Validate that a scoped Vault instance matches the configured consumer Vault server.

    Returns the normalized consumer Vault instance, or raises ValueError when
    ``vault_instance`` is set and the consumer server is unknown or mismatched.
    """
    norm_consumer = (
        normalize_vault_address(consumer_vault_instance)
        if consumer_vault_instance
        else None
    )
    if not vault_instance:
        return norm_consumer
    norm_target = normalize_vault_address(vault_instance)
    if not norm_consumer:
        raise ValueError(
            f"Scoped vault_instance ({vault_instance}) requires a configured vault.server "
            "to verify OpenShift vault-secret consumers belong to the same Vault instance."
        )
    if norm_target != norm_consumer:
        raise ValueError(
            f"Scoped vault_instance ({vault_instance}) does not match configured "
            f"vault.server ({consumer_vault_instance}); refusing to publish an empty "
            "or cross-instance inventory."
        )
    return norm_consumer


def validate_scoped_vault_output_path(
    vault_instance: str | None,
    vault_output_path: str | None,
) -> str | None:
    """Validate that a scoped Vault run provides an ERv1 vault output path prefix."""
    cleaned = (vault_output_path or "").strip("/")
    if vault_instance and not cleaned:
        raise ValueError(
            f"Scoped --vault-instance ({vault_instance}) requires --vault-output-path "
            "(or vault.output_path in config) for complete ERv1 owner attribution."
        )
    return cleaned or None


def build_inventory(
    gql_data: VaultSecretInventoryQueryData,
    *,
    vault_instance: str | None = None,
    consumer_vault_instance: str | None = None,
    erv1_vault_output_path: str | None = None,
) -> list[SecretRecord]:
    """Join GraphQL Vault RBAC, ER specs, and namespace consumers into SecretRecords."""
    target_inst = normalize_vault_address(vault_instance) if vault_instance else None
    consumer_inst = (
        normalize_vault_address(consumer_vault_instance)
        if consumer_vault_instance
        else None
    )
    erv1_prefix = (erv1_vault_output_path or "").strip("/")

    discovered_instances: set[str] = set()
    if target_inst is None:
        discovered_instances.update(
            normalize_instance_key(engine.instance)
            for engine in gql_data.vault_secret_engines or ()
        )
        discovered_instances.update(
            normalize_instance_key(pol.instance)
            for pol in gql_data.vault_policies or ()
        )
        discovered_instances.update(
            normalize_instance_key(vrole.instance)
            for vrole in gql_data.vault_roles or ()
        )
        for role in gql_data.roles or ():
            for perm in role.oidc_permissions or ():
                if isinstance(perm, OidcPermissionVaultV1):
                    discovered_instances.add(normalize_instance_key(perm.instance))
        if len(discovered_instances) > 1:
            joined = ", ".join(sorted(discovered_instances))
            raise ValueError(
                f"Multiple Vault instances found ({joined}); specify vault_instance "
                "explicitly to avoid cross-instance RBAC and mount-version attribution."
            )

    effective_inst = target_inst
    if effective_inst is None and len(discovered_instances) == 1:
        effective_inst = next(iter(discovered_instances))
    if (
        effective_inst is not None
        and consumer_inst is not None
        and effective_inst != consumer_inst
    ):
        raise ValueError(
            f"Vault instance ({effective_inst}) does not match configured consumer "
            f"Vault server ({consumer_inst}); refusing to build an empty or "
            "cross-instance inventory."
        )

    def _matches_instance(inst: _VaultInstanceLike | None) -> bool:
        if not target_inst:
            return True
        return normalize_instance_key(inst) == target_inst

    # 1. Index secret engines (mount -> kv version)
    mount_kv_version: dict[str, str] = {}
    for engine in gql_data.vault_secret_engines or ():
        if not _matches_instance(engine.instance):
            continue
        mount = engine.path.strip("/")
        if not mount:
            continue
        if engine.q_type == "kv":
            ver = (
                engine.options.version
                if isinstance(engine.options, VaultSecretEngineOptionsKVV1)
                else "1"
            )
            mount_kv_version[mount] = f"kv-v{ver}"
        else:
            mount_kv_version[mount] = engine.q_type or "unknown"

    # 2. Parse Vault policies scoped by (instance_key, policy_name)
    policy_rules: dict[tuple[str, str], list[PolicyRule]] = defaultdict(list)
    for pol in gql_data.vault_policies or ():
        if not _matches_instance(pol.instance):
            continue
        if not pol.name:
            continue
        inst_key = normalize_instance_key(pol.instance)
        policy_rules[inst_key, pol.name].extend(
            parse_vault_policy_hcl(pol.name, pol.rules, inst_key)
        )

    # 3. Map (instance_key, human Role_v1 name) -> attached policy names and track stale roles
    human_role_policies: dict[tuple[str, str], set[str]] = defaultdict(set)
    stale_human_roles: set[str] = set()
    for role in gql_data.roles or ():
        if not role.name:
            continue
        if not role.users or _is_role_expired(
            role.expiration_date, role_name=role.name
        ):
            stale_human_roles.add(role.name)
        for perm in role.oidc_permissions or ():
            if not isinstance(perm, OidcPermissionVaultV1):
                continue
            if not _matches_instance(perm.instance):
                continue
            inst_key = normalize_instance_key(perm.instance)
            for vp in perm.vault_policies:
                if vp.name:
                    human_role_policies[inst_key, role.name].add(vp.name)

    # 4. Map (instance_key, mount_path, machine role label) -> attached policy names
    machine_role_policies: dict[tuple[str, str], set[str]] = defaultdict(set)
    for vrole in gql_data.vault_roles or ():
        if not _matches_instance(vrole.instance):
            continue
        inst_key = normalize_instance_key(vrole.instance)
        vrtype = vrole.q_type or "unknown"
        mount_path = vrole.mount.path.strip("/")
        role_label = (
            f"{vrtype}:{mount_path}/{vrole.name}"
            if mount_path
            else f"{vrtype}:{vrole.name}"
        )
        for pname in _extract_vault_role_policy_names(vrole.options):
            if pname:
                machine_role_policies[inst_key, role_label].add(pname)

    # Pre-merge rules per unique (instance_key, policy_set) so effective cross-policy
    # capabilities (including deny overrides) are evaluated once per distinct policy set.
    policy_set_rules: dict[tuple[str, frozenset[str]], list[PolicyRule]] = {}
    human_role_policy_sets: list[tuple[str, tuple[str, frozenset[str]]]] = []
    for (inst_key, rname), pnames in human_role_policies.items():
        pset_key = (inst_key, frozenset(pnames))
        if pset_key not in policy_set_rules:
            merged: list[PolicyRule] = []
            for pname in sorted(pnames):
                merged.extend(policy_rules.get((inst_key, pname), ()))
            policy_set_rules[pset_key] = merged
        human_role_policy_sets.append((rname, pset_key))

    machine_role_policy_sets: list[tuple[str, tuple[str, frozenset[str]]]] = []
    for (inst_key, vrname), pnames in machine_role_policies.items():
        pset_key = (inst_key, frozenset(pnames))
        if pset_key not in policy_set_rules:
            merged = []
            for pname in sorted(pnames):
                merged.extend(policy_rules.get((inst_key, pname), ()))
            policy_set_rules[pset_key] = merged
        machine_role_policy_sets.append((vrname, pset_key))

    # 5. Index ERv1/ERv2 output paths via ExternalResourceSpec and collect vault-secret consumers
    er_vault_prefixes = [
        s.vault_secrets_path.strip("/")
        for s in (gql_data.external_resources_settings or ())
        if s.vault_secrets_path
    ]
    erv2_sync_enabled: set[tuple[str, str]] = {
        (m.provision_provider, m.provider)
        for m in (gql_data.external_resources_modules or ())
        if m.outputs_secret_sync
    }
    er_path_index: dict[str, dict[str, Any]] = {}
    consumers_by_path: dict[str, list[ConsumerRef]] = defaultdict(list)

    for ns in gql_data.namespaces or ():
        if ns.delete:
            continue
        ns_name = ns.name
        cluster_name = ns.cluster.name
        env_name = ns.environment.name
        service_phase = (
            ns.environment.service_phase or ""
        ).strip().lower() or "unknown"
        app_name = ns.app.name or "unknown"
        app_code = ns.app.app_code
        service_owners = tuple(
            sorted({
                f"{o.name} ({o.email})" if o.name and o.email else (o.name or o.email)
                for o in (ns.app.service_owners or ())
                if o.name or o.email
            })
        )
        escalation_policy = ns.app.escalation_policy.name or None

        if ns.managed_external_resources and ns.external_resources:
            ns_dict = ns.model_dump(by_alias=True)
            for spec in get_external_resource_specs(ns_dict):
                if "identifier" not in spec.resource:
                    continue
                er_info = {
                    "app": app_name,
                    "app_code": app_code,
                    "er_provider": spec.provider,
                }
                is_erv2_supported = spec.provision_provider == "cloudflare" or (
                    spec.provision_provider == "aws"
                    and spec.provider in _ERV2_SUPPORTED_AWS_PROVIDERS
                )
                if is_erv2_supported and spec.resource.get("managed_by_erv2"):
                    if (
                        not spec.resource.get("delete")
                        and (spec.provision_provider, spec.provider)
                        in erv2_sync_enabled
                    ):
                        for prefix in er_vault_prefixes:
                            er_path_index[_er_vault_path(prefix, spec)] = {
                                **er_info,
                                "producer": "erv2",
                            }
                elif (
                    erv1_prefix
                    and spec.provision_provider == "aws"
                    and not spec.resource.get("managed_by_erv2")
                ):
                    er_path_index[
                        _er_vault_path(f"{erv1_prefix}/terraform-resources", spec)
                    ] = {
                        **er_info,
                        "producer": "terraform-resources",
                    }

        def _append_consumer(
            res: Any,
            via_shared: str | None,
            *,
            c_cluster: str = cluster_name,
            c_ns: str = ns_name,
            c_app: str = app_name,
            c_app_code: str | None = app_code,
            c_env: str | None = env_name,
            c_service_phase: str = service_phase,
            c_service_owners: tuple[str, ...] = service_owners,
            c_escalation_policy: str | None = escalation_policy,
        ) -> None:
            if not isinstance(
                res,
                (
                    NamespaceOpenshiftResourceVaultSecretV1,
                    SharedResourcesV1_NamespaceOpenshiftResourceV1_NamespaceOpenshiftResourceVaultSecretV1,
                ),
            ):
                return
            vpath = res.path.strip("/")
            if not vpath:
                return
            annotations = _parse_json_field(res.annotations)
            raw_meta = getattr(res, "metadata", None)
            declared_meta = dict(raw_meta) if isinstance(raw_meta, Mapping) else {}
            pickup_mode, pickup_src = derive_pickup_mode(annotations, declared_meta)
            consumers_by_path[vpath].append(
                ConsumerRef(
                    cluster=c_cluster,
                    namespace=c_ns,
                    app=c_app,
                    app_code=c_app_code,
                    environment=c_env,
                    k8s_secret_name=res.name,
                    k8s_secret_type=res.q_type,
                    version=res.version,
                    via_shared_resource=via_shared,
                    pickup_mode=pickup_mode,
                    pickup_mode_source=pickup_src,
                    declared_metadata=declared_meta,
                    service_phase=c_service_phase,
                    service_owners=c_service_owners,
                    escalation_policy=c_escalation_policy,
                )
            )

        for res in ns.openshift_resources or ():
            _append_consumer(res, None)

        for sr in ns.shared_resources or ():
            sr_name = sr.name or sr.path or "shared-resource"
            for sr_res in sr.openshift_resources:
                _append_consumer(sr_res, sr_name)

    # 6. Resolve each unique Vault secret path
    records: list[SecretRecord] = []
    for vpath in sorted(consumers_by_path):
        consumers = consumers_by_path[vpath]
        mount = vpath.split("/", 1)[0]
        kv_version = mount_kv_version.get(mount, "unknown")

        er_match = er_path_index.get(vpath)

        human_writers: set[str] = set()
        machine_writers: set[str] = set()
        pset_write_cache: dict[tuple[str, frozenset[str]], bool] = {
            pset_key: policy_grants_write(rules, vpath, kv_version=kv_version)
            for pset_key, rules in policy_set_rules.items()
        }
        for rname, pset_key in human_role_policy_sets:
            if pset_write_cache[pset_key]:
                human_writers.add(rname)
        for vrname, pset_key in machine_role_policy_sets:
            if pset_write_cache[pset_key]:
                machine_writers.add(vrname)

        owner_app_code: str | None = None
        consumer_apps = sorted({c.app for c in consumers})
        direct_consumer_apps = sorted({
            c.app for c in consumers if not c.via_shared_resource
        })

        if er_match:
            owners: tuple[str, ...] = (str(er_match["app"]),)
            owner_source = "graphql-er-spec"
            owner_app_code = er_match.get("app_code")
        elif human_writers:
            owners = tuple(sorted(human_writers))
            owner_source = "vault-rbac-write"
        elif len(direct_consumer_apps) == 1:
            owners = (direct_consumer_apps[0],)
            owner_source = "inferred-single-consumer"
            owner_app_code = next(
                (c.app_code for c in consumers if c.app == direct_consumer_apps[0]),
                None,
            )
        else:
            owners = ("unowned",)
            owner_source = "unowned"

        merged_declared: dict[str, Any] = {}
        for c in consumers:
            merged_declared.update({
                k: v for k, v in c.declared_metadata.items() if v is not None
            })

        producer, producer_source = derive_producer(vpath, er_match, merged_declared)
        cred_type, cred_type_source = derive_credential_type(consumers, er_match)
        exposure = str(merged_declared.get("rotationRing") or "unknown")
        sorted_human_writers = tuple(sorted(human_writers))
        sorted_machine_writers = tuple(sorted(machine_writers))
        stale_writers = tuple(r for r in sorted_human_writers if r in stale_human_roles)
        rotation_path = derive_rotation_path(
            owner_source, producer, sorted_machine_writers
        )
        rotation_ring = derive_rotation_ring(cred_type, merged_declared)
        is_shared = len(consumer_apps) > 1 or any(
            c.via_shared_resource is not None for c in consumers
        )
        is_opaque_unclassified = cred_type == "unknown"

        gaps: list[str] = []
        if owner_source in {"unowned", "inferred-single-consumer"}:
            gaps.append("no-vault-write-rbac-owner")
        elif (
            owner_source == "vault-rbac-write"
            and sorted_human_writers
            and len(stale_writers) == len(sorted_human_writers)
        ):
            gaps.append("no-active-vault-write-users")
        if is_opaque_unclassified:
            gaps.append("opaque-unclassified-credential-type")
        if producer == "unknown":
            gaps.append("unknown-producer")
        if any(c.pickup_mode == "unknown" for c in consumers):
            gaps.append("unknown-consumer-pickup-mode")
        if kv_version == "kv-v1":
            gaps.append("kv-v1-no-custom-metadata")

        records.append(
            SecretRecord(
                vault_path=vpath,
                mount=mount,
                kv_version=kv_version,
                owners=owners,
                owner_source=owner_source,
                owner_app_code=owner_app_code,
                write_rbac_roles=sorted_human_writers,
                machine_write_roles=sorted_machine_writers,
                producer=producer,
                producer_source=producer_source,
                credential_type=cred_type,
                credential_type_source=cred_type_source,
                exposure=exposure,
                consumers=tuple(consumers),
                is_shared_secret=is_shared,
                is_opaque_unclassified=is_opaque_unclassified,
                gaps=tuple(gaps),
                stale_write_rbac_roles=stale_writers,
                rotation_path=rotation_path,
                rotation_ring=rotation_ring,
            )
        )

    return records


def filter_inventory(
    records: Iterable[SecretRecord],
    *,
    app: str | None = None,
    mount: str | None = None,
    only_gaps: bool = False,
) -> list[SecretRecord]:
    filtered = list(records)
    if app:
        filtered = [
            r
            for r in filtered
            if app in r.owners or any(c.app == app for c in r.consumers)
        ]
    if mount:
        target_mount = mount.strip("/")
        filtered = [r for r in filtered if r.mount == target_mount]
    if only_gaps:
        filtered = [r for r in filtered if r.gaps]
    return filtered


def compute_metric_buckets(
    records: Iterable[SecretRecord],
) -> Counter[SecretInventoryMetricBucket]:
    """Aggregate secrets into bounded-cardinality Prometheus buckets."""
    counts: Counter[SecretInventoryMetricBucket] = Counter()
    for r in records:
        bucket = SecretInventoryMetricBucket(
            mount=r.mount,
            kv_version=r.kv_version,
            owner_source=r.owner_source,
            classified="false" if r.is_opaque_unclassified else "true",
            shared="true" if r.is_shared_secret else "false",
        )
        counts[bucket] += 1
    return counts


def _summarize_list(items: list[str], max_items: int | None) -> str:
    if max_items is None or len(items) <= max_items:
        return ", ".join(items)
    shown = ", ".join(items[:max_items])
    return f"{shown} (+{len(items) - max_items} more)"


def to_cli_rows(
    records: Iterable[SecretRecord], *, max_consumers: int | None = 3
) -> list[dict[str, str]]:
    """Format inventory records as flat dicts for qontract-cli print_output."""
    rows: list[dict[str, str]] = []
    for r in records:
        consumer_apps = sorted({c.app for c in r.consumers})
        pickup_modes = sorted({c.pickup_mode for c in r.consumers})
        rows.append({
            "vault_path": r.vault_path,
            "kv_version": r.kv_version,
            "env_scope": r.env_scope,
            "rotation_ring": r.rotation_ring,
            "rotation_path": r.rotation_path,
            "rotation_readiness": r.rotation_readiness,
            "owners": _summarize_list(list(r.owners), max_consumers),
            "owner_source": r.owner_source,
            "producer": r.producer,
            "credential_type": r.credential_type,
            "consumer_app_count": str(len(consumer_apps)),
            "cluster_count": str(len(r.clusters)),
            "consumer_apps": _summarize_list(consumer_apps, max_consumers),
            "pickup_modes": ", ".join(pickup_modes),
            "gaps": ", ".join(r.gaps) if r.gaps else "none",
        })
    return rows


CLI_COLUMNS = [
    "vault_path",
    "kv_version",
    "env_scope",
    "rotation_ring",
    "rotation_path",
    "rotation_readiness",
    "owners",
    "owner_source",
    "producer",
    "credential_type",
    "consumer_app_count",
    "cluster_count",
    "consumer_apps",
    "pickup_modes",
    "gaps",
]


def _escape_md_cell(value: Any) -> str:
    return str(value).replace("|", r"\|")


def _render_markdown_table(
    headers: Sequence[str],
    rows: Sequence[Sequence[Any]],
    *,
    colalign: Sequence[str] | None = None,
) -> str:
    escaped_rows = [[_escape_md_cell(cell) for cell in row] for row in rows]
    return tabulate(
        escaped_rows,
        headers=headers,
        tablefmt="github",
        colalign=colalign,
    )


def _render_json_table(
    fields: Sequence[tuple[str, str]],
    items: Sequence[Mapping[str, Any]],
    *,
    filterable: bool = False,
) -> str:
    """Render a GitLab Flavored Markdown interactive json:table block."""
    payload: dict[str, Any] = {
        "fields": [
            {"key": key, "label": label, "sortable": True} for key, label in fields
        ],
        "items": list(items),
    }
    if filterable:
        payload["filter"] = True
    return f"```json:table\n{json.dumps(payload, indent=2)}\n```"


_REPORT_LEGEND = textwrap.dedent("""
    ## How to Read This Report

    - **What this covers:** Every OpenShift `vault-secret` reference in `app-interface` for this Vault instance, rolled up by environment, rotation path, Vault mount, and owning service (no secret values are ever read).
    - **Interactive tables:** Click any column header to sort; use the search bar above larger tables to filter by App, AppCode, Service Owner, Vault Mount, Rotation Path, or Vault Path.
    - **Where to focus first during a rotation:** Start with `P1-Outer` and `prod-only` / `prod+non-prod` secrets, check **Rotation Path** (`self-service-vault-rbac` vs. `appsre-erv1` / `appsre-erv2`), watch **MR-Pinned** secrets (these require an `app-interface` MR to pick up a new Vault version), and coordinate **Top Shared Secrets** before invalidating old credentials.

    <details>
    <summary><strong>Column &amp; Term Legend (click to expand)</strong></summary>

    ### Key Columns

    | Column | Plain-English Meaning |
    | --- | --- |
    | **Paths** / **Prod Paths** | Number of distinct Vault secret paths (and how many are used in `prod`). |
    | **Total Refs** | Total OpenShift `vault-secret` mounts across all namespaces and clusters (one Vault path can be mounted many times). |
    | **Clusters** / **Consuming Apps** | Blast radius: how many OpenShift clusters and services consume the secret(s). |
    | **App** / **AppCode** | Service name and corporate AppCode in `app-interface`. |
    | **Service Owner(s)** / **Escalation Policy** | Accountable people and on-call/escalation policy for the consuming service. |
    | **Owner(s)** | Team role(s) with Vault write access or the owning External Resources app. |
    | **Env Scope** | Whether a secret is used only in prod, shared across prod + non-prod, or non-prod only. |
    | **Ring** | Incident rotation priority ring (external high-impact keys first, non-auth certs last). |
    | **Rotation Path** | Who can execute a rotation (tenant self-service vs. AppSRE ERv1/ERv2/automation). |
    | **Readiness** | Whether a Vault rotation syncs automatically or needs an `app-interface` MR and/or manual pod restart. |
    | **MR-Pinned** | KV v2 secrets with at least one consumer pinned to a fixed Vault `version:` (`> 0`); these will NOT pick up a rotation until an `app-interface` MR bumps the version (KV v1 mounts and `version: 0` always read latest). |
    | **Auto-Recycle** | Secrets where every consumer has `qontract.recycle: "true"` so pods automatically restart when the secret updates. |
    | **Shared** | Secrets consumed by more than one app or via `sharedResources` (higher coordination risk). |
    | **ERv1** / **ERv2** | External Resources managed via legacy `terraform-resources` (ERv1) vs. External Resources v2 (ERv2), which use different rotation procedures. |
    | **KV** / **KV v1** | Vault secrets engine version (`kv-v2` supports versioning and custom metadata; legacy `kv-v1` does not). |
    | **Opaque** / **Opaque (%)** | Secrets whose credential type could not be automatically determined (e.g., API key vs. DB password vs. internal token). |
    | **Unknown Pickup** | Secrets where at least one consumer lacks `qontract.recycle` or declared pickup metadata, so restart impact is unclear. |
    | **Producer** | System that creates/writes the secret (`terraform-resources`, `erv2`, `cluster-bots`, `cert-manager`, or `unknown`). |
    | **Cred Type** | Derived credential category (`aws-iam-key`, `rds-password`, `elasticache-auth`, `msk-scram`, `tls-cert`, `pull-secret`, `ssh-key`, or `unknown`). |
    | **Gaps** | Metadata, ownership, or readiness gaps to remediate before the next rotation or Vault migration. |

    ### Environment Scopes (`Env Scope`)

    | Value | Meaning |
    | --- | --- |
    | `prod-only` | Consumed exclusively in production (`servicePhase=prod`). |
    | `prod+non-prod` | **Cross-environment risk:** same Vault path is shared by both production and stage/dev. Rotating for non-prod can impact production. |
    | `non-prod` | Consumed only in stage, integration, dev, or ephemeral environments. |
    | `unknown` | Environment does not declare a `servicePhase` in `app-interface`. |

    ### Rotation Priority Rings (`Ring`)

    | Value | Meaning |
    | --- | --- |
    | `P1-Outer` | High-priority external authentication credentials (currently derived from `aws-iam-key`). |
    | `P2-Inner` | Internal platform, database, and delivery credentials (`rds-password`, `elasticache-auth`, `msk-scram`, `pull-secret`, `ssh-key`). |
    | `P3-Low` | Lower-priority / typically out-of-scope credentials for auth-only rotations (e.g., non-authentication `tls-cert`). |
    | `unclassified` | Opaque secret whose credential type and priority ring are not yet classified. |

    ### Rotation Paths & Readiness

    | Value | Meaning |
    | --- | --- |
    | `self-service-vault-rbac` | Owning team has Vault write RBAC and can rotate the secret directly in Vault. |
    | `appsre-erv1` | Provisioned by legacy External Resources v1 (`terraform-resources`); requires ERv1 rotation workflow (`deleteKeys` / AppSRE). |
    | `appsre-erv2` | Provisioned by External Resources v2 (`erv2`); requires ERv2 rotation workflow (ERv1 `deleteKeys` does not apply). |
    | `appsre-automation` | Managed by platform automation (`cluster-bots`, `cert-manager`, or machine Vault roles). |
    | `unassigned` | No human Vault write role or automation producer found; likely requires AppSRE triage. |
    | `auto-sync+recycle` | Unpinned in `app-interface` and all consumers auto-recycle pods (lowest-toil rotation). |
    | `auto-sync (manual restart)` | Unpinned in `app-interface`, but one or more consumers may need a manual pod restart. |
    | `mixed-pin+recycle` | Some consumers are unpinned (auto-sync immediately) while others pin `version:` (lag behind until an `app-interface` MR bumps them); all consumers auto-recycle. |
    | `mixed-pin (manual restart)` | Some consumers auto-sync while others pin `version:` (MR-dependent), and one or more consumers may need a manual pod restart. |
    | `mr-pinned+recycle` | All consumers pin `version:` and require an `app-interface` MR to bump it, then pods auto-recycle. |
    | `mr-pinned (manual restart)` | All consumers pin `version:` (MR-dependent; blocked during GitLab maintenance) and require manual pod restart verification. |
    | `unknown-mount-version` | Vault mount is not configured in `vault_secret_engines` for this instance, so KV v1 vs. KV v2 pinning behavior cannot be determined offline. |

    ### Ownership Sources, KV Versions & Gap Flags

    | Value | Meaning |
    | --- | --- |
    | `vault-rbac-write` | Owner derived from non-expired human roles with Vault write permissions on the path. |
    | `graphql-er-spec` | Owner derived from the `externalResources` definition in `app-interface` (ERv1/ERv2). |
    | `inferred-single-consumer` | No Vault write RBAC found; inferred because only one app consumes the secret. |
    | `unowned` | No Vault write RBAC and multiple (or shared) consumers - owner must be assigned. |
    | `kv-v2` / `kv-v1` | `kv-v2` supports version history and co-located `custom_metadata` (HCP Vault ready); `kv-v1` is legacy and lacks both. |
    | `opaque-unclassified-credential-type` | Secret is Kubernetes `Opaque` with no derivable credential type. |
    | `kv-v1-no-custom-metadata` | Secret lives on a legacy KV v1 mount. |
    | `unknown-producer` | No known automation producer writes this path (likely manually managed). |
    | `unknown-consumer-pickup-mode` | At least one consumer lacks `qontract.recycle` or declared pickup metadata. |
    | `no-vault-write-rbac-owner` | No human Vault write RBAC policy covers this path. |
    | `no-active-vault-write-users` | Every human Vault write role for this path has 0 users or an expired `expirationDate` (nobody on the team can rotate it without AppSRE). |

    </details>
""").strip()


def _render_report_legend() -> str:
    """Render a plain-English guide and collapsible column/term legend for management."""
    return _REPORT_LEGEND


def render_markdown_report(
    records: list[SecretRecord], *, vault_instance: str | None = None
) -> str:
    """Render a deterministic Markdown inventory report suitable for internal output repos."""
    total_paths = len(records)
    total_refs = sum(len(r.consumers) for r in records)
    all_clusters = {c.cluster for r in records for c in r.consumers if c.cluster}
    prod_only_count = sum(1 for r in records if r.env_scope == "prod-only")
    prod_and_non_prod_count = sum(1 for r in records if r.env_scope == "prod+non-prod")
    non_prod_only_count = sum(1 for r in records if r.env_scope == "non-prod")
    shared_count = sum(1 for r in records if r.is_shared_secret)
    pinned_count = sum(1 for r in records if r.has_pinned_consumers)
    auto_recycle_count = sum(1 for r in records if r.has_all_auto_recycle)
    erv1_count = sum(1 for r in records if r.rotation_path == "appsre-erv1")
    erv2_count = sum(1 for r in records if r.rotation_path == "appsre-erv2")
    no_active_writers_count = sum(
        1 for r in records if "no-active-vault-write-users" in r.gaps
    )
    opaque_count = sum(1 for r in records if r.is_opaque_unclassified)
    kv2_count = sum(1 for r in records if r.kv_version == "kv-v2")
    kv1_count = sum(1 for r in records if r.kv_version == "kv-v1")

    owner_sources = Counter(r.owner_source for r in records)
    mount_counts = Counter(r.mount for r in records)

    def _pct(part: int, whole: int) -> str:
        return f"{(part / whole * 100):.1f}%" if whole else "0.0%"

    def _pct_num(part: int, whole: int) -> float:
        return round(part / whole * 100, 1) if whole else 0.0

    scope_label = vault_instance or "all configured Vault instances"
    coverage_table = _render_markdown_table(
        ["Metric", "Count", "Share"],
        [
            ["Unique Vault paths", total_paths, _pct(total_paths, total_paths)],
            ["Total consumer references", total_refs, "-"],
            ["Distinct clusters affected", len(all_clusters), "-"],
            [
                "Production-only secrets (`servicePhase=prod`)",
                prod_only_count,
                _pct(prod_only_count, total_paths),
            ],
            [
                "Shared across prod and non-prod (`prod+non-prod`)",
                prod_and_non_prod_count,
                _pct(prod_and_non_prod_count, total_paths),
            ],
            [
                "Non-production only secrets (`stage`/`dev`)",
                non_prod_only_count,
                _pct(non_prod_only_count, total_paths),
            ],
            [
                "Shared secrets (`sharedResources` or >1 app)",
                shared_count,
                _pct(shared_count, total_paths),
            ],
            [
                "Version-pinned secrets (need `app-interface` MR)",
                pinned_count,
                _pct(pinned_count, total_paths),
            ],
            [
                "Auto-recycle ready (`qontract.recycle` on all refs)",
                auto_recycle_count,
                _pct(auto_recycle_count, total_paths),
            ],
            [
                "ERv1 managed (`terraform-resources`)",
                erv1_count,
                _pct(erv1_count, total_paths),
            ],
            [
                "ERv2 managed (`external-resources`)",
                erv2_count,
                _pct(erv2_count, total_paths),
            ],
            [
                "No active Vault writers (empty/expired roles)",
                no_active_writers_count,
                _pct(no_active_writers_count, total_paths),
            ],
            [
                "KV v2 ready (`custom_metadata` supported)",
                kv2_count,
                _pct(kv2_count, total_paths),
            ],
            [
                "KV v1 legacy (no `custom_metadata`)",
                kv1_count,
                _pct(kv1_count, total_paths),
            ],
            [
                "Unclassified `Opaque` credential type",
                opaque_count,
                _pct(opaque_count, total_paths),
            ],
        ],
        colalign=("left", "right", "right"),
    )

    by_rotation_path: dict[str, list[SecretRecord]] = defaultdict(list)
    for r in records:
        by_rotation_path[r.rotation_path].append(r)

    rotation_path_items: list[dict[str, Any]] = []
    for rpath in (
        "self-service-vault-rbac",
        "appsre-erv1",
        "appsre-erv2",
        "appsre-automation",
        "unassigned",
    ):
        rp_records = by_rotation_path.get(rpath)
        if not rp_records:
            continue
        rp_cnt = len(rp_records)
        rotation_path_items.append({
            "rotation_path": rpath,
            "paths": rp_cnt,
            "share_pct": _pct_num(rp_cnt, total_paths),
            "prod_paths": sum(
                1 for r in rp_records if r.env_scope in {"prod-only", "prod+non-prod"}
            ),
            "mr_pinned": sum(1 for r in rp_records if r.has_pinned_consumers),
            "auto_recycle": sum(1 for r in rp_records if r.has_all_auto_recycle),
            "p1_outer": sum(1 for r in rp_records if r.rotation_ring == "P1-Outer"),
            "p2_inner": sum(1 for r in rp_records if r.rotation_ring == "P2-Inner"),
            "unclassified": sum(
                1 for r in rp_records if r.rotation_ring == "unclassified"
            ),
        })
    rotation_path_table = _render_json_table(
        [
            ("rotation_path", "Rotation Path"),
            ("paths", "Paths"),
            ("share_pct", "Share (%)"),
            ("prod_paths", "Prod Paths"),
            ("mr_pinned", "MR-Pinned"),
            ("auto_recycle", "Auto-Recycle"),
            ("p1_outer", "P1-Outer"),
            ("p2_inner", "P2-Inner"),
            ("unclassified", "Unclassified"),
        ],
        rotation_path_items,
    )

    by_env_scope: dict[str, list[SecretRecord]] = defaultdict(list)
    for r in records:
        by_env_scope[r.env_scope].append(r)

    env_scope_items: list[dict[str, Any]] = []
    for env_scope in ("prod-only", "prod+non-prod", "non-prod", "unknown"):
        es_records = by_env_scope.get(env_scope)
        if not es_records:
            continue
        es_cnt = len(es_records)
        es_clusters = len({
            c.cluster for r in es_records for c in r.consumers if c.cluster
        })
        es_apps = len({c.app for r in es_records for c in r.consumers if c.app})
        es_kv1 = sum(1 for r in es_records if r.kv_version == "kv-v1")
        es_opaque = sum(1 for r in es_records if r.is_opaque_unclassified)
        es_unknown_pickup = sum(
            1 for r in es_records if "unknown-consumer-pickup-mode" in r.gaps
        )
        env_scope_items.append({
            "env_scope": env_scope,
            "paths": es_cnt,
            "share_pct": _pct_num(es_cnt, total_paths),
            "clusters": es_clusters,
            "apps": es_apps,
            "kv1": es_kv1,
            "opaque": es_opaque,
            "opaque_pct": _pct_num(es_opaque, es_cnt),
            "unknown_pickup": es_unknown_pickup,
        })
    env_scope_table = _render_json_table(
        [
            ("env_scope", "Env Scope"),
            ("paths", "Paths"),
            ("share_pct", "Share (%)"),
            ("clusters", "Clusters"),
            ("apps", "Apps"),
            ("kv1", "KV v1"),
            ("opaque", "Opaque"),
            ("opaque_pct", "Opaque (%)"),
            ("unknown_pickup", "Unknown Pickup"),
        ],
        env_scope_items,
    )

    ownership_table = _render_json_table(
        [
            ("owner_source", "Owner Source"),
            ("paths", "Paths"),
            ("share_pct", "Share (%)"),
        ],
        [
            {
                "owner_source": source,
                "paths": count,
                "share_pct": _pct_num(count, total_paths),
            }
            for source, count in sorted(owner_sources.items())
        ],
    )

    by_mount: dict[str, list[SecretRecord]] = defaultdict(list)
    for r in records:
        by_mount[r.mount].append(r)

    mount_items: list[dict[str, Any]] = []
    for mount, cnt in sorted(mount_counts.items(), key=lambda x: (-x[1], x[0])):
        ms = by_mount[mount]
        kv = ms[0].kv_version
        rbac_cnt = sum(1 for r in ms if r.owner_source == "vault-rbac-write")
        er_cnt = sum(1 for r in ms if r.owner_source == "graphql-er-spec")
        op_cnt = sum(1 for r in ms if r.is_opaque_unclassified)
        mount_items.append({
            "mount": mount,
            "kv_version": kv,
            "paths": cnt,
            "vault_rbac": rbac_cnt,
            "er_spec": er_cnt,
            "opaque": op_cnt,
            "opaque_pct": _pct_num(op_cnt, cnt),
        })
    mount_table = _render_json_table(
        [
            ("mount", "Mount"),
            ("kv_version", "KV"),
            ("paths", "Paths"),
            ("vault_rbac", "Vault RBAC"),
            ("er_spec", "ER Spec"),
            ("opaque", "Opaque"),
            ("opaque_pct", "Opaque (%)"),
        ],
        mount_items,
        filterable=True,
    )

    app_codes: dict[str, set[str]] = defaultdict(set)
    app_service_owners: dict[str, set[str]] = defaultdict(set)
    app_escalation_policies: dict[str, set[str]] = defaultdict(set)
    app_paths: dict[str, set[str]] = defaultdict(set)
    app_prod_paths: dict[str, set[str]] = defaultdict(set)
    app_clusters: dict[str, set[str]] = defaultdict(set)
    app_shared_paths: dict[str, set[str]] = defaultdict(set)
    app_pinned_paths: dict[str, set[str]] = defaultdict(set)
    app_auto_recycle_paths: dict[str, set[str]] = defaultdict(set)
    app_erv1_paths: dict[str, set[str]] = defaultdict(set)
    app_erv2_paths: dict[str, set[str]] = defaultdict(set)
    app_kv1_paths: dict[str, set[str]] = defaultdict(set)
    app_opaque_paths: dict[str, set[str]] = defaultdict(set)

    for r in records:
        for c in r.consumers:
            app_paths[c.app].add(r.vault_path)
            if c.app_code:
                app_codes[c.app].add(c.app_code)
            app_service_owners[c.app].update(c.service_owners)
            if c.escalation_policy:
                app_escalation_policies[c.app].add(c.escalation_policy)
            if c.service_phase == "prod":
                app_prod_paths[c.app].add(r.vault_path)
            if c.cluster:
                app_clusters[c.app].add(c.cluster)
            if r.is_shared_secret:
                app_shared_paths[c.app].add(r.vault_path)
            if r.has_pinned_consumers:
                app_pinned_paths[c.app].add(r.vault_path)
            if r.has_all_auto_recycle:
                app_auto_recycle_paths[c.app].add(r.vault_path)
            if r.rotation_path == "appsre-erv1":
                app_erv1_paths[c.app].add(r.vault_path)
            if r.rotation_path == "appsre-erv2":
                app_erv2_paths[c.app].add(r.vault_path)
            if r.kv_version == "kv-v1":
                app_kv1_paths[c.app].add(r.vault_path)
            if r.is_opaque_unclassified:
                app_opaque_paths[c.app].add(r.vault_path)

    service_items: list[dict[str, Any]] = []
    for app in sorted(
        app_paths,
        key=lambda a: (-len(app_prod_paths[a]), -len(app_paths[a]), a),
    ):
        a_total = len(app_paths[app])
        a_opaque = len(app_opaque_paths[app])
        service_items.append({
            "app": app,
            "app_code": ", ".join(sorted(app_codes[app])) if app_codes[app] else "-",
            "service_owners": (
                ", ".join(sorted(app_service_owners[app]))
                if app_service_owners[app]
                else "-"
            ),
            "escalation_policy": (
                ", ".join(sorted(app_escalation_policies[app]))
                if app_escalation_policies[app]
                else "-"
            ),
            "paths": a_total,
            "prod_paths": len(app_prod_paths[app]),
            "clusters": len(app_clusters[app]),
            "shared": len(app_shared_paths[app]),
            "mr_pinned": len(app_pinned_paths[app]),
            "auto_recycle": len(app_auto_recycle_paths[app]),
            "erv1": len(app_erv1_paths[app]),
            "erv2": len(app_erv2_paths[app]),
            "kv1": len(app_kv1_paths[app]),
            "opaque": a_opaque,
            "opaque_pct": _pct_num(a_opaque, a_total),
        })
    service_table = _render_json_table(
        [
            ("app", "App"),
            ("app_code", "AppCode"),
            ("service_owners", "Service Owner(s)"),
            ("escalation_policy", "Escalation Policy"),
            ("paths", "Paths"),
            ("prod_paths", "Prod Paths"),
            ("clusters", "Clusters"),
            ("shared", "Shared"),
            ("mr_pinned", "MR-Pinned"),
            ("auto_recycle", "Auto-Recycle"),
            ("erv1", "ERv1"),
            ("erv2", "ERv2"),
            ("kv1", "KV v1"),
            ("opaque", "Opaque"),
            ("opaque_pct", "Opaque (%)"),
        ],
        service_items,
        filterable=True,
    )

    sections = [
        "# Vault Secret Inventory Report",
        "",
        "> **Internal use only:** This report catalogs Vault secret paths, owners, and consumers (zero secret values). Publish only to access-controlled internal repositories.",
        "",
        f"**Vault Instance Scope:** `{scope_label}`",
        "",
        "## Coverage Summary",
        "",
        coverage_table,
        "",
        _render_report_legend(),
        "",
        "## Coverage by Environment Scope",
        "",
        env_scope_table,
        "",
        "## Coverage by Rotation Path",
        "",
        rotation_path_table,
        "",
        "## Ownership Derivation",
        "",
        ownership_table,
        "",
        "## Coverage by Vault Mount",
        "",
        mount_table,
        "",
        "## Service / AppCode Scorecard",
        "",
        service_table,
    ]

    multi_app_shared = sorted(
        (
            (r, len({c.app for c in r.consumers}))
            for r in records
            if len({c.app for c in r.consumers}) > 1
        ),
        key=lambda item: (
            -item[1],
            -len(item[0].clusters),
            -len(item[0].consumers),
            item[0].vault_path,
        ),
    )[:20]
    if multi_app_shared:
        shared_table = _render_json_table(
            [
                ("vault_path", "Vault Path"),
                ("kv_version", "KV"),
                ("env_scope", "Env Scope"),
                ("rotation_ring", "Ring"),
                ("rotation_path", "Rotation Path"),
                ("rotation_readiness", "Readiness"),
                ("owners", "Owner(s)"),
                ("consuming_apps", "Consuming Apps"),
                ("clusters", "Clusters"),
                ("total_refs", "Total Refs"),
                ("credential_type", "Cred Type"),
            ],
            [
                {
                    "vault_path": r.vault_path,
                    "kv_version": r.kv_version,
                    "env_scope": r.env_scope,
                    "rotation_ring": r.rotation_ring,
                    "rotation_path": r.rotation_path,
                    "rotation_readiness": r.rotation_readiness,
                    "owners": ", ".join(r.owners),
                    "consuming_apps": app_count,
                    "clusters": len(r.clusters),
                    "total_refs": len(r.consumers),
                    "credential_type": r.credential_type,
                }
                for r, app_count in multi_app_shared
            ],
            filterable=True,
        )
        sections.extend([
            "",
            "## Top Shared Secrets (Blast Radius)",
            "",
            shared_table,
        ])

    paths_table = _render_json_table(
        [
            ("vault_path", "Vault Path"),
            ("kv_version", "KV"),
            ("env_scope", "Env Scope"),
            ("rotation_ring", "Ring"),
            ("rotation_path", "Rotation Path"),
            ("rotation_readiness", "Readiness"),
            ("owners", "Owner(s)"),
            ("owner_source", "Owner Source"),
            ("producer", "Producer"),
            ("credential_type", "Cred Type"),
            ("consuming_apps", "Consuming Apps"),
            ("clusters", "Clusters"),
            ("gaps", "Gaps"),
        ],
        [
            {
                "vault_path": r.vault_path,
                "kv_version": r.kv_version,
                "env_scope": r.env_scope,
                "rotation_ring": r.rotation_ring,
                "rotation_path": r.rotation_path,
                "rotation_readiness": r.rotation_readiness,
                "owners": ", ".join(r.owners),
                "owner_source": r.owner_source,
                "producer": r.producer,
                "credential_type": r.credential_type,
                "consuming_apps": len({c.app for c in r.consumers}),
                "clusters": len(r.clusters),
                "gaps": ", ".join(r.gaps) if r.gaps else "none",
            }
            for r in records
        ],
        filterable=True,
    )
    sections.extend([
        "",
        "## Secret Paths",
        "",
        paths_table,
    ])

    return "\n".join(sections) + "\n"
