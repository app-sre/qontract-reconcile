from __future__ import annotations

import logging
from abc import abstractmethod
from io import StringIO
from typing import TYPE_CHECKING

from gitlab.exceptions import GitlabGetError
from jsonpath_ng.ext import parser
from qontract_utils.ruamel import create_ruamel_instance
from sretoolbox.container import Image

from reconcile.typed_queries.users import get_users
from reconcile.utils.mr.base import MergeRequestBase
from reconcile.utils.mr.labels import AUTO_MERGE

if TYPE_CHECKING:
    from reconcile.utils.gitlab_api import GitLabApi

# matches reconcile/utils/saasherder/saasherder.py REQUEST_TIMEOUT
IMAGE_REQUEST_TIMEOUT = 60

OPA_MASTER_IMAGE = (
    "quay.io/redhat-services-prod/app-sre-tenant/qontract-reconcile-master/opa-master"
)
AUTO_MERGE_AUTHORS = frozenset({"red-hat-konflux[bot]"})


def _get_file_if_exists(gitlab_cli: GitLabApi, path: str) -> bytes | None:
    """Like GitLabApi.get_file, but only a confirmed 404 is treated as
    "missing" - every other GitlabGetError (500s, permission errors, rate
    limits, ...) is re-raised instead of silently skipping the promotion.
    get_file itself swallows any GitlabGetError as None, which is the
    right contract for its other callers (e.g. repo_owners.py) but wrong
    here: a transient read error must fail/retry the promotion, not look
    like the file never existed.
    """
    try:
        return gitlab_cli.get_raw_file(
            project=gitlab_cli.project,
            path=path,
            ref=gitlab_cli.main_branch,
        )
    except GitlabGetError as e:
        if e.response_code == 404:
            return None
        raise


class _QontractPromotion(MergeRequestBase):
    def __init__(
        self, version: str, commit_sha: str, github_user_id: str | None = None
    ):
        self.version = version
        self.commit_sha = commit_sha
        self.github_user_id = github_user_id

        super().__init__()

        self.labels = [AUTO_MERGE] if github_user_id in AUTO_MERGE_AUTHORS else []

    @property
    @abstractmethod
    def project_display_name(self) -> str:
        """Name of the project in promotion merge requests."""

    @property
    def title(self) -> str:
        author = self.infer_author(
            github_user_id=self.github_user_id, all_users=get_users()
        )
        return (
            f"[{self.name}] promote {self.project_display_name} to version {self.version}"
            + (
                f" by @{author}"
                if author
                else f" by {self.github_user_id}"
                if self.github_user_id
                else ""
            )
        )

    @property
    def description(self) -> str:
        return f"""
promote {self.project_display_name} to version {self.version}.

At the time of creating this MR, the konflux RPA most likely didn't finish yet, so this MR will likely fail first.
Please use `/retest` once the RPA finished (that should be the case after ~5min of creating this MR).
"""

    def _process_by_line_search(
        self, raw_file: bytes, search_text: str, replace_text: str
    ) -> str:
        content = raw_file.decode("utf-8")
        lines = content.splitlines()
        for index, text in enumerate(lines):
            if text.startswith(search_text):
                lines[index] = replace_text
        new_content = "\n".join(lines) + "\n"

        return new_content

    def _process_by_json_path(
        self, raw_file: bytes, search_text: str, replace_text: str
    ) -> str:
        yml = create_ruamel_instance()
        content = yml.load(raw_file)
        for match in parser.parse(search_text).find(content):
            parent = match.context.value
            key = match.path.fields[0]
            parent[key] = replace_text
        new_content = "---\n"
        with StringIO() as stream:
            yml.dump(content, stream)
            new_content += stream.getvalue() or ""

        return new_content

    def _process_by(
        self,
        method: str,
        gitlab_cli: GitLabApi,
        path: str,
        search_text: str,
        replace_text: str,
    ) -> None:
        # Not every file touched here exists in every app-interface instance
        # this promotion runs against (e.g. FedRAMP) - skip rather than fail
        # the whole promotion MR over one missing, instance-specific file.
        raw_file = _get_file_if_exists(gitlab_cli, path)
        if raw_file is None:
            logging.warning(
                f"{path} does not exist on {gitlab_cli.main_branch}, skipping"
            )
            return
        match method:
            case "line_search":
                new_content = self._process_by_line_search(
                    raw_file=raw_file,
                    search_text=search_text,
                    replace_text=replace_text,
                )
            case "json_path":
                new_content = self._process_by_json_path(
                    raw_file=raw_file,
                    search_text=search_text,
                    replace_text=replace_text,
                )
            case _:
                raise NotImplementedError(method)

        gitlab_cli.update_file(
            branch_name=self.branch,
            file_path=path,
            commit_message=self.description,
            content=new_content,
        )

    def _process_file_with_json_paths(
        self,
        gitlab_cli: GitLabApi,
        path: str,
        replacements: list[tuple[str, str]],
    ) -> None:
        raw_file = gitlab_cli.get_raw_file(
            project=gitlab_cli.project,
            path=path,
            ref=gitlab_cli.main_branch,
        )
        yml = create_ruamel_instance()
        content = yml.load(raw_file)
        for search_text, replace_text in replacements:
            for match in parser.parse(search_text).find(content):
                parent = match.context.value
                key = match.path.fields[0]
                parent[key] = replace_text
        new_content = "---\n"
        with StringIO() as stream:
            yml.dump(content, stream)
            new_content += stream.getvalue() or ""
        gitlab_cli.update_file(
            branch_name=self.branch,
            file_path=path,
            commit_message=self.description,
            content=new_content,
        )


class PromoteQontractSchemas(_QontractPromotion):
    name = "promote_qontract_schemas"

    @property
    def project_display_name(self) -> str:
        return "qontract-schemas"

    def process(self, gitlab_cli: GitLabApi) -> None:
        env_path = ".env"
        raw_file = gitlab_cli.get_raw_file(
            project=gitlab_cli.project,
            path=env_path,
            ref=gitlab_cli.main_branch,
        )
        gitlab_cli.update_file(
            branch_name=self.branch,
            file_path=env_path,
            commit_message=self.description,
            content=self._process_by_line_search(
                raw_file,
                search_text="export SCHEMAS_IMAGE_TAG=",
                replace_text=f"export SCHEMAS_IMAGE_TAG={self.version}",
            ),
        )

        # .gitlab-ci.yml resolves the image before scripts can source .env.
        self._process_by(
            "line_search",
            gitlab_cli=gitlab_cli,
            path=".gitlab-ci.yml",
            search_text="  SCHEMAS_IMAGE_TAG:",
            replace_text=f'  SCHEMAS_IMAGE_TAG: "{self.version}"',
        )


class PromoteQontractReconcileCommercial(_QontractPromotion):
    name = "promote_qontract_reconcile"

    @property
    def project_display_name(self) -> str:
        return "qontract-reconcile"

    def _resolve_opa_image_pin_replacements(self) -> list[tuple[str, str]]:
        """
        Best-effort resolution of the OPA sidecar's tag/digest pin for
        saas-qontract-api.yaml.

        The OPA image is rebuilt from this repo on every push (same commit
        as the main image), but saasherder only auto-resolves parameters
        literally named IMAGE_DIGEST/REPO_DIGEST via REGISTRY_IMG - it has
        no generic mechanism for a second per-commit image. So we resolve
        it here instead.

        This must not raise: unlike the other process() steps, it depends
        on the OPA image already being mirrored to quay.io, which can lag
        behind this MR by a few minutes. Any failure here would otherwise
        abort the whole MR (see MergeRequestBase.submit_to_gitlab) and
        block the unrelated bumps below. On failure we return no
        replacements - the existing pin stays in place in the caller's
        write and we retry on the next promotion.
        """
        image_uri = f"{OPA_MASTER_IMAGE}:{self.commit_sha}"
        try:
            img = Image(image_uri, timeout=IMAGE_REQUEST_TIMEOUT)
        except Exception as e:
            logging.warning(
                f"could not resolve OPA image digest for {image_uri}, "
                f"skipping OPA_IMAGE_TAG/OPA_IMAGE_DIGEST bump this cycle: {e}"
            )
            return []

        if not img:
            logging.info(
                f"no digest resolved for OPA image {image_uri}, skipping pin update"
            )
            return []

        return [
            (
                "$.resourceTemplates[?(@.name == 'qontract-api')].parameters.OPA_IMAGE_TAG",
                self.commit_sha,
            ),
            (
                "$.resourceTemplates[?(@.name == 'qontract-api')].parameters.OPA_IMAGE_DIGEST",
                img.digest,
            ),
        ]

    def process(self, gitlab_cli: GitLabApi) -> None:
        # .env
        self._process_by(
            "line_search",
            gitlab_cli=gitlab_cli,
            path=".env",
            search_text="export RECONCILE_IMAGE_TAG=",
            replace_text=f"export RECONCILE_IMAGE_TAG={self.version}",
        )

        # .gitlab-ci.yml's variables: block mirrors .env - image: is resolved
        # before any script runs, so it can't source .env at runtime.
        self._process_by(
            "line_search",
            gitlab_cli=gitlab_cli,
            path=".gitlab-ci.yml",
            search_text="  RECONCILE_IMAGE_TAG:",
            replace_text=f'  RECONCILE_IMAGE_TAG: "{self.version}"',
        )

        # resources/jenkins/global/defaults.yaml
        self._process_by(
            "line_search",
            gitlab_cli=gitlab_cli,
            path="resources/jenkins/global/defaults.yaml",
            search_text="    qontract_reconcile_image_tag: ",
            replace_text=f"    qontract_reconcile_image_tag: '{self.version}'",
        )

        # data/services/app-interface/cicd/tekton/saas-qontract-dashboards.yaml
        self._process_by(
            "json_path",
            gitlab_cli=gitlab_cli,
            path="data/services/app-interface/cicd/tekton/saas-qontract-dashboards.yaml",
            search_text="$.resourceTemplates[?(@.url == 'https://github.com/app-sre/qontract-reconcile')].targets[?(@.name == 'app-sre-observability-production')].ref",
            replace_text=self.commit_sha,
        )

        # data/services/app-interface/cicd/ci-int/saas-qontract-manager-int.yaml
        self._process_by(
            "json_path",
            gitlab_cli=gitlab_cli,
            path="data/services/app-interface/cicd/ci-int/saas-qontract-manager-int.yaml",
            search_text="$.resourceTemplates[?(@.url == 'https://github.com/app-sre/qontract-reconcile')].targets[?(@.name == 'app-interface-production')].ref",
            replace_text=self.commit_sha,
        )

        # The sre-capabilities manager's targets are identified by namespace.
        self._process_by(
            "json_path",
            gitlab_cli=gitlab_cli,
            path="data/services/sre-capabilities/cicd/saas.yaml",
            search_text=(
                "$.resourceTemplates[?(@.name == 'qontract-manager')].targets"
                "[?(@.namespace['$ref'] == "
                "'/services/sre-capabilities/namespaces/sre-capabilities-prod.appsrep09ue1.yml')].ref"
            ),
            replace_text=self.commit_sha,
        )

        # data/services/app-interface/cicd/ci-int/saas-qontract-api.yaml
        # (qontract-api-production ref bump + OPA sidecar digest pin, in one
        # read-modify-write - _process_by/_process_file_with_json_paths always
        # read from main_branch, so a second touch to this file would
        # silently clobber whichever change landed first)
        self._process_file_with_json_paths(
            gitlab_cli=gitlab_cli,
            path="data/services/app-interface/cicd/ci-int/saas-qontract-api.yaml",
            replacements=[
                (
                    "$.resourceTemplates[?(@.url == 'https://github.com/app-sre/qontract-reconcile')].targets[?(@.name == 'qontract-api-production')].ref",
                    self.commit_sha,
                ),
                *self._resolve_opa_image_pin_replacements(),
            ],
        )

        # data/services/app-interface/terraform-repo/cicd/ci-int/saas-terraform-repo.yaml
        self._process_by(
            "json_path",
            gitlab_cli=gitlab_cli,
            path="data/services/app-interface/terraform-repo/cicd/ci-int/saas-terraform-repo.yaml",
            search_text="$.resourceTemplates[?(@.name == 'terraform-repo')].targets[?(@.name == 'tf-repo-prod')].parameters.QR_IMAGE_TAG",
            replace_text=self.version,
        )

        # data/pipelines/tekton-provider-global-defaults.yaml
        self._process_by(
            "json_path",
            gitlab_cli=gitlab_cli,
            path="data/pipelines/tekton-provider-global-defaults.yaml",
            search_text="$.taskTemplates[?(@.name == 'openshift-saas-deploy')].variables.qontract_reconcile_image_tag",
            replace_text=self.version,
        )


class PromoteQontractValidator(_QontractPromotion):
    name = "promote_qontract_validator"

    @property
    def project_display_name(self) -> str:
        return "qontract-validator"

    def process(self, gitlab_cli: GitLabApi) -> None:
        self._process_by(
            "line_search",
            gitlab_cli=gitlab_cli,
            path=".env",
            search_text="export VALIDATOR_IMAGE_TAG=",
            replace_text=f"export VALIDATOR_IMAGE_TAG={self.version}",
        )

        # .gitlab-ci.yml's variables: block mirrors .env - image: is resolved
        # before any script runs, so it can't source .env at runtime.
        self._process_by(
            "line_search",
            gitlab_cli=gitlab_cli,
            path=".gitlab-ci.yml",
            search_text="  VALIDATOR_IMAGE_TAG:",
            replace_text=f'  VALIDATOR_IMAGE_TAG: "{self.version}"',
        )


class PromoteQontractServer(_QontractPromotion):
    name = "promote_qontract_server"

    @property
    def project_display_name(self) -> str:
        return "qontract-server"

    def process(self, gitlab_cli: GitLabApi) -> None:
        # .env
        self._process_by(
            "line_search",
            gitlab_cli=gitlab_cli,
            path=".env",
            search_text="export QONTRACT_SERVER_IMAGE_TAG=",
            replace_text=f"export QONTRACT_SERVER_IMAGE_TAG={self.version}",
        )

        # data/services/app-interface/cicd/tekton/saas-qontract-server.yaml
        # Both the main template and dashboard share the same file — read/write once.
        self._process_file_with_json_paths(
            gitlab_cli=gitlab_cli,
            path="data/services/app-interface/cicd/tekton/saas-qontract-server.yaml",
            replacements=[
                (
                    "$.resourceTemplates[?(@.name == 'qontract-server')].targets[?(@.name == 'app-interface-production')].ref",
                    self.commit_sha,
                ),
                (
                    "$.resourceTemplates[?(@.name == 'qontract-server dashboard')].targets[?(@.name == 'app-sre-observability-production')].ref",
                    self.commit_sha,
                ),
            ],
        )

        # data/services/app-interface/cicd/ci-int/saas-qontract-server-int.yaml
        self._process_by(
            "json_path",
            gitlab_cli=gitlab_cli,
            path="data/services/app-interface/cicd/ci-int/saas-qontract-server-int.yaml",
            search_text="$.resourceTemplates[?(@.name == 'qontract-server')].targets[?(@.name == 'app-interface-production-int')].ref",
            replace_text=self.commit_sha,
        )

        # data/services/sre-capabilities/cicd/saas.yaml
        self._process_by(
            "json_path",
            gitlab_cli=gitlab_cli,
            path="data/services/sre-capabilities/cicd/saas.yaml",
            search_text="$.resourceTemplates[?(@.name == 'qontract-server')].targets[?(@.name == 'sre-capabilities-production')].ref",
            replace_text=self.commit_sha,
        )
