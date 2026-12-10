from __future__ import annotations

from datetime import UTC, datetime, timedelta
from typing import Any

import pytest

from reconcile import vault_secret_pin_liveness as vpl
from reconcile.gql_definitions.vault_secret_pin_liveness.namespaces import (
    NamespaceOpenshiftResourceRouteV1,
    NamespaceOpenshiftResourceVaultSecretV1,
    NamespaceV1,
)
from reconcile.utils.vault import (
    SecretAccessForbiddenError,
    SecretNotFoundError,
    SecretVersionNotFoundError,
)

NOW = datetime(2026, 12, 2, 12, 0, 0, tzinfo=UTC)


class FakeState:
    """Minimal in-memory stand-in for the S3-backed State."""

    def __init__(self, initial: dict[str, Any] | None = None) -> None:
        self._data: dict[str, Any] = dict(initial or {})
        self.added: list[tuple[str, Any]] = []
        self.removed: list[str] = []

    def get(self, key: str, *args: Any) -> Any:
        if key in self._data:
            return self._data[key]
        if args:
            return args[0]
        raise KeyError(key)

    def add(
        self,
        key: str,
        value: Any,
        metadata: Any = None,
        force: bool = False,
    ) -> None:
        self._data[key] = value
        self.added.append((key, value))

    def exists(self, key: str) -> bool:
        return key in self._data

    def rm(self, key: str) -> None:
        del self._data[key]
        self.removed.append(key)

    def cleanup(self) -> None:
        pass


def make_namespace(
    app_name: str = "app1",
    ns_name: str = "ns1",
    cluster_name: str = "cluster1",
    resources: list[Any] | None = None,
    handles: list[str] | None = None,
    owner_emails: list[str] | None = None,
) -> NamespaceV1:
    return NamespaceV1(
        name=ns_name,
        delete=False,
        cluster={"name": cluster_name},
        app={
            "name": app_name,
            "serviceOwners": [
                {"name": email.split("@")[0], "email": email}
                for email in (owner_emails or [])
            ],
            "escalationPolicy": {
                "channels": {"slackUserGroup": [{"handle": h} for h in (handles or [])]}
            },
        },
        openshiftResources=resources or [],
    )


def vault_secret_resource(path: str, version: int) -> Any:
    return NamespaceOpenshiftResourceVaultSecretV1(
        provider="vault-secret", path=path, version=version
    )


def route_resource(tls_path: str | None, tls_version: int | None) -> Any:
    return NamespaceOpenshiftResourceRouteV1(
        provider="route",
        vault_tls_secret_path=tls_path,
        vault_tls_secret_version=tls_version,
    )


def make_digest(
    app_name: str = "app1",
    misses: list[tuple[str, int, str, str]] | None = None,
    handles: list[str] | None = None,
    owner_emails: list[str] | None = None,
) -> vpl.AppDigest:
    missing = [
        vpl.MissingSecret(
            ref=vpl.SecretRef(path=path, version=version),
            location=vpl.RefLocation(
                cluster=cluster, namespace=namespace, app_name=app_name
            ),
            status=vpl.RefStatus.MISSING,
        )
        for path, version, cluster, namespace in (misses or [])
    ]
    return vpl.AppDigest(
        app_name=app_name,
        usergroup_handles=handles or [],
        owner_emails=owner_emails or [],
        missing=missing,
    )


def test_extract_secret_refs() -> None:
    namespaces = [
        make_namespace(
            app_name="app1",
            resources=[
                vault_secret_resource("app/one", 1),
                vault_secret_resource("app/one", 1),  # duplicate within a namespace
                route_resource("app/tls", 2),
                route_resource(None, None),
            ],
        ),
        make_namespace(
            app_name="app2",
            ns_name="ns2",
            resources=[vault_secret_resource("app/one", 1)],
        ),
    ]

    refs = vpl.extract_secret_refs(namespaces)

    assert set(refs) == {
        vpl.SecretRef(path="app/one", version=1),
        vpl.SecretRef(path="app/tls", version=2),
    }
    locations = refs[vpl.SecretRef(path="app/one", version=1)]
    assert len(locations) == 3  # duplicated within ns1 + once in ns2
    assert {loc.app_name for loc in locations} == {"app1", "app2"}


def test_extract_secret_refs_skips_deleted_namespaces() -> None:
    ns = make_namespace(resources=[vault_secret_resource("app/one", 1)])
    ns.delete = True

    assert vpl.extract_secret_refs([ns]) == {}


@pytest.mark.parametrize(
    ("exc", "expected"),
    [
        (SecretVersionNotFoundError("gone"), vpl.RefStatus.MISSING),
        (SecretNotFoundError("gone"), vpl.RefStatus.MISSING),
        (SecretAccessForbiddenError("denied"), vpl.RefStatus.FORBIDDEN),
        (None, vpl.RefStatus.ALIVE),
    ],
)
def test_check_ref(exc: Exception | None, expected: vpl.RefStatus) -> None:
    class FakeVaultClient:
        def read_all(self, secret: Any) -> None:
            if exc is not None:
                raise exc

    assert (
        vpl.check_ref(vpl.SecretRef(path="p", version=1), FakeVaultClient())  # type: ignore[arg-type]
        == expected
    )


def test_check_ref_unpinned_is_invalid_without_vault_read() -> None:
    class FakeVaultClient:
        def read_all(self, secret: Any) -> None:
            raise AssertionError("unpinned refs must not be read from vault")

    assert (
        vpl.check_ref(
            vpl.SecretRef(path="p", version=None),
            FakeVaultClient(),  # type: ignore[arg-type]
        )
        == vpl.RefStatus.INVALID
    )


def test_build_app_digests() -> None:
    ref_alive = vpl.SecretRef(path="alive", version=1)
    ref_missing = vpl.SecretRef(path="missing", version=1)
    refs = {
        ref_alive: [vpl.RefLocation("c1", "ns1", "app1")],
        ref_missing: [
            vpl.RefLocation("c1", "ns1", "app1"),
            vpl.RefLocation("c2", "ns2", "app2"),
        ],
    }
    statuses = {
        ref_alive: vpl.RefStatus.ALIVE,
        ref_missing: vpl.RefStatus.MISSING,
    }

    digests = vpl.build_app_digests(refs, statuses)

    by_app = {d.app_name: d for d in digests}
    assert set(by_app) == {"app1", "app2"}
    assert len(by_app["app1"].missing) == 1
    assert len(by_app["app2"].missing) == 1


class TestShouldNotify:
    def test_first_occurrence(self) -> None:
        assert vpl._should_notify(None, "fp", NOW, timedelta(days=7))

    def test_changed_miss_set(self) -> None:
        state_value = {"fingerprint": "old", "notified_at": "2026-12-02T11:00:00Z"}
        assert vpl._should_notify(state_value, "new", NOW, timedelta(days=7))

    def test_unchanged_within_remind_interval(self) -> None:
        state_value = {"fingerprint": "fp", "notified_at": "2026-12-02T11:00:00Z"}
        assert not vpl._should_notify(state_value, "fp", NOW, timedelta(days=7))

    def test_unchanged_past_remind_interval(self) -> None:
        state_value = {"fingerprint": "fp", "notified_at": "2026-11-25T11:00:00Z"}
        assert vpl._should_notify(state_value, "fp", NOW, timedelta(days=7))


class TestNotifyApps:
    def test_first_occurrence_notifies_and_records(
        self, slack: Any, mocker: Any
    ) -> None:
        mocker.patch.object(vpl, "utc_now", return_value=NOW)
        state = FakeState()
        digest = make_digest(misses=[("app/secret", 1, "c1", "ns1")])

        vpl.notify_apps(
            digests=[digest],
            state=state,
            slack=slack,
            now=NOW,
            remind_after=timedelta(days=7),
            max_notifications=25,
            max_secrets_per_message=15,
        )

        slack.chat_post_message.assert_called_once()
        assert len(state.added) == 1
        key, value = state.added[0]
        assert key == "liveness/app1"
        assert value["notified_at"] == "2026-12-02T12:00:00Z"

    def test_unchanged_miss_set_stays_silent(self, slack: Any) -> None:
        digest = make_digest(misses=[("app/secret", 1, "c1", "ns1")])
        state = FakeState({
            "liveness/app1": {
                "fingerprint": vpl._fingerprint(digest.missing),
                "notified_at": "2026-12-02T11:00:00Z",
            }
        })

        vpl.notify_apps(
            digests=[digest],
            state=state,
            slack=slack,
            now=NOW,
            remind_after=timedelta(days=7),
            max_notifications=25,
            max_secrets_per_message=15,
        )

        slack.chat_post_message.assert_not_called()
        assert not state.added

    def test_changed_miss_set_notifies_again(self, slack: Any) -> None:
        digest = make_digest(misses=[("app/secret", 1, "c1", "ns1")])
        other = make_digest(misses=[("app/other", 2, "c1", "ns1")])
        state = FakeState({
            "liveness/app1": {
                "fingerprint": vpl._fingerprint(other.missing),
                "notified_at": "2026-12-02T11:00:00Z",
            }
        })

        vpl.notify_apps(
            digests=[digest],
            state=state,
            slack=slack,
            now=NOW,
            remind_after=timedelta(days=7),
            max_notifications=25,
            max_secrets_per_message=15,
        )

        slack.chat_post_message.assert_called_once()

    def test_reminder_after_interval(self, slack: Any) -> None:
        digest = make_digest(misses=[("app/secret", 1, "c1", "ns1")])
        state = FakeState({
            "liveness/app1": {
                "fingerprint": vpl._fingerprint(digest.missing),
                "notified_at": "2026-11-25T11:00:00Z",
            }
        })
        vpl.notify_apps(
            digests=[digest],
            state=state,
            slack=slack,
            now=NOW,
            remind_after=timedelta(days=7),
            max_notifications=25,
            max_secrets_per_message=15,
        )

        slack.chat_post_message.assert_called_once()

    def test_unreadable_state_notifies_again(self, slack: Any) -> None:
        digest = make_digest(misses=[("app/secret", 1, "c1", "ns1")])
        state = FakeState({"liveness/app1": {"unexpected": "shape"}})

        vpl.notify_apps(
            digests=[digest],
            state=state,
            slack=slack,
            now=NOW,
            remind_after=timedelta(days=7),
            max_notifications=25,
            max_secrets_per_message=15,
        )

        slack.chat_post_message.assert_called_once()

    def test_dry_run_neither_posts_nor_records_state(self, slack: Any) -> None:
        digest = make_digest(misses=[("app/secret", 1, "c1", "ns1")])
        state = FakeState()

        vpl.notify_apps(
            digests=[digest],
            state=None,
            slack=None,
            now=NOW,
            remind_after=timedelta(days=7),
            max_notifications=25,
            max_secrets_per_message=15,
        )

        slack.chat_post_message.assert_not_called()
        assert not state.added

    def test_overflow_consolidates_into_summary(self, slack: Any) -> None:
        digests = [
            make_digest(app_name="app1", misses=[("app/one", 1, "c1", "ns1")]),
            make_digest(app_name="app2", misses=[("app/two", 1, "c1", "ns2")]),
            make_digest(app_name="app3", misses=[("app/three", 1, "c1", "ns3")]),
        ]
        state = FakeState()

        vpl.notify_apps(
            digests=digests,
            state=state,
            slack=slack,
            now=NOW,
            remind_after=timedelta(days=7),
            max_notifications=2,
            max_secrets_per_message=15,
        )

        # two individual digests + one overflow summary
        assert slack.chat_post_message.call_count == 3
        summary = slack.chat_post_message.call_args_list[-1].args[0]
        assert "app3" in summary
        assert "app1" not in summary
        # overflow apps get their state recorded too, so the summary
        # does not repeat on every run
        assert {key for key, _ in state.added} == {
            "liveness/app1",
            "liveness/app2",
            "liveness/app3",
        }

    def test_overflow_apps_get_priority_on_the_next_run(self, slack: Any) -> None:
        digests = [
            make_digest(app_name="app-a", misses=[("a/secret", 1, "c1", "ns1")]),
            make_digest(app_name="app-b", misses=[("b/secret", 1, "c1", "ns2")]),
        ]
        state = FakeState()
        kwargs = {
            "state": state,
            "slack": slack,
            "remind_after": timedelta(days=7),
            "max_notifications": 1,
            "max_secrets_per_message": 15,
        }

        # run 1: app-a wins the single digest slot, app-b overflows
        vpl.notify_apps(digests=digests, now=NOW, **kwargs)
        assert slack.chat_post_message.call_count == 2  # digest + summary
        assert "app-b" in slack.chat_post_message.call_args_list[-1].args[0]
        assert "app-a" not in slack.chat_post_message.call_args_list[-1].args[0]
        assert state.get("liveness/app-a")["individually_notified"] == "true"
        assert state.get("liveness/app-b")["individually_notified"] == "false"

        slack.chat_post_message.reset_mock()

        # run 2: same misses, unchanged fingerprints, within the
        # remind-after interval - app-b is owed its individual digest
        # and gets it despite the unchanged miss set, app-a stays silent
        vpl.notify_apps(digests=digests, now=NOW + timedelta(hours=1), **kwargs)
        assert slack.chat_post_message.call_count == 1
        assert "app-b" in slack.chat_post_message.call_args_list[0].args[0]
        assert "app-a" not in slack.chat_post_message.call_args_list[0].args[0]
        # app-a's state was not rewritten
        assert state.get("liveness/app-a")["notified_at"] == "2026-12-02T12:00:00Z"
        assert state.get("liveness/app-b")["individually_notified"] == "true"

    def test_overflow_state_recorded_only_after_summary_delivery(
        self, slack: Any
    ) -> None:
        digests = [
            make_digest(app_name="app1", misses=[("app/one", 1, "c1", "ns1")]),
            make_digest(app_name="app2", misses=[("app/two", 1, "c1", "ns2")]),
        ]
        state = FakeState()
        slack.chat_post_message.side_effect = [None, RuntimeError("slack is down")]

        with pytest.raises(RuntimeError):
            vpl.notify_apps(
                digests=digests,
                state=state,
                slack=slack,
                now=NOW,
                remind_after=timedelta(days=7),
                max_notifications=1,
                max_secrets_per_message=15,
            )

        # the first digest was delivered and recorded, the failed
        # summary was not - the overflow app is retried on the next run
        assert [key for key, _ in state.added] == ["liveness/app1"]

    def test_digest_message_truncates_secrets(self, slack: Any) -> None:
        digest = make_digest(
            misses=[(f"app/secret-{i}", 1, "c1", "ns1") for i in range(5)]
        )

        msg = vpl.digest_message(digest, max_secrets=3)

        assert "app/secret-2" in msg
        assert "app/secret-3" not in msg
        assert "2 more" in msg

    def test_digest_message_mentions_handles_and_owners(self) -> None:
        digest = make_digest(
            misses=[("app/secret", 1, "c1", "ns1")],
            handles=["app1-team"],
            owner_emails=["owner@example.com"],
        )

        msg = vpl.digest_message(digest, max_secrets=15)

        assert "@app1-team" in msg
        assert "owner@example.com" in msg
        assert "`app/secret`" in msg
        assert "not found in vault" in msg

    def test_digest_message_invalid_ref_reason(self) -> None:
        missing = vpl.MissingSecret(
            ref=vpl.SecretRef(path="app/secret", version=None),
            location=vpl.RefLocation(cluster="c1", namespace="ns1", app_name="app1"),
            status=vpl.RefStatus.INVALID,
        )
        digest = vpl.AppDigest(
            app_name="app1", usergroup_handles=[], owner_emails=[], missing=[missing]
        )

        assert "without a pinned version" in vpl.digest_message(digest, max_secrets=15)


class TestNotifyResolved:
    def test_resolved_app_notifies_and_removes_state(self, slack: Any) -> None:
        state = FakeState({
            "liveness/app1": {
                "fingerprint": "fp",
                "notified_at": "2026-12-01T11:00:00Z",
            }
        })

        vpl.notify_resolved(
            digests=[],
            all_apps={"app1", "app2"},
            forbidden_apps=set(),
            state=state,
            slack=slack,
        )

        slack.chat_post_message.assert_called_once()
        assert state.removed == ["liveness/app1"]

    def test_still_missing_app_not_resolved(self, slack: Any) -> None:
        digest = make_digest(app_name="app1", misses=[("app/secret", 1, "c1", "ns1")])
        state = FakeState({
            "liveness/app1": {
                "fingerprint": "fp",
                "notified_at": "2026-12-01T11:00:00Z",
            }
        })

        vpl.notify_resolved(
            digests=[digest],
            all_apps={"app1"},
            forbidden_apps=set(),
            state=state,
            slack=slack,
        )

        slack.chat_post_message.assert_not_called()
        assert not state.removed

    def test_unknown_app_not_resolved(self, slack: Any) -> None:
        state = FakeState()

        vpl.notify_resolved(
            digests=[],
            all_apps={"app1"},
            forbidden_apps=set(),
            state=state,
            slack=slack,
        )

        slack.chat_post_message.assert_not_called()

    def test_forbidden_app_not_reported_resolved(self, slack: Any) -> None:
        state = FakeState({
            "liveness/app1": {
                "fingerprint": "fp",
                "notified_at": "2026-12-01T11:00:00Z",
                "individually_notified": "true",
            }
        })

        vpl.notify_resolved(
            digests=[],  # forbidden refs drop out of the digests
            all_apps={"app1"},
            forbidden_apps={"app1"},
            state=state,
            slack=slack,
        )

        # liveness could not be verified: no resolved message, state kept
        slack.chat_post_message.assert_not_called()
        assert not state.removed
        assert state.exists("liveness/app1")


class TestEnrichDigestWithOwners:
    def test_enrich_resolves_handles_and_emails(self) -> None:
        namespaces = [
            make_namespace(
                app_name="app1", handles=["app1-team"], owner_emails=["a@example.com"]
            )
        ]
        digest = make_digest(app_name="app1")

        vpl.enrich_digest_with_owners([digest], namespaces)

        assert digest.usergroup_handles == ["app1-team"]
        assert digest.owner_emails == ["a@example.com"]


class TestRun:
    def test_run_vault_disabled_is_a_no_op(self, mocker: Any, slack: Any) -> None:
        settings = mocker.patch(
            "reconcile.vault_secret_pin_liveness.get_app_interface_vault_settings",
            return_value=mocker.Mock(vault=False),
        )
        mocker.patch("reconcile.vault_secret_pin_liveness.get_namespaces")

        vpl.run(dry_run=True)

        settings.assert_called_once()
        vpl.get_namespaces.assert_not_called()  # type: ignore[attr-defined]

    def test_run_dry_run_logs_without_notifying(self, mocker: Any, slack: Any) -> None:
        mocker.patch(
            "reconcile.vault_secret_pin_liveness.get_app_interface_vault_settings",
            return_value=mocker.Mock(vault=True),
        )
        namespaces = [
            make_namespace(resources=[vault_secret_resource("app/secret", 1)])
        ]
        mocker.patch(
            "reconcile.vault_secret_pin_liveness.get_namespaces",
            return_value=namespaces,
        )
        vault_client = mocker.patch(
            "reconcile.vault_secret_pin_liveness.VaultClient"
        ).get_instance.return_value
        vault_client.read_all.side_effect = SecretVersionNotFoundError("gone")
        init_state = mocker.patch("reconcile.vault_secret_pin_liveness.init_state")
        slackapi = mocker.patch(
            "reconcile.vault_secret_pin_liveness.slackapi_from_queries"
        )

        vpl.run(dry_run=True)

        init_state.assert_not_called()
        slackapi.assert_not_called()
        slack.chat_post_message.assert_not_called()

    def test_run_notifies_and_fails_on_forbidden(self, mocker: Any, slack: Any) -> None:
        mocker.patch(
            "reconcile.vault_secret_pin_liveness.get_app_interface_vault_settings",
            return_value=mocker.Mock(vault=True),
        )
        namespaces = [
            make_namespace(
                app_name="app1",
                handles=["app1-team"],
                resources=[
                    vault_secret_resource("app/gone", 1),
                    vault_secret_resource("app/forbidden", 1),
                ],
            )
        ]
        mocker.patch(
            "reconcile.vault_secret_pin_liveness.get_namespaces",
            return_value=namespaces,
        )

        def read_all(secret: dict[str, Any]) -> None:
            if secret["path"] == "app/forbidden":
                raise SecretAccessForbiddenError("denied")
            raise SecretVersionNotFoundError("gone")

        vault_client = mocker.patch(
            "reconcile.vault_secret_pin_liveness.VaultClient"
        ).get_instance.return_value
        vault_client.read_all.side_effect = read_all

        state = FakeState()
        mocker.patch(
            "reconcile.vault_secret_pin_liveness.init_state", return_value=state
        )
        mocker.patch(
            "reconcile.vault_secret_pin_liveness.slackapi_from_queries",
            return_value=slack,
        )
        mocker.patch.object(vpl, "utc_now", return_value=NOW)

        with pytest.raises(SecretAccessForbiddenError):
            vpl.run(dry_run=False)

        # notifications went out before the failure
        assert slack.chat_post_message.call_count == 1
        assert [key for key, _ in state.added] == ["liveness/app1"]


@pytest.fixture
def slack(mocker: Any) -> Any:
    return mocker.patch(
        "reconcile.vault_secret_pin_liveness.SlackApi", autospec=True
    ).return_value
