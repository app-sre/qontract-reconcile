"""FastAPI router for gitlab-owners reconciliation."""

from __future__ import annotations

from typing import Annotated

from fastapi import APIRouter, Query, Request, status

from qontract_api.config import settings
from qontract_api.dependencies import UserDep
from qontract_api.integrations.gitlab_owners.schemas import (
    GitlabOwnersReconcileRequest,
    GitlabOwnersTaskResponse,
    GitlabOwnersTaskResult,
)
from qontract_api.integrations.gitlab_owners.tasks import (
    reconcile_gitlab_owners_task,
)
from qontract_api.logger import get_logger
from qontract_api.models import TaskStatus
from qontract_api.tasks import (
    get_celery_task_result,
    queue_for,
    wait_for_task_completion,
)

logger = get_logger(__name__)

router = APIRouter(prefix="/gitlab-owners")


@router.post(
    "/reconcile",
    status_code=status.HTTP_202_ACCEPTED,
    operation_id="gitlab-owners",
)
def gitlab_owners(
    reconcile_request: GitlabOwnersReconcileRequest,
    current_user: UserDep,  # ruff: ignore[unused-function-argument]
    request: Request,
) -> GitlabOwnersTaskResponse:
    """Queue a gitlab-owners reconciliation task."""
    reconcile_gitlab_owners_task.apply_async(
        task_id=request.state.request_id,
        queue=queue_for(dry_run=reconcile_request.dry_run),
        kwargs={
            "instances": reconcile_request.instances,
            "dry_run": reconcile_request.dry_run,
        },
    )

    return GitlabOwnersTaskResponse(
        id=request.state.request_id,
        status=TaskStatus.PENDING,
        status_url=str(
            request.url_for(
                "gitlab_owners_task_status", task_id=request.state.request_id
            )
        ),
    )


@router.get(
    "/reconcile/{task_id}",
    operation_id="gitlab-owners-task-status",
)
async def gitlab_owners_task_status(
    task_id: str,
    current_user: UserDep,  # ruff: ignore[unused-function-argument]
    timeout: Annotated[
        int | None,
        Query(
            ge=1,
            le=settings.api_task_max_timeout,
            description=(
                "Optional: block up to N seconds for completion. "
                "Omit for immediate status check."
            ),
        ),
    ] = settings.api_task_default_timeout,
) -> GitlabOwnersTaskResult:
    """Retrieve a gitlab-owners reconciliation result."""
    return await wait_for_task_completion(
        get_task_status=lambda: get_celery_task_result(task_id, GitlabOwnersTaskResult),
        timeout_seconds=timeout,
    )
