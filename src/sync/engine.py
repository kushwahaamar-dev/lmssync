"""Diff-based sync engine orchestrating Canvas-to-Outlook synchronization."""

from __future__ import annotations

import logging
import time
from dataclasses import dataclass
from typing import TYPE_CHECKING, Optional

from ..canvas.models import Assignment, CanvasAPIError
from ..outlook.models import CanvasTaskMetadata, GraphAPIError, OutlookTask, TaskStatus
from ..storage.models import SyncState
from ..storage.state_store import StateStore
from .diff import ChangeType, DiffResult, compute_deleted_assignments, compute_diff

if TYPE_CHECKING:
    from ..canvas.client import CanvasClient
    from ..outlook.client import OutlookClient

logger = logging.getLogger(__name__)


@dataclass
class SyncStats:
    """Statistics from a sync run."""

    total_assignments: int = 0
    created: int = 0
    updated: int = 0
    completed: int = 0
    reopened: int = 0
    archived: int = 0
    skipped: int = 0
    errors: int = 0

    def __str__(self) -> str:
        return (
            f"Sync complete: {self.total_assignments} assignments, "
            f"{self.created} created, {self.updated} updated, "
            f"{self.completed} completed, {self.reopened} reopened, "
            f"{self.archived} archived, {self.skipped} skipped, "
            f"{self.errors} errors"
        )


@dataclass
class SyncError:
    """Represents an error during sync."""

    assignment_key: tuple[int, int]
    error_type: str
    message: str
    recoverable: bool = True


class SyncEngine:
    """Orchestrates idempotent synchronization between Canvas and Outlook."""

    def __init__(
        self,
        canvas_client: CanvasClient,
        outlook_client: OutlookClient,
        state_store: StateStore,
        task_list_name: str = "Canvas Assignments",
        dry_run: bool = False,
        max_retries: int = 3,
        retry_delay: float = 1.0,
        batch_size: int = 50,
    ):
        self.canvas = canvas_client
        self.outlook = outlook_client
        self.state_store = state_store
        self.task_list_name = task_list_name
        self.dry_run = dry_run
        self.max_retries = max_retries
        self.retry_delay = retry_delay
        self.batch_size = max(1, batch_size)

        self._task_list_id: Optional[str] = None
        self._errors: list[SyncError] = []

    def sync(self) -> SyncStats:
        """Execute full synchronization."""
        stats = SyncStats()
        self._errors = []

        if self.dry_run:
            logger.info("DRY RUN MODE - No changes will be made")

        try:
            assignments = self.canvas.get_all_assignments()
            stats.total_assignments = len(assignments)
        except CanvasAPIError as e:
            logger.error(f"Failed to fetch Canvas assignments: {e}")
            raise

        try:
            task_list = self.outlook.get_or_create_task_list(self.task_list_name)
            self._task_list_id = task_list.id
        except GraphAPIError as e:
            logger.error(f"Failed to get/create task list: {e}")
            raise

        # Bulk-load stored state once to avoid N point queries
        states_by_key = self.state_store.get_all_map(include_archived=True)
        pending_saves: list[SyncState] = []
        current_keys: set[tuple[int, int]] = set()

        def flush_saves() -> None:
            if pending_saves:
                saved = self.state_store.save_many(pending_saves)
                for s in saved:
                    states_by_key[s.unique_key] = s
                pending_saves.clear()

        try:
            for assignment in assignments:
                key = assignment.unique_key
                current_keys.add(key)
                try:
                    result, new_state = self._process_assignment(
                        assignment,
                        state=states_by_key.get(key),
                        defer_save=True,
                    )
                    if new_state is not None:
                        states_by_key[key] = new_state
                        pending_saves.append(new_state)
                        if len(pending_saves) >= self.batch_size:
                            flush_saves()
                    self._update_stats(stats, result)
                except Exception as e:
                    logger.error(f"Error processing assignment {key}: {e}", exc_info=True)
                    stats.errors += 1
                    self._errors.append(
                        SyncError(
                            assignment_key=key,
                            error_type=type(e).__name__,
                            message=str(e),
                        )
                    )
        finally:
            flush_saves()

        try:
            synced_keys = {
                k
                for k, s in states_by_key.items()
                if s.outlook_task_id is not None and not s.is_archived
            }
            stats.archived = self._archive_deleted_assignments(current_keys, synced_keys)
        except Exception as e:
            logger.error(f"Error archiving deleted assignments: {e}", exc_info=True)
            stats.errors += 1

        logger.info(str(stats))
        return stats

    def _process_assignment(
        self,
        assignment: Assignment,
        state: Optional[SyncState] = None,
        *,
        defer_save: bool = False,
    ) -> tuple[DiffResult, Optional[SyncState]]:
        if not defer_save and state is None:
            state = self.state_store.get(assignment.course_id, assignment.id)

        diff = compute_diff(assignment, state)
        if not diff.needs_update or self.dry_run:
            return diff, None

        if diff.is_new:
            new_state = self._create_task(assignment, save=not defer_save)
        else:
            new_state = self._update_task(assignment, diff, state, save=not defer_save)
        return diff, new_state

    def _create_task(self, assignment: Assignment, *, save: bool = True) -> SyncState:
        metadata = CanvasTaskMetadata(
            canvas_course_id=assignment.course_id,
            canvas_assignment_id=assignment.id,
            canvas_url=assignment.html_url,
        )
        due_date = assignment.normalized_due_date
        task = OutlookTask(
            title=assignment.display_title,
            body_content=metadata.to_body_content(),
            due_date=due_date,
            status=TaskStatus.COMPLETED if assignment.is_submitted else TaskStatus.NOT_STARTED,
        )
        created_task = self._retry_operation(
            lambda: self.outlook.create_task(self._task_list_id, task),
            f"create task {assignment.display_title}",
        )
        new_state = SyncState(
            canvas_course_id=assignment.course_id,
            canvas_assignment_id=assignment.id,
            outlook_task_id=created_task.id,
            last_seen_submission_state="submitted" if assignment.is_submitted else "not_submitted",
            last_seen_due_date=due_date.isoformat() if due_date else None,
            last_seen_title=assignment.display_title,
            is_archived=False,
        )
        return self.state_store.save(new_state) if save else new_state

    def _update_task(
        self,
        assignment: Assignment,
        diff: DiffResult,
        state: SyncState,
        *,
        save: bool = True,
    ) -> Optional[SyncState]:
        updates: dict = {}
        if ChangeType.SUBMITTED in diff.changes:
            updates["status"] = TaskStatus.COMPLETED
        elif ChangeType.UNSUBMITTED in diff.changes:
            updates["status"] = TaskStatus.NOT_STARTED

        if ChangeType.DUE_DATE_CHANGED in diff.changes:
            updates["due_date"] = diff.new_due_date

        if ChangeType.TITLE_CHANGED in diff.changes:
            updates["title"] = diff.new_title

        if updates:
            self._retry_operation(
                lambda: self.outlook.update_task(
                    self._task_list_id,
                    state.outlook_task_id,
                    updates,
                ),
                f"update task {assignment.display_title}",
            )
        elif ChangeType.UNARCHIVED not in diff.changes:
            return None

        new_due_str = (
            diff.new_due_date.isoformat() if diff.new_due_date is not None else None
        ) if ChangeType.DUE_DATE_CHANGED in diff.changes else state.last_seen_due_date
        new_title = (
            diff.new_title if ChangeType.TITLE_CHANGED in diff.changes else state.last_seen_title
        )

        new_state = SyncState(
            canvas_course_id=assignment.course_id,
            canvas_assignment_id=assignment.id,
            outlook_task_id=state.outlook_task_id,
            last_seen_submission_state=diff.new_submission_state or state.last_seen_submission_state,
            last_seen_due_date=new_due_str,
            last_seen_title=new_title,
            is_archived=False,
            created_at=state.created_at,
        )
        return self.state_store.save(new_state) if save else new_state

    def _archive_deleted_assignments(
        self,
        current_keys: set[tuple[int, int]],
        synced_keys: Optional[set[tuple[int, int]]] = None,
    ) -> int:
        if synced_keys is None:
            synced_keys = self.state_store.get_synced_assignment_keys()
        deleted_keys = compute_deleted_assignments(current_keys, synced_keys)
        if not deleted_keys or self.dry_run:
            return 0
        return self.state_store.archive_many(deleted_keys)

    @staticmethod
    def _update_stats(stats: SyncStats, diff: DiffResult) -> None:
        if ChangeType.NO_CHANGE in diff.changes:
            stats.skipped += 1
        elif ChangeType.NEW_ASSIGNMENT in diff.changes:
            stats.created += 1
        else:
            if ChangeType.SUBMITTED in diff.changes:
                stats.completed += 1
            if ChangeType.UNSUBMITTED in diff.changes:
                stats.reopened += 1
            if (
                ChangeType.DUE_DATE_CHANGED in diff.changes
                or ChangeType.TITLE_CHANGED in diff.changes
                or ChangeType.UNARCHIVED in diff.changes
            ):
                stats.updated += 1

    def _retry_operation(self, operation, description: str):
        last_error = None
        for attempt in range(self.max_retries):
            try:
                return operation()
            except (GraphAPIError, CanvasAPIError) as e:
                last_error = e
                if getattr(e, "status_code", None) in (401, 403):
                    raise
                if attempt < self.max_retries - 1:
                    delay = self.retry_delay * (2 ** attempt)
                    logger.warning(
                        f"Retry {attempt + 1}/{self.max_retries} for {description}: {e}. "
                        f"Waiting {delay}s..."
                    )
                    time.sleep(delay)
        raise last_error

    @property
    def errors(self) -> list[SyncError]:
        return self._errors.copy()
