"""Read-only Vault secret inventory using qontract-server GraphQL and Vault RBAC.

Derives secret ownership from Vault RBAC write policies and External Resource
specs, derives consumer pickup modes per consumer, and identifies metadata gaps
without ever reading Vault secret values (/data/*).
"""

from __future__ import annotations

import dataclasses
import functools
import json
import re
from collections import Counter, defaultdict
from typing import TYPE_CHECKING, Any

if TYPE_CHECKING:
    from collections.abc import Callable, Iterable, Mapping

WRITE_CAPABILITIES = frozenset({"create", "update", "patch", "delete"})
DEFAULT_ADMIN_ROLE_RE = re.compile(
    r"(^app[-_]?sre$|^app[-_]?sre[-_]?(emeritus|vault|admin)$|vault[-_]?admin|app[-_]?sre[-_]?vault[-_]?admin|root|qontract[-_]?reconcile|vault[-_]?manager)",
    re.IGNORECASE,
)

_HCL_BLOCK_COMMENT_RE = re.compile(r"/\*.*?\*/", re.DOTALL)
_HCL_LINE_COMMENT_RE = re.compile(r"(?m)(?:#|//).*$")
_HCL_PATH_BLOCK_RE = re.compile(r'path\s+"([^"]+)"\s*\{([^}]*)\}', re.DOTALL)
_HCL_CAPABILITIES_RE = re.compile(r"capabilities\s*=\s*\[([^\]]*)\]", re.DOTALL)
_HCL_QUOTED_STR_RE = re.compile(r'"([^"]+)"')


def build_inventory_query(
    *, include_namespace: bool = True, include_metadata: bool = True
) -> str:
    """Build the GraphQL query for Vault RBAC, ER specs, and namespace consumers."""
    ns_field = "\n      namespace" if include_namespace else ""
    meta_block = (
        """
        metadata {
          owner
          rotationRing
          credentialType
          producer
          pickupMode
        }"""
        if include_metadata
        else ""
    )
    return f"""
{{
  vault_secret_engines: vault_secret_engines_v1 {{
    _path
    type
    description
    instance {{
      address{ns_field}
    }}
    options {{
      ... on VaultSecretEngineOptionsKV_v1 {{
        version
      }}
    }}
  }}
  vault_policies: vault_policies_v1 {{
    name
    rules
    instance {{
      address{ns_field}
    }}
  }}
  vault_roles: vault_roles_v1 {{
    name
    type
    instance {{
      address{ns_field}
    }}
    options {{
      ... on VaultApproleOptions_v1 {{
        policies {{
          name
        }}
        token_policies {{
          name
        }}
      }}
      ... on VaultRoleKubernetesOptions_v1 {{
        bound_service_account_names
        bound_service_account_namespaces
        token_policies {{
          name
        }}
      }}
      ... on VaultRoleOidcOptions_v1 {{
        token_policies {{
          name
        }}
      }}
    }}
  }}
  roles: roles_v1 {{
    name
    description
    expirationDate
    oidc_permissions {{
      name
      service
      ... on OidcPermissionVault_v1 {{
        instance {{
          address{ns_field}
        }}
        vault_policies {{
          name
        }}
      }}
    }}
    users {{
      org_username
    }}
  }}
  external_resources_settings: external_resources_settings_v1 {{
    vault_secrets_path
  }}
  namespaces: namespaces_v1 {{
    name
    path
    delete
    cluster {{
      name
    }}
    environment {{
      name
    }}
    app {{
      name
      appCode
      serviceOwners {{
        name
        email
      }}
      escalationPolicy {{
        name
      }}
    }}
    openshiftResources {{
      provider
      ... on NamespaceOpenshiftResourceVaultSecret_v1 {{
        path
        version
        name
        type
        annotations
        labels{meta_block}
      }}
    }}
    sharedResources {{
      name
      path
      openshiftResources {{
        provider
        ... on NamespaceOpenshiftResourceVaultSecret_v1 {{
          path
          version
          name
          type
          annotations
          labels{meta_block}
        }}
      }}
    }}
    externalResources {{
      provider
      ... on NamespaceTerraformProviderResourceAWS_v1 {{
        provisioner {{
          name
        }}
        resources {{
          provider
          identifier
          output_resource_name
        }}
      }}
    }}
  }}
}}
"""


@dataclasses.dataclass(frozen=True)
class PolicyRule:
    policy_name: str
    instance_key: str
    raw_path: str
    logical_pattern: str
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


@dataclasses.dataclass(frozen=True)
class SecretRecord:
    vault_path: str
    mount: str
    kv_version: str
    owners: tuple[str, ...]
    owner_source: str
    owner_app_code: str | None
    write_rbac_roles: tuple[str, ...]
    superuser_write_rbac_roles: tuple[str, ...]
    admin_write_rbac_roles: tuple[str, ...]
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


@dataclasses.dataclass(frozen=True)
class SecretInventoryMetricBucket:
    mount: str
    kv_version: str
    owner_source: str
    classified: str
    shared: str


def normalize_instance_key(instance: Mapping[str, Any] | None) -> str:
    if not instance:
        return "default"
    addr = str(instance.get("address") or "").rstrip("/")
    ns = str(instance.get("namespace") or "").strip("/")
    return f"{addr}/{ns}" if ns else addr


def normalize_kv_policy_path(raw_path: str, *, kv_version: str = "kv-v2") -> str:
    """Normalize Vault KV v2 API prefixes (data/, metadata/) to logical paths.

    For KV v1 mounts, literal `data` and `metadata` segments are preserved.
    """
    cleaned = raw_path.strip().lstrip("/")
    if kv_version == "kv-v1":
        return cleaned
    parts = cleaned.split("/")
    if len(parts) >= 2 and parts[1] in {"data", "metadata"}:
        return "/".join([parts[0], *parts[2:]])
    return cleaned


def _effective_policy_pattern(rule: PolicyRule, kv_version: str) -> str | None:
    """Return the logical matching pattern for a rule given the target mount's KV version.

    For KV v2 mounts, `<mount>/metadata/*` rules do not grant secret data writes
    and return None; `<mount>/data/*` rules normalize to `<mount>/*`.
    For KV v1 mounts, all path segments (including literal `data`/`metadata`) are preserved.
    """
    cleaned = rule.raw_path.strip().lstrip("/")
    if kv_version == "kv-v1":
        return cleaned
    parts = cleaned.split("/")
    if len(parts) >= 2 and parts[1] == "metadata":
        return None
    if len(parts) >= 2 and parts[1] == "data":
        return "/".join([parts[0], *parts[2:]])
    return cleaned


def parse_vault_policy_hcl(
    policy_name: str, rules_hcl: str, instance_key: str = "default"
) -> list[PolicyRule]:
    """Parse Vault HCL policy rules into PolicyRule entries."""
    no_comments = _HCL_BLOCK_COMMENT_RE.sub("", rules_hcl or "")
    no_comments = _HCL_LINE_COMMENT_RE.sub("", no_comments)

    parsed: list[PolicyRule] = []
    for match in _HCL_PATH_BLOCK_RE.finditer(no_comments):
        raw_path = match.group(1)
        body = match.group(2)
        cap_match = _HCL_CAPABILITIES_RE.search(body)
        if not cap_match:
            continue
        caps = frozenset(
            c.strip().lower() for c in _HCL_QUOTED_STR_RE.findall(cap_match.group(1))
        )
        parsed.append(
            PolicyRule(
                policy_name=policy_name,
                instance_key=instance_key,
                raw_path=raw_path,
                logical_pattern=normalize_kv_policy_path(raw_path),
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
    matching: list[tuple[PolicyRule, str]] = []
    for r in rules:
        eff_pat = _effective_policy_pattern(r, kv_version)
        if eff_pat is not None and vault_glob_matches(eff_pat, secret_path):
            matching.append((r, eff_pat))
    if not matching:
        return False
    best_priority = max(_policy_path_priority(pat) for _, pat in matching)
    winning = [r for r, pat in matching if _policy_path_priority(pat) == best_priority]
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


def query_inventory_data(
    query_func: Callable[[str], dict[str, Any]],
) -> dict[str, Any]:
    """Run the inventory GraphQL query with compatibility fallback for older schemas."""
    for inc_ns, inc_meta in ((True, True), (False, False)):
        query = build_inventory_query(
            include_namespace=inc_ns, include_metadata=inc_meta
        )
        try:
            return query_func(query)
        except Exception as exc:
            if inc_ns and "Cannot query field" in str(exc):
                continue
            raise
    raise RuntimeError("Failed to query Vault secret inventory data")


def build_inventory(
    gql_data: Mapping[str, Any],
    *,
    vault_instance: str | None = None,
    admin_role_pattern: re.Pattern[str] = DEFAULT_ADMIN_ROLE_RE,
    superuser_role_pattern: re.Pattern[str] | None = None,
) -> list[SecretRecord]:
    """Join GraphQL Vault RBAC, ER specs, and namespace consumers into SecretRecords."""
    target_inst = vault_instance.rstrip("/") if vault_instance else None

    if target_inst is None:
        discovered_instances: set[str] = set()
        for item in (
            *(gql_data.get("vault_secret_engines") or []),
            *(gql_data.get("vault_policies") or []),
            *(gql_data.get("vault_roles") or []),
        ):
            if item.get("instance"):
                discovered_instances.add(normalize_instance_key(item.get("instance")))
        for role in gql_data.get("roles") or []:
            for perm in role.get("oidc_permissions") or []:
                if perm.get("service") == "vault" and perm.get("instance"):
                    discovered_instances.add(
                        normalize_instance_key(perm.get("instance"))
                    )
        if len(discovered_instances) > 1:
            joined = ", ".join(sorted(discovered_instances))
            raise ValueError(
                f"Multiple Vault instances found ({joined}); specify vault_instance "
                "explicitly to avoid cross-instance RBAC and mount-version attribution."
            )

    def _matches_instance(inst: Mapping[str, Any] | None) -> bool:
        if not target_inst:
            return True
        return normalize_instance_key(inst) == target_inst

    # 1. Index secret engines (mount -> kv version)
    mount_kv_version: dict[str, str] = {}
    for engine in gql_data.get("vault_secret_engines") or []:
        if not _matches_instance(engine.get("instance")):
            continue
        mount = str(engine.get("_path") or "").strip("/")
        if not mount:
            continue
        if engine.get("type") == "kv":
            ver = (engine.get("options") or {}).get("version") or "1"
            mount_kv_version[mount] = f"kv-v{ver}"
        else:
            mount_kv_version[mount] = str(engine.get("type") or "unknown")

    # 2. Parse Vault policies scoped by (instance_key, policy_name)
    policy_rules: dict[tuple[str, str], list[PolicyRule]] = defaultdict(list)
    for pol in gql_data.get("vault_policies") or []:
        if not _matches_instance(pol.get("instance")):
            continue
        pname = pol.get("name")
        if not pname:
            continue
        inst_key = normalize_instance_key(pol.get("instance"))
        policy_rules[inst_key, pname].extend(
            parse_vault_policy_hcl(pname, pol.get("rules") or "", inst_key)
        )

    # 3. Map (instance_key, human Role_v1 name) -> attached policy names
    human_role_policies: dict[tuple[str, str], set[str]] = defaultdict(set)
    for role in gql_data.get("roles") or []:
        rname = role.get("name")
        if not rname:
            continue
        for perm in role.get("oidc_permissions") or []:
            if perm.get("service") != "vault":
                continue
            if not _matches_instance(perm.get("instance")):
                continue
            inst_key = normalize_instance_key(perm.get("instance"))
            for vp in perm.get("vault_policies") or []:
                if vp and vp.get("name"):
                    human_role_policies[inst_key, rname].add(vp["name"])

    # 4. Map (instance_key, machine VaultRole_v1 name) -> attached policy names
    machine_role_policies: dict[tuple[str, str], set[str]] = defaultdict(set)
    for vrole in gql_data.get("vault_roles") or []:
        if not _matches_instance(vrole.get("instance")):
            continue
        inst_key = normalize_instance_key(vrole.get("instance"))
        vrname = vrole.get("name")
        vrtype = vrole.get("type") or "unknown"
        opts = vrole.get("options") or {}
        attached = list(opts.get("token_policies") or []) + list(
            opts.get("policies") or []
        )
        for vp in attached:
            if vp and vp.get("name"):
                machine_role_policies[inst_key, f"{vrtype}:{vrname}"].add(vp["name"])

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

    # 5. Index ERv1/ERv2 output paths and collect all vault-secret consumers
    er_vault_prefixes = [
        str(s.get("vault_secrets_path") or "").strip("/")
        for s in (gql_data.get("external_resources_settings") or [])
        if s.get("vault_secrets_path")
    ]
    er_path_index: dict[str, dict[str, Any]] = {}
    consumers_by_path: dict[str, list[ConsumerRef]] = defaultdict(list)

    for ns in gql_data.get("namespaces") or []:
        if ns.get("delete"):
            continue
        ns_name = str(ns.get("name") or "")
        cluster_name = str((ns.get("cluster") or {}).get("name") or "")
        env_name = (ns.get("environment") or {}).get("name")
        app = ns.get("app") or {}
        app_name = str(app.get("name") or "unknown")
        app_code = app.get("appCode")

        for er_group in ns.get("externalResources") or []:
            for res in er_group.get("resources") or []:
                res_provider = str(res.get("provider") or "")
                identifier = str(res.get("identifier") or "")
                out_name = str(
                    res.get("output_resource_name")
                    or f"{identifier}-{res_provider.replace('_', '-')}"
                )
                er_info = {
                    "app": app_name,
                    "app_code": app_code,
                    "er_provider": res_provider,
                    "producer": "terraform-resources",
                }
                er_path_index[
                    f"terraform-resources/{cluster_name}/{ns_name}/{out_name}"
                ] = er_info
                for prefix in er_vault_prefixes:
                    er_path_index[f"{prefix}/{cluster_name}/{ns_name}/{out_name}"] = {
                        **er_info,
                        "producer": "erv2",
                    }

        def _append_consumer(
            res: Mapping[str, Any],
            via_shared: str | None,
            *,
            c_cluster: str = cluster_name,
            c_ns: str = ns_name,
            c_app: str = app_name,
            c_app_code: str | None = app_code,
            c_env: str | None = env_name,
        ) -> None:
            if res.get("provider") != "vault-secret":
                return
            vpath = str(res.get("path") or "").strip("/")
            if not vpath:
                return
            annotations = _parse_json_field(res.get("annotations"))
            declared_meta = dict(res.get("metadata") or {})
            pickup_mode, pickup_src = derive_pickup_mode(annotations, declared_meta)
            consumers_by_path[vpath].append(
                ConsumerRef(
                    cluster=c_cluster,
                    namespace=c_ns,
                    app=c_app,
                    app_code=c_app_code,
                    environment=c_env,
                    k8s_secret_name=res.get("name"),
                    k8s_secret_type=res.get("type"),
                    version=res.get("version"),
                    via_shared_resource=via_shared,
                    pickup_mode=pickup_mode,
                    pickup_mode_source=pickup_src,
                    declared_metadata=declared_meta,
                )
            )

        for res in ns.get("openshiftResources") or []:
            _append_consumer(res, None)

        for sr in ns.get("sharedResources") or []:
            sr_name = str(sr.get("name") or sr.get("path") or "shared-resource")
            for res in sr.get("openshiftResources") or []:
                _append_consumer(res, sr_name)

    # 6. Resolve each unique Vault secret path
    records: list[SecretRecord] = []
    for vpath in sorted(consumers_by_path):
        consumers = consumers_by_path[vpath]
        mount = vpath.split("/", 1)[0]
        kv_version = mount_kv_version.get(mount, "unknown")

        er_match = er_path_index.get(vpath)
        if er_match is None:
            idx = vpath.find("terraform-resources/")
            if idx != -1:
                er_match = er_path_index.get(vpath[idx:])

        human_writers: set[str] = set()
        superuser_writers: set[str] = set()
        admin_writers: set[str] = set()
        machine_writers: set[str] = set()
        pset_write_cache: dict[tuple[str, frozenset[str]], bool] = {
            pset_key: policy_grants_write(rules, vpath, kv_version=kv_version)
            for pset_key, rules in policy_set_rules.items()
        }
        for rname, pset_key in human_role_policy_sets:
            if not pset_write_cache[pset_key]:
                continue
            if admin_role_pattern.search(rname):
                admin_writers.add(rname)
            elif superuser_role_pattern and superuser_role_pattern.search(rname):
                superuser_writers.add(rname)
            else:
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
        elif superuser_writers:
            owners = tuple(sorted(superuser_writers))
            owner_source = "vault-rbac-superuser-only"
        elif admin_writers:
            owners = tuple(sorted(admin_writers))
            owner_source = "vault-rbac-admin-only"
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
        is_shared = len(consumer_apps) > 1 or any(
            c.via_shared_resource is not None for c in consumers
        )
        is_opaque_unclassified = cred_type == "unknown"

        gaps: list[str] = []
        if owner_source in {"unowned", "inferred-single-consumer"}:
            gaps.append("no-vault-write-rbac-owner")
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
                write_rbac_roles=tuple(sorted(human_writers)),
                superuser_write_rbac_roles=tuple(sorted(superuser_writers)),
                admin_write_rbac_roles=tuple(sorted(admin_writers)),
                machine_write_roles=tuple(sorted(machine_writers)),
                producer=producer,
                producer_source=producer_source,
                credential_type=cred_type,
                credential_type_source=cred_type_source,
                exposure=exposure,
                consumers=tuple(consumers),
                is_shared_secret=is_shared,
                is_opaque_unclassified=is_opaque_unclassified,
                gaps=tuple(gaps),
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
            "owners": _summarize_list(list(r.owners), max_consumers),
            "owner_source": r.owner_source,
            "producer": r.producer,
            "credential_type": r.credential_type,
            "consumer_app_count": str(len(consumer_apps)),
            "consumer_apps": _summarize_list(consumer_apps, max_consumers),
            "pickup_modes": ", ".join(pickup_modes),
            "gaps": ", ".join(r.gaps) if r.gaps else "none",
        })
    return rows


CLI_COLUMNS = [
    "vault_path",
    "kv_version",
    "owners",
    "owner_source",
    "producer",
    "credential_type",
    "consumer_app_count",
    "consumer_apps",
    "pickup_modes",
    "gaps",
]


def render_markdown_report(
    records: list[SecretRecord], *, vault_instance: str | None = None
) -> str:
    """Render a deterministic Markdown inventory report suitable for internal output repos."""
    total_paths = len(records)
    total_refs = sum(len(r.consumers) for r in records)
    shared_count = sum(1 for r in records if r.is_shared_secret)
    opaque_count = sum(1 for r in records if r.is_opaque_unclassified)
    kv2_count = sum(1 for r in records if r.kv_version == "kv-v2")
    kv1_count = sum(1 for r in records if r.kv_version == "kv-v1")

    owner_sources = Counter(r.owner_source for r in records)
    mount_counts = Counter(r.mount for r in records)

    def _pct(part: int, whole: int) -> str:
        return f"{(part / whole * 100):.1f}%" if whole else "0.0%"

    scope_label = vault_instance or "all configured Vault instances"
    lines = [
        "# Vault Secret Inventory Report",
        "",
        "> **Internal use only:** This report catalogs Vault secret paths, owners, and consumers (zero secret values). Publish only to access-controlled internal repositories.",
        "",
        f"**Vault Instance Scope:** `{scope_label}`",
        "",
        "## Coverage Summary",
        "",
        "| Metric | Count | Share |",
        "| :--- | ---: | ---: |",
        f"| Unique Vault paths | {total_paths} | 100.0% |",
        f"| Total consumer references | {total_refs} | - |",
        f"| Shared secrets (`sharedResources` or >1 app) | {shared_count} | {_pct(shared_count, total_paths)} |",
        f"| KV v2 ready (`custom_metadata` supported) | {kv2_count} | {_pct(kv2_count, total_paths)} |",
        f"| KV v1 legacy (no `custom_metadata`) | {kv1_count} | {_pct(kv1_count, total_paths)} |",
        f"| Unclassified `Opaque` credential type | {opaque_count} | {_pct(opaque_count, total_paths)} |",
        "",
        "## Ownership Derivation",
        "",
        "| Owner Source | Paths | Share |",
        "| :--- | ---: | ---: |",
    ]
    for source, count in sorted(owner_sources.items()):
        lines.append(f"| `{source}` | {count} | {_pct(count, total_paths)} |")

    lines.extend([
        "",
        "## Coverage by Vault Mount",
        "",
        "| Mount | KV | Paths | Tenant RBAC | Admin-Only | ER Spec | Opaque |",
        "| :--- | :---: | ---: | ---: | ---: | ---: | ---: |",
    ])
    by_mount: dict[str, list[SecretRecord]] = defaultdict(list)
    for r in records:
        by_mount[r.mount].append(r)

    for mount, cnt in sorted(mount_counts.items(), key=lambda x: (-x[1], x[0])):
        ms = by_mount[mount]
        kv = ms[0].kv_version
        t_rbac = sum(
            1
            for r in ms
            if r.owner_source in {"vault-rbac-write", "vault-rbac-superuser-only"}
        )
        a_rbac = sum(1 for r in ms if r.owner_source == "vault-rbac-admin-only")
        er_cnt = sum(1 for r in ms if r.owner_source == "graphql-er-spec")
        op_cnt = sum(1 for r in ms if r.is_opaque_unclassified)
        lines.append(
            f"| `{mount}` | {kv} | {cnt} | {t_rbac} | {a_rbac} | {er_cnt} | {op_cnt} ({_pct(op_cnt, cnt)}) |"
        )

    multi_app_shared = sorted(
        (
            (r, len({c.app for c in r.consumers}))
            for r in records
            if len({c.app for c in r.consumers}) > 1
        ),
        key=lambda item: (-item[1], -len(item[0].consumers), item[0].vault_path),
    )[:20]
    if multi_app_shared:
        lines.extend([
            "",
            "## Top Shared Secrets (Blast Radius)",
            "",
            "| Vault Path | KV | Owner(s) | Consuming Apps | Total Refs | Cred Type |",
            "| :--- | :---: | :--- | ---: | ---: | :--- |",
        ])
        for r, app_count in multi_app_shared:
            lines.append(
                f"| `{r.vault_path}` | {r.kv_version} | {', '.join(r.owners)} "
                f"| {app_count} | {len(r.consumers)} | `{r.credential_type}` |"
            )

    lines.extend([
        "",
        "## Secret Paths",
        "",
        "| Vault Path | KV | Owner(s) | Owner Source | Producer | Cred Type | Consuming Apps | Gaps |",
        "| :--- | :---: | :--- | :--- | :--- | :--- | ---: | :--- |",
    ])
    for r in records:
        owners_str = ", ".join(r.owners)
        app_count = len({c.app for c in r.consumers})
        gaps_str = ", ".join(r.gaps) if r.gaps else "none"
        lines.append(
            f"| `{r.vault_path}` | {r.kv_version} | {owners_str} | `{r.owner_source}` "
            f"| `{r.producer}` | `{r.credential_type}` | {app_count} | {gaps_str} |"
        )

    return "\n".join(lines) + "\n"
