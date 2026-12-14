from typing import Any
from unittest import TestCase
from unittest.mock import MagicMock, patch

import pytest
import yaml
from gitlab.exceptions import GitlabError, GitlabGetError

import reconcile.typed_queries.smtp
from reconcile.gql_definitions.common.smtp_client_settings import SmtpSettingsV1
from reconcile.gql_definitions.fragments.user import User
from reconcile.gql_definitions.fragments.vault_secret import VaultSecret
from reconcile.utils.gitlab_api import GitLabApi
from reconcile.utils.mr import init_from_sqs_message
from reconcile.utils.mr.base import (
    MergeRequestBase,
    MergeRequestProcessingError,
    app_interface_email,
)
from reconcile.utils.mr.labels import AUTO_MERGE
from reconcile.utils.mr.promote_qontract import (
    PromoteQontractReconcileCommercial,
    PromoteQontractSchemas,
    PromoteQontractValidator,
)


class DummyMergeRequest(MergeRequestBase):
    def __init__(self, process_error: Exception | None = None) -> None:
        super().__init__()
        self.process_error = process_error

    @property
    def title(self) -> str:
        return "xxx"

    @property
    def description(self) -> str:
        return "xxx"

    def process(self, gitlab_cli: GitLabApi) -> None:
        if self.process_error:
            raise self.process_error


def build_gitlab_cli_mock(
    mr_exists: bool = False,
    diffs: list | None = None,
    create_branch_error: Exception | None = None,
) -> MagicMock:
    cli = MagicMock(spec=GitLabApi)
    cli.mr_exists.return_value = mr_exists
    if create_branch_error:
        cli.create_branch.side_effect = create_branch_error
    cli.project = MagicMock()
    cli.project.mergerequests = MagicMock()
    if diffs is not None:
        cli.project.repository_compare.return_value = {"diffs": diffs}
    return cli


class TestMergeRequestBaseProcessContractTests(TestCase):
    """
    These testcases are here to ensure that
    MergeRequestBase.process() is raises an exception
    when the PR was not opened for a valid reason like
    communication errors, gitlab errors, bugs :)
    """

    @staticmethod
    def test_mr_opened() -> None:
        cli = build_gitlab_cli_mock()
        mr = DummyMergeRequest()
        mr.submit_to_gitlab(cli)
        cli.project.mergerequests.create.assert_called()

    def test_cancellation_on_duplicate_mr(self) -> None:
        cli = build_gitlab_cli_mock(mr_exists=True)
        mr = DummyMergeRequest()
        mr.submit_to_gitlab(cli)
        self.assertTrue(mr.cancelled)
        cli.project.mergerequests.create.assert_not_called()

    def test_cancellation_on_empty_mr(self) -> None:
        cli = build_gitlab_cli_mock(diffs=[])
        mr = DummyMergeRequest()
        mr.submit_to_gitlab(cli)
        self.assertTrue(mr.cancelled)
        cli.project.mergerequests.create.assert_not_called()

    def test_failure_during_branching(self) -> None:
        cli = build_gitlab_cli_mock(create_branch_error=GitlabError())
        mr = DummyMergeRequest()
        with self.assertRaises(MergeRequestProcessingError):
            mr.submit_to_gitlab(cli)
        self.assertFalse(cli.project.mergerequests.create.called)

    def test_failure_during_processing(self) -> None:
        cli = build_gitlab_cli_mock()
        mr = DummyMergeRequest(process_error=GitlabError())
        with self.assertRaises(MergeRequestProcessingError):
            mr.submit_to_gitlab(cli)
        cli.project.mergerequests.create.assert_not_called()


def test_mr_branch_name_has_fixed_prefix() -> None:
    mr = DummyMergeRequest()

    assert mr.branch.startswith("qontract-reconcile-")


def test_mr_uses_prefixed_branch_name_consistently() -> None:
    """branch creation, diff comparison and the MR source branch must
    all use the same (prefixed) branch name"""
    cli = build_gitlab_cli_mock(diffs=[{"path": "/data/x.yml"}])
    mr = DummyMergeRequest()
    mr.submit_to_gitlab(cli)

    assert mr.branch.startswith("qontract-reconcile-")
    cli.create_branch.assert_called_once_with(
        new_branch=mr.branch, source_branch=cli.main_branch
    )
    cli.project.repository_compare.assert_called_once_with(
        from_=cli.main_branch, to=mr.branch
    )
    mr_data = cli.project.mergerequests.create.call_args.args[0]
    assert mr_data["source_branch"] == mr.branch


@pytest.mark.parametrize(
    "aliases, expected_aliases",
    [
        pytest.param(
            {},
            {"aliases": []},
            marks=pytest.mark.xfail(strict=True, raises=(KeyError, TypeError)),
        ),
        pytest.param(
            {"aliases": []},
            {"aliases": []},
            marks=pytest.mark.xfail(strict=True, raises=(KeyError, TypeError)),
        ),
        (
            {"aliases": ["alias1", "alias2"]},
            {"aliases": ["alias1", "alias2"]},
        ),
    ],
)
@pytest.mark.parametrize(
    "users, expected_users",
    [
        pytest.param(
            {},
            {"users": []},
            marks=pytest.mark.xfail(strict=True, raises=(KeyError, TypeError)),
        ),
        pytest.param(
            {"users": []},
            {"users": []},
            marks=pytest.mark.xfail(strict=True, raises=(KeyError, TypeError)),
        ),
        (
            {"users": ["/path/to/user1", "/path/to/user2"]},
            {
                "users": [
                    {"$ref": "/path/to/user1"},
                    {"$ref": "/path/to/user2"},
                ]
            },
        ),
    ],
)
@pytest.mark.parametrize(
    "aws_accounts, expected_aws_accounts",
    [
        pytest.param(
            {},
            {"aws_accounts": []},
            marks=pytest.mark.xfail(strict=True, raises=(KeyError, TypeError)),
        ),
        pytest.param(
            {"aws_accounts": []},
            {"aws_accounts": []},
            marks=pytest.mark.xfail(strict=True, raises=(KeyError, TypeError)),
        ),
        (
            {"aws_accounts": ["/path/to/aws_account1", "/path/to/aws_account2"]},
            {
                "aws_accounts": [
                    {"$ref": "/path/to/aws_account1"},
                    {"$ref": "/path/to/aws_account2"},
                ]
            },
        ),
    ],
)
@pytest.mark.parametrize(
    "services, expected_services",
    [
        pytest.param(
            {},
            {"services": []},
            marks=pytest.mark.xfail(strict=True, raises=(KeyError, TypeError)),
        ),
        pytest.param(
            {"apps": []},
            {"services": []},
            marks=pytest.mark.xfail(strict=True, raises=(KeyError, TypeError)),
        ),
        (
            {"apps": ["/path/to/aws_account1", "/path/to/aws_account2"]},
            {
                "services": [
                    {"$ref": "/path/to/aws_account1"},
                    {"$ref": "/path/to/aws_account2"},
                ]
            },
        ),
    ],
)
def test_email_template(
    aliases: dict[str, Any],
    expected_aliases: dict[str, Any],
    users: dict[str, Any],
    expected_users: dict[str, Any],
    aws_accounts: dict[str, Any],
    expected_aws_accounts: dict[str, Any],
    services: dict[str, Any],
    expected_services: dict[str, Any],
) -> None:
    """Test email template"""

    content = app_interface_email(
        name="test-name",
        subject="test-subject",
        body="test-body",
        **aliases,
        **users,
        **aws_accounts,
        **services,
    )

    email = yaml.safe_load(content)
    email["NAME"] = "test-name"
    email["SUBJECT"] = "test-subject"
    email["BODY"] = "test-body"

    if not aliases and not users and not aws_accounts and not services:
        assert not email["to"]

    for key, value in expected_aliases.items():
        assert email["to"][key] == value
    for key, value in expected_users.items():
        assert email["to"][key] == value
    for key, value in expected_aws_accounts.items():
        assert email["to"][key] == value
    for key, value in expected_services.items():
        assert email["to"][key] == value


def test_process_by_line_search() -> None:
    mr = PromoteQontractReconcileCommercial(
        "1q2w3e4", "1q2w3e4r5t6y7u8i9o0p1q2w3e4r5t6y7u8i9o0p"
    )
    content = """
# this is a comment
export IMAGE=abcdefg
"""
    expected = """
# this is a comment
export IMAGE=1q2w3e4
"""
    result = mr._process_by_line_search(
        raw_file=bytes(content, "utf-8"),
        search_text="export IMAGE=",
        replace_text="export IMAGE=1q2w3e4",
    )

    assert expected == result


def test_process_by_json_path() -> None:
    mr = PromoteQontractReconcileCommercial(
        "1q2w3e4", "1q2w3e4r5t6y7u8i9o0p1q2w3e4r5t6y7u8i9o0p"
    )
    content = """---
name: saas

resourceTemplates:
- name: qontract-manager
  url: https://github.com/app-sre/qontract-reconcile
  path: /openshift/qontract-manager.yaml
  targets:
  - name: stage
  - name: production
    ref: 82aeb1b1abb6ccb03bc894d9cd3f406fd598d2b3
"""
    expected = """---
name: saas

resourceTemplates:
- name: qontract-manager
  url: https://github.com/app-sre/qontract-reconcile
  path: /openshift/qontract-manager.yaml
  targets:
  - name: stage
  - name: production
    ref: 1q2w3e4r5t6y7u8i9o0p1q2w3e4r5t6y7u8i9o0p
"""

    result = mr._process_by_json_path(
        raw_file=bytes(content, "utf-8"),
        search_text="$.resourceTemplates[?(@.url == 'https://github.com/app-sre/qontract-reconcile')].targets[?(@.name == 'production')].ref",
        replace_text="1q2w3e4r5t6y7u8i9o0p1q2w3e4r5t6y7u8i9o0p",
    )

    assert expected == result


def test_process_by_skips_when_file_missing() -> None:
    mr = PromoteQontractReconcileCommercial(
        "1q2w3e4", "1q2w3e4r5t6y7u8i9o0p1q2w3e4r5t6y7u8i9o0p"
    )
    gitlab_cli = MagicMock(spec=GitLabApi)
    gitlab_cli.project = MagicMock()
    gitlab_cli.get_raw_file.side_effect = GitlabGetError(response_code=404)

    mr._process_by(
        "line_search",
        gitlab_cli=gitlab_cli,
        path=".gitlab-ci.yml",
        search_text="  RECONCILE_IMAGE_TAG:",
        replace_text="  RECONCILE_IMAGE_TAG: 1q2w3e4",
    )

    gitlab_cli.update_file.assert_not_called()


def test_process_by_reraises_non_404_errors() -> None:
    """A transient/non-missing-file GitLab read error (500, permissions,
    rate limit, ...) must fail the promotion, not be treated as proof the
    file doesn't exist and silently skipped."""
    mr = PromoteQontractReconcileCommercial(
        "1q2w3e4", "1q2w3e4r5t6y7u8i9o0p1q2w3e4r5t6y7u8i9o0p"
    )
    gitlab_cli = MagicMock(spec=GitLabApi)
    gitlab_cli.project = MagicMock()
    gitlab_cli.get_raw_file.side_effect = GitlabGetError(response_code=500)

    with pytest.raises(GitlabGetError):
        mr._process_by(
            "line_search",
            gitlab_cli=gitlab_cli,
            path=".gitlab-ci.yml",
            search_text="  RECONCILE_IMAGE_TAG:",
            replace_text="  RECONCILE_IMAGE_TAG: 1q2w3e4",
        )

    gitlab_cli.update_file.assert_not_called()


def test_promote_qontract_schemas_updates_env_and_gitlab_ci() -> None:
    gitlab_cli = MagicMock(spec=GitLabApi)
    gitlab_cli.project = MagicMock()
    file_contents = {
        ".env": "export SCHEMAS_IMAGE_TAG=oldtag\n",
        ".gitlab-ci.yml": "variables:\n  SCHEMAS_IMAGE_TAG: oldtag\n",
    }
    gitlab_cli.get_raw_file.side_effect = lambda project, path, ref: bytes(
        file_contents[path], "utf-8"
    )

    mr = PromoteQontractSchemas("newtag", "1q2w3e4r5t6y7u8i9o0p1q2w3e4r5t6y7u8i9o0p")
    mr.process(gitlab_cli)

    assert gitlab_cli.update_file.call_count == 2
    written = {
        call.kwargs["file_path"]: call.kwargs["content"]
        for call in gitlab_cli.update_file.call_args_list
    }
    assert "export SCHEMAS_IMAGE_TAG=newtag" in written[".env"]
    assert 'SCHEMAS_IMAGE_TAG: "newtag"' in written[".gitlab-ci.yml"]


def test_promote_qontract_schemas_skips_gitlab_ci_when_missing() -> None:
    gitlab_cli = MagicMock(spec=GitLabApi)
    gitlab_cli.project = MagicMock()

    def get_raw_file(project: Any, path: str, ref: str) -> bytes:
        if path == ".gitlab-ci.yml":
            raise GitlabGetError(response_code=404)
        return bytes("export SCHEMAS_IMAGE_TAG=oldtag\n", "utf-8")

    gitlab_cli.get_raw_file.side_effect = get_raw_file

    mr = PromoteQontractSchemas("newtag", "1q2w3e4r5t6y7u8i9o0p1q2w3e4r5t6y7u8i9o0p")
    mr.process(gitlab_cli)

    gitlab_cli.update_file.assert_called_once()
    assert gitlab_cli.update_file.call_args.kwargs["file_path"] == ".env"


@pytest.mark.parametrize(
    ("pr_type", "project_display_name"),
    [
        ("promote_qontract_server", "qontract-server"),
        ("promote_qontract_reconcile", "qontract-reconcile"),
        ("promote_qontract_schemas", "qontract-schemas"),
        ("promote_qontract_validator", "qontract-validator"),
    ],
)
@pytest.mark.parametrize(
    ("github_user_id", "expected_labels"),
    [
        ("red-hat-konflux[bot]", [AUTO_MERGE]),
        ("renovate[bot]", []),
        ("human", []),
        (None, []),
    ],
)
def test_promote_qontract_labels_from_sqs_author(
    pr_type: str,
    project_display_name: str,
    github_user_id: str | None,
    expected_labels: list[str],
) -> None:
    message = {
        "pr_type": pr_type,
        "version": "abcdef1",
        "commit_sha": "abcdef1" + "0" * 33,
    }
    if github_user_id is not None:
        message["github_user_id"] = github_user_id

    mr = init_from_sqs_message(message)

    assert mr.sqs_data == {
        **message,
        "pr_type": pr_type,
        "github_user_id": github_user_id,
    }
    with patch("reconcile.utils.mr.promote_qontract.get_users", return_value=[]):
        gitlab_data = mr.gitlab_data(target_branch="master")
    expected_title = f"[{pr_type}] promote {project_display_name} to version abcdef1"
    if github_user_id is not None:
        expected_title += f" by {github_user_id}"
    assert gitlab_data["title"] == expected_title
    assert gitlab_data["labels"] == expected_labels


def test_promote_qontract_validator_updates_env_and_gitlab_ci() -> None:
    gitlab_cli = MagicMock(spec=GitLabApi)
    gitlab_cli.project = MagicMock()
    file_contents = {
        ".env": "export VALIDATOR_IMAGE_TAG=oldtag\n",
        ".gitlab-ci.yml": "variables:\n  VALIDATOR_IMAGE_TAG: oldtag\n",
    }
    gitlab_cli.get_raw_file.side_effect = lambda project, path, ref: bytes(
        file_contents[path], "utf-8"
    )

    mr = PromoteQontractValidator("newtag", "1q2w3e4r5t6y7u8i9o0p1q2w3e4r5t6y7u8i9o0p")
    mr.process(gitlab_cli)

    assert gitlab_cli.update_file.call_count == 2
    written = {
        call.kwargs["file_path"]: call.kwargs["content"]
        for call in gitlab_cli.update_file.call_args_list
    }
    assert "export VALIDATOR_IMAGE_TAG=newtag" in written[".env"]
    assert 'VALIDATOR_IMAGE_TAG: "newtag"' in written[".gitlab-ci.yml"]


def test_promote_qontract_validator_skips_gitlab_ci_when_missing() -> None:
    gitlab_cli = MagicMock(spec=GitLabApi)
    gitlab_cli.project = MagicMock()

    def get_raw_file(project: Any, path: str, ref: str) -> bytes:
        if path == ".gitlab-ci.yml":
            raise GitlabGetError(response_code=404)
        return bytes("export VALIDATOR_IMAGE_TAG=oldtag\n", "utf-8")

    gitlab_cli.get_raw_file.side_effect = get_raw_file

    mr = PromoteQontractValidator("newtag", "1q2w3e4r5t6y7u8i9o0p1q2w3e4r5t6y7u8i9o0p")
    mr.process(gitlab_cli)

    gitlab_cli.update_file.assert_called_once()
    assert gitlab_cli.update_file.call_args.kwargs["file_path"] == ".env"


@patch("reconcile.utils.mr.promote_qontract.Image")
@patch.object(PromoteQontractReconcileCommercial, "_process_file_with_json_paths")
@patch.object(PromoteQontractReconcileCommercial, "_process_by")
def test_promote_qontract_reconcile_updates_gitlab_ci(
    process_by_mock: MagicMock,
    process_file_with_json_paths_mock: MagicMock,
    image_mock: MagicMock,
) -> None:
    """process() touches several files via _process_by/_process_file_with_json_paths
    (already covered by their own unit tests and the saas-qontract-api regression
    test); mock both helpers here to isolate just the new .gitlab-ci.yml call.

    Image is also mocked: _resolve_opa_image_pin_replacements() is called
    eagerly while building _process_file_with_json_paths's replacements
    argument, before the mocked method itself ever runs, so it would
    otherwise make a real network call to Quay.
    """
    mr = PromoteQontractReconcileCommercial(
        "newtag", "1q2w3e4r5t6y7u8i9o0p1q2w3e4r5t6y7u8i9o0p"
    )
    gitlab_cli = MagicMock(spec=GitLabApi)

    mr.process(gitlab_cli)

    gitlab_ci_calls = [
        call
        for call in process_by_mock.call_args_list
        if call.kwargs.get("path") == ".gitlab-ci.yml"
    ]
    assert len(gitlab_ci_calls) == 1
    (method,) = gitlab_ci_calls[0].args
    assert method == "line_search"
    assert gitlab_ci_calls[0].kwargs["search_text"] == "  RECONCILE_IMAGE_TAG:"
    assert (
        gitlab_ci_calls[0].kwargs["replace_text"] == '  RECONCILE_IMAGE_TAG: "newtag"'
    )


@patch("reconcile.utils.mr.promote_qontract.Image")
def test_promote_qontract_reconcile_updates_sre_capabilities_manager(
    image_mock: MagicMock,
) -> None:
    commit_sha = "18c5b0da353f103ee286443b0d34bf1a097d0716"
    saas_path = "data/services/sre-capabilities/cicd/saas.yaml"
    content = """---
resourceTemplates:
- name: qontract-server
  targets:
  - name: sre-capabilities-production
    namespace:
      $ref: /services/sre-capabilities/namespaces/sre-capabilities-prod.appsrep09ue1.yml
    ref: old-server
- name: qontract-manager
  targets:
  - namespace:
      $ref: /services/sre-capabilities/namespaces/sre-capabilities-stage.appsres09ue1.yml
    ref: master
  - name: sre-capabilities-production
    namespace:
      $ref: /services/sre-capabilities/namespaces/sre-capabilities-prod.renamed-cluster.yml
    ref: old-manager
"""
    gitlab_cli = MagicMock(spec=GitLabApi)
    gitlab_cli.project = MagicMock()
    image_mock.return_value.digest = "sha256:newdigest"

    def get_raw_file(path: str, **_: Any) -> bytes:
        if path == saas_path:
            return content.encode()
        if path == "data/services/app-interface/cicd/ci-int/saas-qontract-api.yaml":
            return SAAS_QONTRACT_API_CONTENT.encode()
        raise GitlabGetError(response_code=404)

    gitlab_cli.get_raw_file.side_effect = get_raw_file
    mr = PromoteQontractReconcileCommercial(commit_sha[:7], commit_sha)
    mr.process(gitlab_cli)

    (update,) = [
        call.kwargs
        for call in gitlab_cli.update_file.call_args_list
        if call.kwargs["file_path"] == saas_path
    ]
    expected = yaml.safe_load(content)
    expected["resourceTemplates"][1]["targets"][1]["ref"] = commit_sha
    assert yaml.safe_load(update["content"]) == expected


SAAS_QONTRACT_API_CONTENT = """---
resourceTemplates:
- name: qontract-api
  url: https://github.com/app-sre/qontract-reconcile
  path: /openshift/qontract-api.yaml
  parameters:
    REGISTRY_IMG: quay.io/redhat-services-prod/app-sre-tenant/qontract-reconcile-master/qontract-api-master
    OPA_IMAGE_TAG: bef841a
    OPA_IMAGE_DIGEST: sha256:be4eacddfd280a3b27a3cfc5da2877dbbdfb906d4abbb131dda97ffbdf0ee5e3
  targets:
  - name: qontract-api-production
    ref: bce6d549314824beab7809cb8c0ae4127bbedaa3
"""


@pytest.fixture
def saas_qontract_api_gitlab_cli_mock() -> MagicMock:
    cli = MagicMock(spec=GitLabApi)
    cli.project = MagicMock()
    cli.get_raw_file.return_value = bytes(SAAS_QONTRACT_API_CONTENT, "utf-8")
    return cli


@patch("reconcile.utils.mr.promote_qontract.Image")
def test_resolve_opa_image_pin_replacements_success(image_mock: MagicMock) -> None:
    commit_sha = "1q2w3e4r5t6y7u8i9o0p1q2w3e4r5t6y7u8i9o0p"
    image_mock.return_value.digest = "sha256:newdigest"
    mr = PromoteQontractReconcileCommercial("1q2w3e4", commit_sha)

    replacements = mr._resolve_opa_image_pin_replacements()

    image_mock.assert_called_once_with(
        f"quay.io/redhat-services-prod/app-sre-tenant/qontract-reconcile-master/opa-master:{commit_sha}",
        timeout=60,
    )
    assert (
        "$.resourceTemplates[?(@.name == 'qontract-api')].parameters.OPA_IMAGE_TAG",
        commit_sha,
    ) in replacements
    assert (
        "$.resourceTemplates[?(@.name == 'qontract-api')].parameters.OPA_IMAGE_DIGEST",
        "sha256:newdigest",
    ) in replacements


@patch("reconcile.utils.mr.promote_qontract.Image")
def test_resolve_opa_image_pin_replacements_skips_on_exception(
    image_mock: MagicMock,
) -> None:
    image_mock.side_effect = Exception("boom")
    mr = PromoteQontractReconcileCommercial(
        "1q2w3e4", "1q2w3e4r5t6y7u8i9o0p1q2w3e4r5t6y7u8i9o0p"
    )

    assert mr._resolve_opa_image_pin_replacements() == []


@patch("reconcile.utils.mr.promote_qontract.Image")
def test_resolve_opa_image_pin_replacements_skips_on_falsy_image(
    image_mock: MagicMock,
) -> None:
    # Image() always returns an Image instance, never None - the realistic
    # falsy case is Image.__bool__ returning False (manifest not found).
    image_mock.return_value.__bool__.return_value = False
    mr = PromoteQontractReconcileCommercial(
        "1q2w3e4", "1q2w3e4r5t6y7u8i9o0p1q2w3e4r5t6y7u8i9o0p"
    )

    assert mr._resolve_opa_image_pin_replacements() == []


@patch("reconcile.utils.mr.promote_qontract.Image")
def test_saas_qontract_api_ref_and_opa_pin_share_one_write(
    image_mock: MagicMock, saas_qontract_api_gitlab_cli_mock: MagicMock
) -> None:
    """
    Regression test: the qontract-api-production ref bump and the OPA pin
    both target saas-qontract-api.yaml. _process_by/_process_file_with_json_paths
    always read from main_branch, so writing them separately would have the
    second write clobber the first (it never sees the first commit already
    made to self.branch). They must be applied via a single read-modify-write.
    """
    commit_sha = "1q2w3e4r5t6y7u8i9o0p1q2w3e4r5t6y7u8i9o0p"
    image_mock.return_value.digest = "sha256:newdigest"
    mr = PromoteQontractReconcileCommercial("1q2w3e4", commit_sha)
    gitlab_cli = saas_qontract_api_gitlab_cli_mock

    mr._process_file_with_json_paths(
        gitlab_cli=gitlab_cli,
        path="data/services/app-interface/cicd/ci-int/saas-qontract-api.yaml",
        replacements=[
            (
                "$.resourceTemplates[?(@.url == 'https://github.com/app-sre/qontract-reconcile')].targets[?(@.name == 'qontract-api-production')].ref",
                commit_sha,
            ),
            *mr._resolve_opa_image_pin_replacements(),
        ],
    )

    gitlab_cli.get_raw_file.assert_called_once()
    gitlab_cli.update_file.assert_called_once()
    new_content = gitlab_cli.update_file.call_args.kwargs["content"]
    assert f"ref: {commit_sha}" in new_content
    assert f"OPA_IMAGE_TAG: {commit_sha}" in new_content
    assert "OPA_IMAGE_DIGEST: sha256:newdigest" in new_content


@pytest.fixture
def users() -> list[User]:
    return [
        User(
            name="",
            org_username="org_user",
            github_username="github_user",
            pagerduty_username=None,
            tag_on_merge_requests=None,
            gov_slack_email_local_part=None,
        )
    ]


@pytest.fixture
def smtp_settings() -> SmtpSettingsV1:
    return SmtpSettingsV1(
        mailAddress="redhat.com",
        timeout=30,
        credentials=VaultSecret(path="", field="", version=1, format="", url=None),
    )


def test_github_user_id_empty(users: list[User]) -> None:
    mr = PromoteQontractReconcileCommercial(
        version="1q2w3e4",
        commit_sha="1q2w3e4r5t6y7u8i9o0p1q2w3e4r5t6y7u8i9o0p",
    )

    assert mr.github_user_id is None
    assert mr.infer_author(mr.github_user_id, all_users=users) is None


@patch.object(reconcile.typed_queries.smtp, "settings", autospec=True)
def test_author_github_username(
    settings: MagicMock, users: list[User], smtp_settings: SmtpSettingsV1
) -> None:
    mr = PromoteQontractReconcileCommercial(
        version="1q2w3e4",
        commit_sha="1q2w3e4r5t6y7u8i9o0p1q2w3e4r5t6y7u8i9o0p",
        github_user_id="github_user",
    )
    settings.return_value = smtp_settings

    assert (
        mr.infer_author(github_user_id=mr.github_user_id, all_users=users) == "org_user"
    )


def test_author_github_username_case_insensitive(users: list[User]) -> None:
    """app-interface github_username casing may differ from the casing GitHub reports."""
    mr = PromoteQontractReconcileCommercial(
        version="1q2w3e4",
        commit_sha="1q2w3e4r5t6y7u8i9o0p1q2w3e4r5t6y7u8i9o0p",
        github_user_id="Github_User",
    )

    assert (
        mr.infer_author(github_user_id=mr.github_user_id, all_users=users) == "org_user"
    )
