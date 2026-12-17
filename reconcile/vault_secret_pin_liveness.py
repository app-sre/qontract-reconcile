"""Vault secret pin-liveness diff with per-app digest notifications.

APPSRE-15826, items 2 (metric/alerting backstop) and 4 (scheduled
pin-liveness diff). This integration periodically diffs every
app-interface-referenced vault secret path and pinned version against
vault, and notifies the team owning the affected app about the misses.

It covers references that no reconcile loop currently touches, e.g.
secrets only consumed via External Secrets Operator, which are invisible
to the openshift-vault-secrets integration itself.

Notification design:

* one digest message per app, posted to this integration's Slack channel
  (configured on the slack workspace integration in app-interface) and
  mentioning the app's escalation-policy Slack usergroups, with the
  service owners listed as a fallback
* hysteresis via the S3-backed integration state: a digest is only sent
  when the app's miss set is new or changed, or as a re-reminder after
  a configurable interval. Unchanged miss sets stay silent in between
* flood protection: at most ``--max-notifications`` app digests per run,
  overflow apps are consolidated into a single summary message and get
  priority for an individual digest on the next run; each digest lists
  at most ``--max-secrets-per-message`` secrets
* notifications are only recorded as sent after Slack confirmed delivery
  (``wait=True``), so a failed send is retried on the next run

Vault paths this integration can not read (permission denied) fail the
run after the notifications are sent: an unreadable path is
indistinguishable from a deleted one, and silently skipping it would
defeat the purpose of the liveness diff.
"""

from __future__ import annotations

import logging
from dataclasses import dataclass
from datetime import datetime, timedelta
from enum import StrEnum
from hashlib import sha256
from typing import TYPE_CHECKING, Any

from prometheus_client import Gauge
from sretoolbox.utils import threaded

from reconcile.gql_definitions.vault_secret_pin_liveness.namespaces import (
    NamespaceOpenshiftResourceRouteV1,
    NamespaceOpenshiftResourceVaultSecretV1,
    NamespaceV1,
    query,
)
from reconcile.slack_base import SlackApi, slackapi_from_queries
from reconcile.typed_queries.app_interface_vault_settings import (
    get_app_interface_vault_settings,
)
from reconcile.utils import gql
from reconcile.utils.datetime_util import (
    from_utc_iso_format,
    to_utc_seconds_iso_format,
    utc_now,
)
from reconcile.utils.defer import defer
from reconcile.utils.metrics import pushgateway_registry
from reconcile.utils.semver_helper import make_semver
from reconcile.utils.state import init_state
from reconcile.utils.vault import (
    SecretAccessForbiddenError,
    SecretNotFoundError,
    SecretVersionNotFoundError,
    VaultClient,
)

if TYPE_CHECKING:
    from collections.abc import Callable, Iterable, Mapping
    from typing import Protocol

    from reconcile.utils.gql import GqlApi

    class IntegrationState(Protocol):
        """The state surface this integration relies on.

        Satisfied structurally by reconcile.utils.state.State, which is
        what init_state() returns at runtime.
        """

        def get(self, key: str, *args: Any) -> Any: ...

        def add(
            self,
            key: str,
            value: Any,
            metadata: Mapping[str, str] | None = None,
            force: bool = False,
        ) -> None: ...

        def exists(self, key: str) -> bool: ...

        def rm(self, key: str) -> None: ...

        def cleanup(self) -> None: ...


QONTRACT_INTEGRATION = "vault-secret-pin-liveness"
QONTRACT_INTEGRATION_VERSION = make_semver(0, 1, 0)

# gauges are registered on the pushgateway registry that run_integration
# pushes after every run. the `integration` label keeps other
# integrations' pushes from exporting samples for these metric families
# (a labeled gauge only exposes samples once its labels were set).
refs_checked_gauge = Gauge(
    name="qontract_reconcile_vault_secret_liveness_refs_checked",
    documentation="Number of vault secret references checked in the last pin-liveness run",
    labelnames=["integration"],
    registry=pushgateway_registry,
)
refs_missing_gauge = Gauge(
    name="qontract_reconcile_vault_secret_liveness_refs_missing",
    documentation="Number of vault secret references missing in vault in the last pin-liveness run",
    labelnames=["integration"],
    registry=pushgateway_registry,
)

DEFAULT_REMIND_AFTER_DAYS = 7
DEFAULT_MAX_NOTIFICATIONS = 25
DEFAULT_MAX_SECRETS_PER_MESSAGE = 15

INTEGRATION_NAME_LABEL = QONTRACT_INTEGRATION


class RefStatus(StrEnum):
    ALIVE = "alive"
    MISSING = "missing"
    INVALID = "invalid"  # referenced without a pinned version
    FORBIDDEN = "forbidden"  # not readable with the integration's token


@dataclass(frozen=True)
class SecretRef:
    path: str
    version: int | None


@dataclass(frozen=True)
class RefLocation:
    cluster: str
    namespace: str
    app_name: str


@dataclass(frozen=True)
class MissingSecret:
    ref: SecretRef
    location: RefLocation
    status: RefStatus

    @property
    def reason(self) -> str:
        if self.status == RefStatus.INVALID:
            return "referenced without a pinned version"
        return "not found in vault"


@dataclass
class AppDigest:
    app_name: str
    usergroup_handles: list[str]
    owner_emails: list[str]
    missing: list[MissingSecret]


def get_namespaces(gql_api: GqlApi | None = None) -> list[NamespaceV1]:
    api = gql_api or gql.get_api()
    data = query(query_func=api.query)
    return [ns for ns in (data.namespaces or []) if not ns.delete]


def extract_secret_refs(
    namespaces: Iterable[NamespaceV1],
) -> dict[SecretRef, list[RefLocation]]:
    """Collect all referenced (path, version) pins and where they are used."""
    refs: dict[SecretRef, list[RefLocation]] = {}
    for ns in namespaces:
        if ns.delete:
            continue
        location = RefLocation(
            cluster=ns.cluster.name,
            namespace=ns.name,
            app_name=ns.app.name,
        )
        for resource in ns.openshift_resources or []:
            if resource.provider == "vault-secret" and isinstance(
                resource, NamespaceOpenshiftResourceVaultSecretV1
            ):
                ref = SecretRef(path=resource.path, version=resource.version)
                refs.setdefault(ref, []).append(location)
            elif resource.provider == "route" and isinstance(
                resource, NamespaceOpenshiftResourceRouteV1
            ):
                if resource.vault_tls_secret_path:
                    ref = SecretRef(
                        path=resource.vault_tls_secret_path,
                        version=resource.vault_tls_secret_version,
                    )
                    refs.setdefault(ref, []).append(location)
    return refs


def check_ref(ref: SecretRef, vault_client: VaultClient) -> RefStatus:
    """Check whether a referenced secret version is available in vault.

    Unpinned references are invalid without a vault read: the vault
    client reads the latest version for a missing version pin, which
    would hide the missing pin behind a passing check.
    """
    if ref.version is None:
        return RefStatus.INVALID
    try:
        vault_client.read_all({"path": ref.path, "version": ref.version})
    except SecretVersionNotFoundError, SecretNotFoundError:
        return RefStatus.MISSING
    except SecretAccessForbiddenError:
        return RefStatus.FORBIDDEN
    return RefStatus.ALIVE


def _fingerprint(missing: list[MissingSecret]) -> str:
    """Stable fingerprint of an app's miss set, used for hysteresis."""
    lines = sorted(
        f"{m.location.cluster}/{m.location.namespace}/{m.ref.path}/{m.ref.version}"
        for m in missing
    )
    return sha256("\n".join(lines).encode()).hexdigest()


def _should_notify(
    state_value: Mapping[str, Any] | None,
    fingerprint: str,
    now: datetime,
    remind_after: timedelta,
) -> bool:
    """Decide whether a digest needs to be sent for this miss set.

    Notify on the first occurrence, on every change of the miss set and
    as a re-reminder once the miss set stayed unchanged for
    ``remind_after``. Unchanged miss sets stay silent in between.

    Apps that only ever landed in an overflow summary are not subject
    to the remind-after hysteresis: they never got their individual
    digest, so that digest is owed on the next run, unchanged miss set
    or not.
    """
    if state_value is None:
        return True
    if not _was_individually_notified(state_value):
        return True
    if state_value.get("fingerprint") != fingerprint:
        return True
    try:
        notified_at = from_utc_iso_format(str(state_value["notified_at"]))
    except KeyError, ValueError:
        # unreadable state: notify again rather than stay silent
        return True
    return now - notified_at >= remind_after


def _was_individually_notified(state_value: Mapping[str, Any]) -> bool:
    """Whether the recorded state represents a delivered individual digest.

    State written before this distinction exists has no
    ``individually_notified`` key: treat it as notified.
    """
    return str(state_value.get("individually_notified", "true")).lower() == "true"


def _state_key(app_name: str) -> str:
    # '/' is not a valid character for state keys
    return f"liveness/{app_name.replace('/', '_')}"


def _state_value(
    fingerprint: str, now: datetime, individually_notified: bool
) -> dict[str, str]:
    return {
        "fingerprint": fingerprint,
        "notified_at": to_utc_seconds_iso_format(now),
        "individually_notified": "true" if individually_notified else "false",
    }


def build_app_digests(
    refs: Mapping[SecretRef, list[RefLocation]],
    statuses: Mapping[SecretRef, RefStatus],
) -> list[AppDigest]:
    """Group all misses by owning app."""
    apps: dict[str, AppDigest] = {}
    for ref, status in statuses.items():
        if status in {RefStatus.ALIVE, RefStatus.FORBIDDEN}:
            continue
        for location in refs[ref]:
            digest = apps.get(location.app_name)
            if digest is None:
                digest = AppDigest(
                    app_name=location.app_name,
                    usergroup_handles=[],
                    owner_emails=[],
                    missing=[],
                )
                apps[location.app_name] = digest
            digest.missing.append(
                MissingSecret(ref=ref, location=location, status=status)
            )
    return list(apps.values())


def _find_app(namespaces: Iterable[NamespaceV1], app_name: str) -> NamespaceV1 | None:
    for ns in namespaces:
        if ns.app.name == app_name:
            return ns
    return None


def enrich_digest_with_owners(
    digests: Iterable[AppDigest], namespaces: Iterable[NamespaceV1]
) -> None:
    """Resolve Slack usergroup handles and owner emails for each digest.

    Handles come from the app's escalation policy, emails from its
    service owners. Digests without either are still sent - they land in
    the integration's channel without a mention, for AppSRE to relay.
    """
    for digest in digests:
        ns = _find_app(namespaces, digest.app_name)
        if ns is None:
            continue
        digest.owner_emails = [owner.email for owner in ns.app.service_owners or []]
        digest.usergroup_handles = [
            group.handle
            for group in (ns.app.escalation_policy.channels.slack_user_group or [])
        ]


def digest_message(digest: AppDigest, max_secrets: int) -> str:
    app = digest.app_name
    mention = " ".join(f"@{handle}" for handle in digest.usergroup_handles)
    lines = [
        f"{mention} vault secrets referenced by app `{app}` are unavailable:"
        if mention
        else f"vault secrets referenced by app `{app}` are unavailable:"
    ]
    lines.extend(
        f"- `{missing.ref.path}` (version {missing.ref.version}) "
        f"is {missing.reason}, referenced in "
        f"`{missing.location.cluster}/{missing.location.namespace}`"
        for missing in digest.missing[:max_secrets]
    )
    if len(digest.missing) > max_secrets:
        lines.append(
            f"- ... and {len(digest.missing) - max_secrets} more (see integration logs)"
        )
    lines.append(
        "The deployed Secrets are left unchanged. "
        "Please restore the secret in vault or update the reference in app-interface."
    )
    if digest.owner_emails:
        lines.append(f"Owners: {', '.join(digest.owner_emails)}")
    return "\n".join(lines)


def resolved_message(app_name: str) -> str:
    return (
        f"All vault secrets previously reported missing for app `{app_name}` "
        "are available again."
    )


def overflow_message(overflow: list[tuple[str, int]]) -> str:
    lines = [
        (
            "More apps have missing vault secrets than the per-run "
            "notification limit. They are not mentioned individually this run:"
        )
    ]
    for app_name, count in overflow:
        lines.append(f"- `{app_name}`: {count} missing secret(s)")
    lines.append(
        "These apps are prioritized for an individual digest on the next "
        "run, even if their missing-secrets set is unchanged."
    )
    return "\n".join(lines)


def notify_apps(
    digests: list[AppDigest],
    state: IntegrationState | None,
    slack: SlackApi | None,
    now: datetime,
    remind_after: timedelta,
    max_notifications: int,
    max_secrets_per_message: int,
) -> None:
    """Send digest notifications with hysteresis and flood protection.

    Apps that only ever received an overflow summary are served first,
    so the notification limit queues apps instead of permanently
    shadowing the alphabetically unlucky ones.
    """
    # (queue position, app name) - previously overflowed apps sort
    # before apps that were never notified or already have a digest
    entries: list[tuple[int, AppDigest, Mapping[str, Any] | None]] = []
    for digest in digests:
        state_value = None
        if state is not None:
            state_value = state.get(_state_key(digest.app_name), None)
        queue_pos = (
            0
            if state_value is not None and not _was_individually_notified(state_value)
            else 1
        )
        entries.append((queue_pos, digest, state_value))

    notified = 0
    overflow: list[tuple[str, int, str]] = []

    for _, digest, state_value in sorted(entries, key=lambda e: (e[0], e[1].app_name)):
        key = _state_key(digest.app_name)
        fingerprint = _fingerprint(digest.missing)

        if not _should_notify(state_value, fingerprint, now, remind_after):
            logging.debug(
                f"[{digest.app_name}] miss set unchanged and reminded recently, "
                "not notifying again"
            )
            continue

        if notified >= max_notifications:
            overflow.append((digest.app_name, len(digest.missing), fingerprint))
            continue

        msg = digest_message(digest, max_secrets_per_message)
        logging.info(f"[{digest.app_name}] notifying about missing vault secrets")
        if slack is None:
            # dry run: only log
            logging.info(msg)
        else:
            slack.chat_post_message(msg, resolve_mentions=True, wait=True)
        if state is not None:
            state.add(
                key,
                _state_value(fingerprint, now, individually_notified=True),
                force=True,
            )
        notified += 1

    if overflow:
        msg = overflow_message([(app, count) for app, count, _ in overflow])
        logging.info("notifying about overflow apps")
        if slack is None:
            logging.info(msg)
        else:
            slack.chat_post_message(msg, wait=True)
        # only record the overflow apps after the summary was delivered,
        # so a failed send is retried on the next run
        if state is not None:
            for app_name, _, fingerprint in overflow:
                state.add(
                    _state_key(app_name),
                    _state_value(fingerprint, now, individually_notified=False),
                    force=True,
                )


def notify_resolved(
    digests: list[AppDigest],
    all_apps: set[str],
    forbidden_apps: set[str],
    state: IntegrationState | None,
    slack: SlackApi | None,
) -> None:
    """Notify about apps whose previously-missing secrets are all back.

    Only apps that we notified about before (state exists) are resolved,
    so this can not spam on its own: the state key is removed after the
    resolved message is delivered.

    Apps with a forbidden ref are skipped: we can not verify their
    secrets, so we neither report them resolved nor drop their state.
    """
    if state is None:
        return
    still_missing_apps = {d.app_name for d in digests}
    for app_name in sorted(all_apps - still_missing_apps - forbidden_apps):
        key = _state_key(app_name)
        if not state.exists(key):
            continue
        msg = resolved_message(app_name)
        logging.info(f"[{app_name}] previously missing secrets are available again")
        if slack is None:
            logging.info(msg)
        else:
            slack.chat_post_message(msg, wait=True)
        state.rm(key)


@defer
def run(
    dry_run: bool,
    thread_pool_size: int = 10,
    remind_after_days: int = DEFAULT_REMIND_AFTER_DAYS,
    max_notifications: int = DEFAULT_MAX_NOTIFICATIONS,
    max_secrets_per_message: int = DEFAULT_MAX_SECRETS_PER_MESSAGE,
    defer: Callable | None = None,
) -> None:
    vault_settings = get_app_interface_vault_settings()
    if not vault_settings.vault:
        logging.info("vault is disabled, nothing to do")
        return

    namespaces = get_namespaces()
    refs = extract_secret_refs(namespaces)
    logging.info(f"checking {len(refs)} unique vault secret references")

    vault_client = VaultClient.get_instance()
    statuses_list = threaded.run(
        check_ref, list(refs), thread_pool_size, vault_client=vault_client
    )
    statuses = dict(zip(refs, statuses_list, strict=True))

    refs_checked_gauge.labels(integration=INTEGRATION_NAME_LABEL).set(len(refs))
    digests = build_app_digests(refs, statuses)
    missing_refs = sum(
        1 for s in statuses.values() if s in {RefStatus.MISSING, RefStatus.INVALID}
    )
    refs_missing_gauge.labels(integration=INTEGRATION_NAME_LABEL).set(missing_refs)

    forbidden = sorted(
        str(ref) for ref, status in statuses.items() if status == RefStatus.FORBIDDEN
    )
    forbidden_apps = {
        location.app_name
        for ref, status in statuses.items()
        if status == RefStatus.FORBIDDEN
        for location in refs[ref]
    }
    if forbidden:
        logging.error(
            f"permission denied reading {len(forbidden)} referenced secret(s): "
            f"{forbidden}"
        )

    enrich_digest_with_owners(digests, namespaces)

    state = None
    slack: SlackApi | None = None
    if not dry_run:
        state = init_state(integration=QONTRACT_INTEGRATION)
        if defer:
            defer(state.cleanup)
        slack = slackapi_from_queries(QONTRACT_INTEGRATION)

    now = utc_now()
    notify_apps(
        digests=digests,
        state=state,
        slack=slack,
        now=now,
        remind_after=timedelta(days=remind_after_days),
        max_notifications=max_notifications,
        max_secrets_per_message=max_secrets_per_message,
    )
    notify_resolved(
        digests=digests,
        all_apps={ns.app.name for ns in namespaces},
        forbidden_apps=forbidden_apps,
        state=state,
        slack=slack,
    )

    if forbidden:
        # fail the run, but only after the notifications went out
        raise SecretAccessForbiddenError(
            f"permission denied reading {len(forbidden)} referenced secret(s), "
            "liveness could not be verified for them"
        )
