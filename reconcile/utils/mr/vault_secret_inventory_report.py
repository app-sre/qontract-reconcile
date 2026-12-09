from __future__ import annotations

import logging
from http import HTTPStatus
from typing import TYPE_CHECKING

from gitlab.exceptions import GitlabGetError

from reconcile.utils.mr.base import MergeRequestBase
from reconcile.utils.mr.labels import AUTO_MERGE

if TYPE_CHECKING:
    from pathlib import Path

    from reconcile.utils.gitlab_api import GitLabApi


class UpdateVaultSecretInventoryReport(MergeRequestBase):
    """Create or update the Markdown Vault secret inventory report in an output repo."""

    name = "vault_secret_inventory_report_mr"

    def __init__(
        self,
        report_content: str,
        report_path: Path,
    ) -> None:
        super().__init__()
        self.labels = [AUTO_MERGE]
        self._report_content = report_content
        self._report_file_name = str(report_path)

    @property
    def title(self) -> str:
        return f"[{self.name}] update {self._report_file_name}"

    @property
    def description(self) -> str:
        return (
            f"Automated Vault secret inventory report update for "
            f"`{self._report_file_name}` (read-only GraphQL + Vault RBAC join)."
        )

    def _read_existing(self, gitlab_cli: GitLabApi, *, ref: str) -> bytes | None:
        try:
            return gitlab_cli.get_raw_file(
                project=gitlab_cli.project,
                path=self._report_file_name,
                ref=ref,
            )
        except GitlabGetError as exc:
            if exc.response_code == HTTPStatus.NOT_FOUND:
                return None
            raise

    def preview(self, gitlab_cli: GitLabApi) -> str | None:
        """Run a read-only dry-run check against main_branch without creating a branch."""
        if gitlab_cli.mr_exists(title=self.title):
            logging.info(
                "dry-run: MR with title %r already exists; no MR would be submitted",
                self.title,
            )
            return None

        existing_content = self._read_existing(gitlab_cli, ref=gitlab_cli.main_branch)
        if existing_content == self._report_content.encode("utf-8"):
            logging.info(
                "dry-run: %s is already up to date; no MR would be submitted",
                self._report_file_name,
            )
            return None

        action = "create" if existing_content is None else "update"
        logging.info("dry-run: would %s %s", action, self._report_file_name)
        return action

    def process(self, gitlab_cli: GitLabApi) -> None:
        existing_content = self._read_existing(gitlab_cli, ref=self.branch)

        if existing_content == self._report_content.encode("utf-8"):
            self.cancel(
                f"Vault secret inventory report {self._report_file_name} is already up to date."
            )

        if existing_content is None:
            logging.info(
                "creating Vault secret inventory report: %s", self._report_file_name
            )
            gitlab_cli.create_file(
                branch_name=self.branch,
                file_path=self._report_file_name,
                commit_message=f"create {self._report_file_name}",
                content=self._report_content,
            )
        else:
            logging.info(
                "updating Vault secret inventory report: %s", self._report_file_name
            )
            gitlab_cli.update_file(
                branch_name=self.branch,
                file_path=self._report_file_name,
                commit_message=f"update {self._report_file_name}",
                content=self._report_content,
            )
