from __future__ import annotations

from typing import TYPE_CHECKING

import jinja2
import pytest
from jinja2.exceptions import SecurityError

from reconcile.utils.jinja2.filters import eval_filter
from reconcile.utils.jinja2.sandbox import compile_sandboxed_template
from reconcile.utils.jinja2.utils import (
    Jinja2TemplateCache,
    list_s3_objects,
    lookup_graphql_query_results,
    lookup_secret,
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


def test_compile_sandboxed_template_renders_variables() -> None:
    assert compile_sandboxed_template("hello {{ name }}").render(name="world") == (
        "hello world"
    )


def test_compile_sandboxed_template_matches_plain_template_semantics() -> None:
    body = "{{ missing }}"
    assert compile_sandboxed_template(body).render() == jinja2.Template(body).render()


def test_compile_sandboxed_template_strict_undefined_raises() -> None:
    with pytest.raises(jinja2.exceptions.UndefinedError):
        compile_sandboxed_template(
            "{{ missing }}", undefined=jinja2.StrictUndefined
        ).render()


def test_compile_sandboxed_template_keeps_trailing_newline() -> None:
    body = "x\n"
    assert (
        compile_sandboxed_template(body, keep_trailing_newline=True).render() == "x\n"
    )
    assert compile_sandboxed_template(body).render() == "x"


def test_compile_sandboxed_template_blocks_sandbox_escape() -> None:
    payload = "{{ cycler.__init__.__globals__.os.popen('id').read() }}"
    with pytest.raises(SecurityError):
        compile_sandboxed_template(payload).render()


def test_compile_sandboxed_template_blocks_dunder_attribute_access() -> None:
    class Example:
        secret = "s3cr3t"

    rendered = compile_sandboxed_template(
        "{{ example.__class__ }} {{ example.__dict__ }}"
    ).render(example=Example())

    # Unsafe attributes resolve to an empty "unsafe undefined" value:
    # the class and its attributes must not leak into the output.
    assert not rendered.strip()


def test_compile_sandboxed_template_blocks_class_traversal_escape() -> None:
    payload = "{{ ''.__class__.__mro__[1].__subclasses__() }}"
    with pytest.raises(SecurityError):
        compile_sandboxed_template(payload).render()


def test_eval_filter_renders_nested_templates() -> None:
    assert eval_filter("{{ value | upper }}", value="x") == "X"


def test_eval_filter_renders_slo_expressions() -> None:
    expr = 'rate(http_requests_total{job="{{ job }}"}[{{ window }}])'
    assert (
        eval_filter(expr, job="api", window="5m")
        == 'rate(http_requests_total{job="api"}[5m])'
    )


def test_eval_filter_blocks_sandbox_escape() -> None:
    payload = "{{ cycler.__init__.__globals__.os.popen('id').read() }}"
    with pytest.raises(SecurityError):
        eval_filter(payload)


def test_lookup_graphql_query_results_blocks_sandbox_escape(
    mocker: MockerFixture,
) -> None:
    api = mocker.patch("reconcile.utils.jinja2.utils.gql.get_api").return_value
    api.get_resource.return_value = {
        "content": "{{ cycler.__init__.__globals__.os.popen('id').read() }}"
    }
    cache = Jinja2TemplateCache()

    with pytest.raises(SecurityError):
        lookup_graphql_query_results("some/query.gql", cache=cache)
