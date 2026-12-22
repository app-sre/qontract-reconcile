from typing import TYPE_CHECKING
from unittest.mock import MagicMock, Mock, call

import pytest
from gitlab.const import MAINTAINER_ACCESS

from reconcile import gitlab_fork_compliance as gfc
from reconcile.utils.gitlab_api import MAX_PER_PAGE

if TYPE_CHECKING:
    from pytest_mock import MockerFixture


@pytest.fixture
def gitlab_clients(mocker: MockerFixture) -> tuple[Mock, Mock]:
    mocker.patch.object(gfc.queries, "get_gitlab_instance")
    mocker.patch.object(gfc, "get_app_interface_vault_settings")
    mocker.patch.object(gfc, "create_secret_reader")
    target, source = Mock(), Mock()
    mocker.patch.object(gfc, "GitLabApi", side_effect=[target, source])
    target.user.id = 1
    target.user.username = "bot"
    mr = target.get_merge_request.return_value
    mr.source_branch = "feature"
    mr.author = {"username": "author"}
    mr.labels = []
    return target, source


@pytest.mark.parametrize("dry_run", [True, False])
@pytest.mark.parametrize(
    ("size", "total", "total_pages", "expected_ids"),
    [
        (0, 0, 1, None),
        (2, 2, 1, [2, 3]),
        (MAX_PER_PAGE, MAX_PER_PAGE, 1, list(range(2, MAX_PER_PAGE + 2))),
        (MAX_PER_PAGE + 1, MAX_PER_PAGE + 1, 2, None),
        pytest.param(2, None, None, None, id="missing-pagination-metadata"),
    ],
)
def test_fork_maintainers(
    gitlab_clients: tuple[Mock, Mock],
    dry_run: bool,
    size: int,
    total: int | None,
    total_pages: int | None,
    expected_ids: list[int] | None,
) -> None:
    target, source = gitlab_clients
    members = [Mock(id=i, username=f"user{i}") for i in range(2, size + 2)]
    group = target.gl.groups.get.return_value
    page = MagicMock(total=total, total_pages=total_pages)
    page.__iter__.return_value = iter(members)
    group.members.list.return_value = page
    source.get_project_maintainers.side_effect = [
        ["bot"],
        [member.username for member in members[1:]],
    ]

    with pytest.raises(SystemExit) as exc:
        gfc.run(dry_run, "10", "20", "team")

    assert exc.value.code == 0
    expected = {"user_ids[]": expected_ids} if expected_ids is not None else None
    assert source.get_project_maintainers.call_args_list == [
        call(query={"user_ids[]": [1]}),
        call(query=expected),
    ]
    if members:
        source.project.members.create.assert_called_once_with({
            "user_id": 2,
            "access_level": MAINTAINER_ACCESS,
        })
    else:
        source.project.members.create.assert_not_called()


@pytest.mark.parametrize("dry_run", [True, False])
def test_bot_not_a_maintainer(gitlab_clients: tuple[Mock, Mock], dry_run: bool) -> None:
    target, source = gitlab_clients
    mr = target.get_merge_request.return_value
    source.get_project_maintainers.return_value = []

    with pytest.raises(SystemExit) as exc:
        gfc.run(dry_run, "10", "20", "team")

    assert exc.value.code == gfc.GitlabForkCompliance.ERR_NOT_A_MAINTAINER
    source.get_project_maintainers.assert_called_once_with(query={"user_ids[]": [1]})
    target.add_label_to_merge_request.assert_called_once_with(
        mr, gfc.BLOCKED_BOT_ACCESS
    )
    mr.notes.create.assert_called_once()
    target.gl.groups.get.assert_not_called()
    source.project.members.create.assert_not_called()
