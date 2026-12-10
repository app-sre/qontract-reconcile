"""Celery tasks for gitlab-owners reconciliation."""

from __future__ import annotations

import time
from typing import TYPE_CHECKING, Any

from qontract_utils.events import Event

from qontract_api.cache.factory import get_cache
from qontract_api.config import settings
from qontract_api.event_manager import get_event_manager
from qontract_api.integrations.gitlab_owners.domain import (
    validate_supported_instance_count,
)
from qontract_api.integrations.gitlab_owners.schemas import (
    GitlabOwnersErrorEvent,
    GitlabOwnersTaskResult,
)
from qontract_api.integrations.gitlab_owners.service import GitlabOwnersService
from qontract_api.logger import get_logger
from qontract_api.models import TaskStatus
from qontract_api.secret_manager._factory import get_secret_manager
from qontract_api.tasks import celery_app, deduplicated_task

if TYPE_CHECKING:
    from celery import Task

    from qontract_api.integrations.gitlab_owners.domain import (
        GitlabOwnersInstanceConfig,
    )

logger = get_logger(__name__)


def generate_lock_key(
    _self: Task, instances: list[GitlabOwnersInstanceConfig], **_: Any
) -> str:
    """Serialize production runs that share a GitLab instance.

    The client enforces one instance per run. Locking by instance prevents
    overlapping repository sets from writing to the same merge request at the
    same time.
    """
    return ",".join(sorted({instance.lock_key() for instance in instances}))


def _build_service() -> GitlabOwnersService:
    cache = get_cache()
    secret_manager = get_secret_manager(cache=cache)
    return GitlabOwnersService(
        secret_manager=secret_manager,
        cache=cache,
        settings=settings,
    )


@celery_app.task(bind=True, name="gitlab-owners.reconcile", acks_late=True)
@deduplicated_task(lock_key_fn=generate_lock_key, timeout=1800)
def reconcile_gitlab_owners_task(
    self: Any,
    instances: list[GitlabOwnersInstanceConfig],
    *,
    dry_run: bool = True,
) -> GitlabOwnersTaskResult:
    """Reconcile GitLab OWNERS approvals (background task)."""
    request_id = self.request.id
    start_time = time.monotonic()
    event_manager = None

    try:
        event_manager = get_event_manager()
        validate_supported_instance_count(instances)
        service = _build_service()
        result = service.reconcile(instances=instances, dry_run=dry_run)
    except Exception as err:
        logger.exception(f"Task {request_id} failed with error")
        result = GitlabOwnersTaskResult(
            status=TaskStatus.FAILED,
            actions=[],
            applied_count=0,
            errors=[f"Unexpected error: {err}"],
        )

    duration_seconds = time.monotonic() - start_time
    logger.info(
        f"Task {request_id} completed",
        status=result.status,
        total_actions=len(result.actions),
        applied_count=result.applied_count,
        errors=result.errors,
        duration_seconds=round(duration_seconds, 2),
    )

    if not dry_run and event_manager:
        events = [
            *(
                Event(
                    source=__name__,
                    type=f"qontract-api.gitlab-owners.{action.action_type}",
                    data=action.model_dump(mode="json"),
                    datacontenttype="application/json",
                )
                for action in result.applied_actions
            ),
            *(
                Event(
                    source=__name__,
                    type="qontract-api.gitlab-owners.error",
                    data=GitlabOwnersErrorEvent(error=error).model_dump(mode="json"),
                    datacontenttype="application/json",
                )
                for error in result.errors
            ),
        ]
        for event in events:
            try:
                event_manager.publish_event(event)
            except Exception:
                logger.exception(f"Task {request_id} failed to publish event")

    return result
