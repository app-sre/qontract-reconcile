from __future__ import annotations

from datetime import UTC, datetime
from typing import TYPE_CHECKING, Any
from unittest.mock import MagicMock

import pytest

from reconcile.gql_definitions.fragments.vault_secret import VaultSecret
from reconcile.gql_definitions.terraform_repo.terraform_repo import (
    AWSAccountV1,
    AWSTerraformStateIntegrationsV1,
    TerraformRepoV1,
    TerraformRepoVariablesV1,
    TerraformStateAWSV1,
)
from reconcile.terraform_repo import (
    OutputFile,
    RepoOutput,
    TerraformRepoIntegration,
    TerraformRepoIntegrationParams,
)
from reconcile.utils.exceptions import ParameterError
from reconcile.utils.state import State

if TYPE_CHECKING:
    from collections.abc import Callable, Mapping
    from pathlib import Path

A_REPO = "https://git-example/tf-repo-example"
A_REPO_SHA = "a390f5cb20322c90861d6d80e9b70c6a579be1d0"
A_REPO_VERSION = "1.4.5"
B_REPO = "https://git-example/tf-repo-example2"
B_REPO_SHA = "94edb90815e502b387c25358f5ec602e52d0bfbb"
B_REPO_VERSION = "1.6.6"
AWS_UID = "000000000000"
AUTOMATION_TOKEN_PATH = "aws-secrets/terraform/foo"
STATE_REGION = "us-east-1"
STATE_BUCKET = "app-sre"
STATE_PROVIDER = "s3"


@pytest.fixture
def existing_repo(
    aws_account: AWSAccountV1, tf_variables: TerraformRepoVariablesV1
) -> TerraformRepoV1:
    return TerraformRepoV1(
        name="a_repo",
        repository=A_REPO,
        ref=A_REPO_SHA,
        account=aws_account,
        app=None,
        projectPath="tf",
        delete=False,
        requireFips=True,
        tfVersion=A_REPO_VERSION,
        variables=tf_variables,
        forceRerunTimestamp=None,
    )


@pytest.fixture
def existing_repo_output(tf_variables: TerraformRepoVariablesV1) -> OutputFile:
    return OutputFile(
        dry_run=True,
        repos=[
            RepoOutput(
                repository=A_REPO,
                name="a_repo",
                ref=A_REPO_SHA,
                project_path="tf",
                delete=False,
                aws_creds=VaultSecret(
                    path=AUTOMATION_TOKEN_PATH,
                    version=1,
                    field="all",
                    format=None,
                    url=None,
                ),
                bucket=STATE_BUCKET,
                region=STATE_REGION,
                bucket_path="tf-repo",
                require_fips=True,
                tf_version=A_REPO_VERSION,
                variables=tf_variables,
            )
        ],
    )


@pytest.fixture
def new_repo(aws_account_no_state: AWSAccountV1) -> TerraformRepoV1:
    return TerraformRepoV1(
        name="b_repo",
        repository=B_REPO,
        ref=B_REPO_SHA,
        account=aws_account_no_state,
        app=None,
        projectPath="tf",
        delete=False,
        requireFips=False,
        tfVersion=B_REPO_VERSION,
        variables=None,
        forceRerunTimestamp=None,
    )


@pytest.fixture
def new_repo_output() -> OutputFile:
    return OutputFile(
        dry_run=True,
        repos=[
            RepoOutput(
                repository=B_REPO,
                name="b_repo",
                ref=B_REPO_SHA,
                project_path="tf",
                delete=False,
                aws_creds=VaultSecret(
                    path=AUTOMATION_TOKEN_PATH,
                    version=1,
                    field="all",
                    format=None,
                    url=None,
                ),
                bucket=None,
                region=None,
                bucket_path=None,
                require_fips=False,
                tf_version=B_REPO_VERSION,
                variables=None,
            )
        ],
    )


@pytest.fixture()
def automation_token() -> VaultSecret:
    return VaultSecret(
        path=AUTOMATION_TOKEN_PATH, version=1, field="all", format=None, url=None
    )


@pytest.fixture()
def tf_variables() -> TerraformRepoVariablesV1:
    return TerraformRepoVariablesV1(
        inputs=VaultSecret(
            path="terraform-repo/inputs/abc",
            field="all",
            version=2,
            format=None,
            url=None,
        ),
        outputs=VaultSecret(
            path="terraform-repo/outputs/abc",
            field="all",
            version=2,
            format=None,
            url=None,
        ),
    )


@pytest.fixture()
def terraform_state(
    terraform_state_integrations: list[AWSTerraformStateIntegrationsV1],
) -> TerraformStateAWSV1:
    return TerraformStateAWSV1(
        provider=STATE_PROVIDER,
        region=STATE_REGION,
        bucket=STATE_BUCKET,
        integrations=terraform_state_integrations,
    )


@pytest.fixture()
def terraform_state_integrations() -> list[AWSTerraformStateIntegrationsV1]:
    return [
        AWSTerraformStateIntegrationsV1(integration="terraform-repo", key="tf-repo")
    ]


@pytest.fixture
def aws_account(
    automation_token: VaultSecret, terraform_state: TerraformStateAWSV1
) -> AWSAccountV1:
    return AWSAccountV1(
        name="foo",
        uid="000000000000",
        automationToken=automation_token,
        terraformState=terraform_state,
    )


@pytest.fixture
def aws_account_no_state(automation_token: VaultSecret) -> AWSAccountV1:
    return AWSAccountV1(
        name="foo",
        uid="000000000000",
        automationToken=automation_token,
        terraformState=None,
    )


@pytest.fixture
def int_params() -> TerraformRepoIntegrationParams:
    return TerraformRepoIntegrationParams(output_file=None, validate_git=False)


@pytest.fixture()
def state_mock() -> MagicMock:
    return MagicMock(spec=State)


def test_addition_to_existing_repo(
    existing_repo: TerraformRepoV1,
    new_repo: TerraformRepoV1,
    int_params: TerraformRepoIntegrationParams,
    state_mock: MagicMock,
) -> None:
    existing = [existing_repo]
    desired = [existing_repo, new_repo]

    integration = TerraformRepoIntegration(params=int_params)
    diff = integration.calculate_diff(
        existing_state=existing,
        desired_state=desired,
        dry_run=False,
        state=state_mock,
    )

    assert diff == [new_repo]

    # ensure that the state is saved for the new repo
    state_mock.add.assert_called_once_with(
        new_repo.name, new_repo.model_dump(by_alias=True), force=True
    )


def test_updating_repo_ref(
    existing_repo: TerraformRepoV1,
    int_params: TerraformRepoIntegrationParams,
    state_mock: MagicMock,
) -> None:
    existing = [existing_repo]
    updated_repo = TerraformRepoV1.model_copy(existing_repo)
    updated_repo.ref = B_REPO_SHA

    integration = TerraformRepoIntegration(params=int_params)
    diff = integration.calculate_diff(
        existing_state=existing,
        desired_state=[updated_repo],
        dry_run=False,
        state=state_mock,
    )

    assert diff == [updated_repo]

    state_mock.add.assert_called_once_with(
        updated_repo.name, updated_repo.model_dump(by_alias=True), force=True
    )


@pytest.mark.parametrize(("dry_run", "write_state"), [(True, False), (False, True)])
def test_automation_token_path_rotation(
    existing_repo: TerraformRepoV1,
    int_params: TerraformRepoIntegrationParams,
    state_mock: MagicMock,
    dry_run: bool,
    write_state: bool,
) -> None:
    desired_repo = existing_repo.model_copy(deep=True)
    desired_repo.account.automation_token.path = "aws-secrets/terraform/bar"

    integration = TerraformRepoIntegration(params=int_params)
    diff = integration.calculate_diff(
        existing_state=[existing_repo],
        desired_state=[desired_repo],
        dry_run=dry_run,
        state=state_mock,
    )

    assert diff == [desired_repo]
    assert diff is not None
    output = integration.print_output(diff, dry_run)
    assert output.repos[0].aws_creds.path == "aws-secrets/terraform/bar"

    if write_state:
        state_mock.add.assert_called_once_with(
            desired_repo.name, desired_repo.model_dump(by_alias=True), force=True
        )
    else:
        state_mock.add.assert_not_called()
    state_mock.rm.assert_not_called()


@pytest.mark.parametrize(("dry_run", "write_state"), [(True, False), (False, True)])
def test_automation_token_version_and_field_change(
    existing_repo: TerraformRepoV1,
    int_params: TerraformRepoIntegrationParams,
    state_mock: MagicMock,
    dry_run: bool,
    write_state: bool,
) -> None:
    desired_repo = existing_repo.model_copy(deep=True)
    desired_repo.account.automation_token.version = 2
    desired_repo.account.automation_token.field = "new-field"

    integration = TerraformRepoIntegration(params=int_params)
    diff = integration.calculate_diff(
        existing_state=[existing_repo],
        desired_state=[desired_repo],
        dry_run=dry_run,
        state=state_mock,
    )

    assert diff == [desired_repo]
    assert diff is not None
    output = integration.print_output(diff, dry_run)
    assert output.repos[0].aws_creds.version == 2
    assert output.repos[0].aws_creds.field == "new-field"

    if write_state:
        state_mock.add.assert_called_once_with(
            desired_repo.name, desired_repo.model_dump(by_alias=True), force=True
        )
    else:
        state_mock.add.assert_not_called()
    state_mock.rm.assert_not_called()


def test_force_rerun(
    existing_repo: TerraformRepoV1,
    int_params: TerraformRepoIntegrationParams,
    state_mock: MagicMock,
) -> None:
    existing = [existing_repo]
    updated_repo = TerraformRepoV1.model_copy(existing_repo)
    updated_repo.force_rerun_timestamp = datetime.now(tz=UTC).isoformat()

    integration = TerraformRepoIntegration(params=int_params)
    diff = integration.calculate_diff(
        existing_state=existing,
        desired_state=[updated_repo],
        dry_run=False,
        state=state_mock,
    )

    assert diff == [updated_repo]

    state_mock.add.assert_called_once_with(
        updated_repo.name, updated_repo.model_dump(by_alias=True), force=True
    )


@pytest.mark.parametrize("account_change", ["uid", "terraform_state"])
def test_fail_on_update_account_params(
    existing_repo: TerraformRepoV1,
    int_params: TerraformRepoIntegrationParams,
    state_mock: MagicMock,
    account_change: str,
) -> None:
    updated_repo = existing_repo.model_copy(deep=True)
    if account_change == "uid":
        updated_repo.account.uid = "111111111111"
    else:
        assert updated_repo.account.terraform_state is not None
        updated_repo.account.terraform_state.bucket = "different-bucket"

    integration = TerraformRepoIntegration(params=int_params)

    with pytest.raises(ParameterError, match="You cannot change the account or name"):
        integration.calculate_diff(
            existing_state=[existing_repo],
            desired_state=[updated_repo],
            dry_run=False,
            state=state_mock,
        )

    state_mock.add.assert_not_called()
    state_mock.rm.assert_not_called()


def test_fail_on_update_invalid_repo_params(
    existing_repo: TerraformRepoV1, int_params: TerraformRepoIntegrationParams
) -> None:
    existing = [existing_repo]
    updated_repo = TerraformRepoV1.model_copy(existing_repo)
    updated_repo.name = "c_repo"
    updated_repo.project_path = "c_repo"
    updated_repo.repository = B_REPO
    updated_repo.ref = B_REPO_SHA
    updated_repo.delete = True

    integration = TerraformRepoIntegration(params=int_params)

    with pytest.raises(ParameterError):
        integration.calculate_diff(
            existing_state=existing,
            desired_state=[updated_repo],
            dry_run=True,
            state=None,
        )


def test_delete_repo(
    existing_repo: TerraformRepoV1,
    int_params: TerraformRepoIntegrationParams,
    state_mock: MagicMock,
) -> None:
    existing = [existing_repo]
    updated_repo = TerraformRepoV1.model_copy(existing_repo)
    updated_repo.delete = True

    integration = TerraformRepoIntegration(params=int_params)

    diff = integration.calculate_diff(
        existing_state=existing,
        desired_state=[updated_repo],
        dry_run=False,
        state=state_mock,
    )

    assert diff == [updated_repo]

    state_mock.rm.assert_called_once_with(updated_repo.name)


def test_delete_repo_without_flag(
    existing_repo: TerraformRepoV1, int_params: TerraformRepoIntegrationParams
) -> None:
    existing = [existing_repo]

    integration = TerraformRepoIntegration(params=int_params)

    with pytest.raises(ParameterError):
        integration.calculate_diff(
            existing_state=existing,
            desired_state=[],
            dry_run=True,
            state=None,
        )


def test_get_repo_state(
    s3_state_builder: Callable[[Mapping[str, Any]], State],
    int_params: TerraformRepoIntegrationParams,
    existing_repo: TerraformRepoV1,
    tf_variables: TerraformRepoVariablesV1,
) -> None:
    state = s3_state_builder({
        "ls": [
            "/a_repo",
        ],
        "get": {
            "a_repo": {
                "name": "a_repo",
                "repository": A_REPO,
                "ref": A_REPO_SHA,
                "projectPath": "tf",
                "delete": False,
                "requireFips": True,
                "tfVersion": A_REPO_VERSION,
                "variables": tf_variables,
                "forceRerunTimestamp": None,
                "app": None,
                "account": {
                    "name": "foo",
                    "uid": AWS_UID,
                    "automationToken": {
                        "path": AUTOMATION_TOKEN_PATH,
                        "field": "all",
                        "version": 1,
                        "format": None,
                        "url": None,
                    },
                    "terraformState": {
                        "provider": "s3",
                        "region": "us-east-1",
                        "bucket": "app-sre",
                        "integrations": [
                            {
                                "integration": "terraform-repo",
                                "key": "tf-repo",
                            }
                        ],
                    },
                },
            }
        },
    })

    integration = TerraformRepoIntegration(params=int_params)

    existing_state = integration.get_existing_state(state=state)
    assert existing_state == [existing_repo]


def test_update_repo_state(
    int_params: TerraformRepoIntegrationParams,
    existing_repo: TerraformRepoV1,
    state_mock: MagicMock,
) -> None:
    integration = TerraformRepoIntegration(params=int_params)

    existing_state: list = []
    desired_state = [existing_repo]

    integration.calculate_diff(
        existing_state=existing_state,
        desired_state=desired_state,
        dry_run=False,
        state=state_mock,
    )

    state_mock.add.assert_called_once_with(
        existing_repo.name, existing_repo.model_dump(by_alias=True), force=True
    )


# these two output tests are to ensure that there isn't a sudden change to outputs that throws
# off tf-executor
def test_output_correct_statefile(
    int_params: TerraformRepoIntegrationParams,
    existing_repo: TerraformRepoV1,
    existing_repo_output: OutputFile,
    state_mock: MagicMock,
) -> None:
    integration = TerraformRepoIntegration(params=int_params)

    existing_state: list = []
    desired_state = [existing_repo]

    diff = integration.calculate_diff(
        existing_state=existing_state,
        desired_state=desired_state,
        dry_run=True,
        state=state_mock,
    )

    assert diff
    current_output = integration.print_output(diff, True)

    assert existing_repo_output == current_output


def test_output_correct_no_statefile(
    int_params: TerraformRepoIntegrationParams,
    new_repo: TerraformRepoV1,
    new_repo_output: OutputFile,
    tmp_path: Path,
    state_mock: MagicMock,
) -> None:
    integration = TerraformRepoIntegration(params=int_params)

    existing_state: list = []
    desired_state = [new_repo]

    diff = integration.calculate_diff(
        existing_state=existing_state,
        desired_state=desired_state,
        dry_run=True,
        state=state_mock,
    )

    assert diff
    current_output = integration.print_output(diff, True)

    assert new_repo_output == current_output


def test_succeed_on_multiple_repos_non_dry_run(
    int_params: TerraformRepoIntegrationParams,
    existing_repo: TerraformRepoV1,
    new_repo: TerraformRepoV1,
) -> None:
    integration = TerraformRepoIntegration(params=int_params)

    desired_state = [existing_repo, new_repo]

    diff = integration.calculate_diff(
        existing_state=[],
        desired_state=desired_state,
        dry_run=False,
        state=None,
    )

    assert diff
    if diff:
        assert diff.sort(key=lambda r: r.name) == desired_state.sort(
            key=lambda r: r.name
        )


def test_no_op_succeeds(
    int_params: TerraformRepoIntegrationParams, existing_repo: TerraformRepoV1
) -> None:
    integration = TerraformRepoIntegration(params=int_params)

    state = [existing_repo]

    diff = integration.calculate_diff(
        existing_state=state,
        desired_state=state,
        dry_run=True,
        state=None,
    )

    assert diff is None
