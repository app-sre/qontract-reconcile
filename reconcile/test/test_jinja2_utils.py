from __future__ import annotations

from typing import TYPE_CHECKING

import pytest

from reconcile.utils.jinja2.utils import (
    Jinja2TemplateCache,
    list_s3_objects,
    lookup_graphql_query_results,
    lookup_secret,
    process_jinja2_template,
)

if TYPE_CHECKING:
    from unittest.mock import MagicMock

    from pytest_mock import MockerFixture


def test_lookup_graphql_query_results_does_not_leak_mutations(
    mocker: MockerFixture,
) -> None:
    api = mocker.patch("reconcile.utils.jinja2.utils.gql.get_api").return_value
    api.get_resource.return_value = {"content": "{ example { path } }"}
    api.query.return_value = {"example": [{"path": "a"}, {"path": "b"}]}
    cache = Jinja2TemplateCache()

    first = lookup_graphql_query_results("some/query.gql", cache=cache)
    first.pop()

    second = lookup_graphql_query_results("some/query.gql", cache=cache)

    assert second == [{"path": "a"}, {"path": "b"}]


def test_list_s3_objects_does_not_leak_mutations(mocker: MockerFixture) -> None:
    mocker.patch("reconcile.utils.jinja2.utils.get_app_interface_vault_settings")
    mocker.patch("reconcile.utils.jinja2.utils.create_secret_reader")
    mocker.patch(
        "reconcile.utils.jinja2.utils.queries.get_aws_accounts",
        return_value=[{"name": "some-account"}],
    )
    aws_api = mocker.patch(
        "reconcile.utils.jinja2.utils.AWSApi"
    ).return_value.__enter__.return_value
    aws_api.list_s3_objects.return_value = ["a", "b"]
    cache = Jinja2TemplateCache()

    first = list_s3_objects("some-account", "some-bucket", "some/path", cache=cache)
    first.pop()

    second = list_s3_objects("some-account", "some-bucket", "some/path", cache=cache)

    assert second == ["a", "b"]


def test_vault_latest_lookups_share_template_cache(secret_reader: MagicMock) -> None:
    secret_reader.read_all.return_value = {"first": "a", "second": "b"}
    cache = Jinja2TemplateCache()

    assert (
        lookup_secret("mount/secret", "first", secret_reader=secret_reader, cache=cache)
        == "a"
    )
    assert (
        lookup_secret(
            "mount/secret",
            "second",
            version=0,
            secret_reader=secret_reader,
            cache=cache,
        )
        == "b"
    )
    secret_reader.read_all.assert_called_once_with({
        "path": "mount/secret",
        "field": "",
        "version": 0,
    })


def test_vault_templated_pin_is_normalized_before_caching(
    secret_reader: MagicMock,
) -> None:
    secret_reader.read_all.return_value = {"first": "a", "second": "b"}
    cache = Jinja2TemplateCache()

    assert (
        lookup_secret(
            "mount/secret",
            "first",
            version="{{ pin }}",
            tvars={"pin": "02"},
            secret_reader=secret_reader,
            cache=cache,
        )
        == "a"
    )
    assert (
        lookup_secret(
            "mount/secret",
            "second",
            version=2,
            secret_reader=secret_reader,
            cache=cache,
        )
        == "b"
    )
    secret_reader.read_all.assert_called_once_with({
        "path": "mount/secret",
        "field": "",
        "version": 2,
    })


@pytest.mark.parametrize(
    ("token", "expected_version"),
    [({}, 1), ({"version": None}, 0), ({"version": 0}, 0), ({"version": "02"}, 2)],
)
def test_vault_templated_optional_version(
    secret_reader: MagicMock,
    token: dict[str, int | str | None],
    expected_version: int,
) -> None:
    secret_reader.read_all.return_value = {"key": "value"}

    result = process_jinja2_template(
        body="{{{ vault('mount/secret', 'key', '{{ token.version | default(1) }}') }}}",
        vars={"token": token},
        extra_curly=True,
        secret_reader=secret_reader,
    )

    assert result == "value"
    secret_reader.read_all.assert_called_once_with({
        "path": "mount/secret",
        "field": "",
        "version": expected_version,
    })
