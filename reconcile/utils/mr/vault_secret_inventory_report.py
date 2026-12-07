from __future__ import annotations

import logging
from typing import TYPE_CHECKING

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
        dry_run: bool = True,
    ) -> None:
        super().__init__()
        self.labels = [AUTO_MERGE]
        self._report_content = report_content
        self._report_file_name = str(report_path)
        self._dry_run = dry_run

    @property
    def title(self) -> str:
        return f"[{self.name}] update {self._report_file_name}"

    @property
    def description(self) -> str:
        return (
            f"Automated Vault secret inventory report update for "
            f"`{self._report_file_name}` (read-only GraphQL + Vault RBAC join)."
        )

    def process(self, gitlab_cli: GitLabApi) -> None:
        existing_raw = gitlab_cli.get_file(
            path=self._report_file_name,
            ref=self.branch,
        )
        existing_content = (
            existing_raw.decode("utf-8") if existing_raw is not None else None
        )

        if existing_content == self._report_content:
            self.cancel(
                f"Vault secret inventory report {self._report_file_name} is already up to date."
            )

        if self._dry_run:
            logging.info(
                "dry-run: would %s %s",
                "create" if existing_content is None else "update",
                self._report_file_name,
            )
            return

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
