from typing import TYPE_CHECKING
from unittest.mock import MagicMock, Mock, call

import pytest
from gitlab.const import MAINTAINER_ACCESS

from reconcile import gitlab_fork_compliance as gfc
from reconcile.utils.gitlab_api import MAX_PER_PAGE

if TYPE_CHECKING:
    from pytest_mock import MockerFixture


@pytest.mark.parametrize("dry_run", [True, False])
@pytest.mark.parametrize("size", [0, 2, MAX_PER_PAGE, MAX_PER_PAGE + 1])
def test_fork_maintainers(mocker: MockerFixture, dry_run: bool, size: int) -> None:
    mocker.patch.object(gfc.queries, "get_gitlab_instance")
    mocker.patch.object(gfc, "get_app_interface_vault_settings")
    mocker.patch.object(gfc, "create_secret_reader")
    target, source = Mock(), Mock()
    mocker.patch.object(gfc, "GitLabApi", side_effect=[target, source])
    target.user.id = 1
    target.user.username = "bot"
    target.get_merge_request.return_value.labels = []
    members = [Mock(id=i, username=f"user{i}") for i in range(2, size + 2)]
    group = target.gl.groups.get.return_value
    page = MagicMock(total=size, total_pages=1 if size <= MAX_PER_PAGE else 2)
    page.__iter__.return_value = iter(members)
    group.members.list.return_value = page
    source.get_project_maintainers.side_effect = [
        ["bot"],
        [member.username for member in members[1:]],
    ]

    with pytest.raises(SystemExit) as exc:
        gfc.run(dry_run, "10", "20", "team")

    assert exc.value.code == 0
    expected = (
        {"user_ids[]": list(range(2, size + 2))} if 0 < size <= MAX_PER_PAGE else None
    )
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
