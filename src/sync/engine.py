"""Diff-based sync engine orchestrating Canvas-to-Outlook synchronization."""

from __future__ import annotations

import logging
import os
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

_TRUE_VALUES = ("1", "true", "yes", "on")
_FALSE_VALUES = ("", "0", "false", "no", "off")


def batching_disabled() -> bool:
    """Read LMSSYNC_NO_BATCH as an on/off switch.

    1/true/yes/on (any case) turn batching OFF; unset, empty, 0/false/no/off leave it ON.
    Any other value is treated as "off" with a warning, so a typo falls back to the old path.
    """
    value = os.environ.get("LMSSYNC_NO_BATCH", "").strip().lower()
    if value in _FALSE_VALUES:
        return False
    if value not in _TRUE_VALUES:
        logger.warning(f"Unrecognised LMSSYNC_NO_BATCH={value!r}; treating it as set (batching off)")
    return True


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
        settle_waits: tuple[float, ...] = (1.0, 2.0, 4.0, 8.0),
        max_unknown_before_serial: int = 5,
    ):
        self.canvas = canvas_client
        self.outlook = outlook_client
        self.state_store = state_store
        self.task_list_name = task_list_name
        self.dry_run = dry_run
        self.max_retries = max_retries
        self.retry_delay = retry_delay
        self.batch_size = max(1, batch_size)
        self.settle_waits = settle_waits
        self.max_unknown_before_serial = max_unknown_before_serial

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
        batch_created, batch_failed = self._create_new_tasks_in_batches(
            assignments, states_by_key
        )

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
                if key in batch_created:
                    batch_created.discard(key)
                    stats.created += 1
                    continue
                if key in batch_failed:
                    error = batch_failed.pop(key)
                    logger.error(f"Error processing assignment {key}: {error}")
                    stats.errors += 1
                    self._errors.append(
                        SyncError(
                            assignment_key=key,
                            error_type=type(error).__name__,
                            message=str(error),
                        )
                    )
                    continue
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

    def _build_task(self, assignment: Assignment) -> OutlookTask:
        metadata = CanvasTaskMetadata(
            canvas_course_id=assignment.course_id,
            canvas_assignment_id=assignment.id,
            canvas_url=assignment.html_url,
        )
        return OutlookTask(
            title=assignment.display_title,
            body_content=metadata.to_body_content(),
            due_date=assignment.normalized_due_date,
            status=TaskStatus.COMPLETED if assignment.is_submitted else TaskStatus.NOT_STARTED,
        )

    def _new_state(self, assignment: Assignment, task_id: str) -> SyncState:
        due_date = assignment.normalized_due_date
        return SyncState(
            canvas_course_id=assignment.course_id,
            canvas_assignment_id=assignment.id,
            outlook_task_id=task_id,
            last_seen_submission_state="submitted" if assignment.is_submitted else "not_submitted",
            last_seen_due_date=due_date.isoformat() if due_date else None,
            last_seen_title=assignment.display_title,
            is_archived=False,
        )

    def _create_new_tasks_in_batches(
        self,
        assignments: list[Assignment],
        states_by_key: dict[tuple[int, int], SyncState],
    ) -> tuple[set[tuple[int, int]], dict[tuple[int, int], Exception]]:
        """Create every brand-new task through Graph $batch before the main loop.

        Every task body carries its Canvas ids, which doubles as an idempotency
        marker. So before creating anything (even a single task) the task list is
        read back, and tasks that already exist for a "new" assignment (left
        behind by a run that died between the Graph response and the state save)
        are adopted into the state store instead of being created again. State is
        saved after each batch in one transaction. When the outcome of an item is
        unknown (connection dropped, timeout, whole-request failure, item 5xx, no
        reply for the item) nothing is resent blindly. Such items are collected
        across all batches and settled together once, after the last batch: one
        wait schedule and one set of list reads however many batches had trouble.
        Settling reads the list back, waiting and re-reading until the count
        stops changing; items found are adopted, items not found are created
        once, and items whose outcome is still uncertain are left for the next
        sync. If batching misbehaves (a whole request fails, or more than
        max_unknown_before_serial items had an unknown outcome) the rest of the
        run falls back to one POST per task.

        Returns the keys created here and the keys that failed for good; the main
        loop counts them and skips them.
        """
        created: set[tuple[int, int]] = set()
        failed: dict[tuple[int, int], Exception] = {}
        batch_create = getattr(self.outlook, "create_tasks_batch", None)
        if batch_create is None or self.dry_run:
            return created, failed
        if batching_disabled():
            logger.info("LMSSYNC_NO_BATCH is set; creating tasks one by one")
            return created, failed

        new_assignments: list[Assignment] = []
        seen: set[tuple[int, int]] = set()
        for assignment in assignments:
            key = assignment.unique_key
            if key not in seen and compute_diff(assignment, states_by_key.get(key)).is_new:
                new_assignments.append(assignment)
            seen.add(key)
        if not new_assignments:
            return created, failed

        try:
            adopted = self._find_existing_tasks(new_assignments)
        except GraphAPIError as e:
            logger.warning(f"Could not read back the task list, creating tasks one by one: {e}")
            return created, failed
        if adopted:
            logger.info(f"Adopting {len(adopted)} tasks left over from an interrupted sync")
            self._save_states(
                [self._adopted_state(a, adopted[a.unique_key]) for a in new_assignments
                 if a.unique_key in adopted],
                states_by_key,
            )
            new_assignments = [a for a in new_assignments if a.unique_key not in adopted]
        if len(new_assignments) < 2:
            return created, failed  # not worth a batch; the main loop creates a lone task

        size = getattr(self.outlook, "BATCH_LIMIT", 20)
        unknown: list[Assignment] = []
        for start in range(0, len(new_assignments), size):
            chunk = new_assignments[start : start + size]
            tasks = [self._build_task(a) for a in chunk]
            outcomes: list[object]
            whole_request_failed = False
            try:
                outcomes = list(batch_create(self._task_list_id, tasks))
            except GraphAPIError as e:
                if getattr(e, "status_code", None) in (401, 403):
                    # Auth failure: fail fast, nothing was created, no point sending more batches.
                    for a in new_assignments[start:]:
                        failed[a.unique_key] = e
                    break
                outcomes = [e] * len(chunk)
                whole_request_failed = True

            new_states: list[SyncState] = []
            for assignment, outcome in zip(chunk, outcomes, strict=True):
                if isinstance(outcome, OutlookTask):
                    new_states.append(self._new_state(assignment, str(outcome.id)))
                    continue
                status = getattr(outcome, "status_code", None)
                if whole_request_failed or status is None or status >= 500:
                    unknown.append(assignment)
                else:
                    failed[assignment.unique_key] = outcome  # type: ignore[assignment]

            # Save what the response confirmed before anything else can go wrong.
            created.update(self._save_states(new_states, states_by_key))

            if whole_request_failed:
                logger.warning("Batch request failed; creating the remaining tasks one by one")
                break
            if len(unknown) > self.max_unknown_before_serial:
                logger.warning(
                    f"{len(unknown)} tasks with an unknown outcome; "
                    "creating the remaining tasks one by one"
                )
                break

        if unknown:
            created.update(self._settle_unknown(unknown, states_by_key, failed))
        return created, failed

    def _settle_unknown(
        self,
        unknown: list[Assignment],
        states_by_key: dict[tuple[int, int], SyncState],
        failed: dict[tuple[int, int], Exception],
    ) -> set[tuple[int, int]]:
        """Resolve tasks whose creation outcome is unknown: adopt, else create singly, else defer."""
        try:
            existing, settled = self._read_back_until_stable(unknown)
        except GraphAPIError as e:
            # Cannot tell whether these exist; creating again could duplicate them.
            logger.error(f"Could not verify {len(unknown)} tasks after a failed batch: {e}")
            for assignment in unknown:
                failed[assignment.unique_key] = e
            return set()
        states: list[SyncState] = []
        for assignment in unknown:
            task = existing.get(assignment.unique_key)
            try:
                if task is not None:
                    states.append(self._adopted_state(assignment, task))
                elif settled:
                    states.append(self._new_state(assignment, self._create_task_id(assignment)))
                else:
                    failed[assignment.unique_key] = GraphAPIError(
                        "Outcome of the create is still unknown; left for the next sync"
                    )
            except Exception as e:
                failed[assignment.unique_key] = e
        return self._save_states(states, states_by_key)

    def _read_back_until_stable(
        self, assignments: list[Assignment]
    ) -> tuple[dict[tuple[int, int], OutlookTask], bool]:
        """Read the list back until every task shows up or the count stops changing.

        A gateway timeout can leave the backend applying items after the reply, so
        one read right away may see only some of them. Re-reads wait settle_waits
        in turn; two re-reads in a row with the same count mean it has settled.
        Returns the tasks found and whether the answer can be trusted: False means
        the count was still moving when the wait budget ran out.
        """
        found = self._find_existing_tasks(assignments)
        if len(found) == len(assignments):
            return found, True
        unchanged = 0
        for wait in self.settle_waits:
            time.sleep(wait)
            previous = len(found)
            found = self._find_existing_tasks(assignments)
            if len(found) == len(assignments):
                return found, True
            unchanged = unchanged + 1 if len(found) == previous else 0
            if unchanged >= 2:
                return found, True
        logger.warning(
            f"Task list still changing after a failed batch ({len(found)}/{len(assignments)} found); "
            "leaving the rest for the next sync"
        )
        return found, False

    def _save_states(
        self,
        states: list[SyncState],
        states_by_key: dict[tuple[int, int], SyncState],
    ) -> set[tuple[int, int]]:
        keys: set[tuple[int, int]] = set()
        for saved in self.state_store.save_many(states):
            states_by_key[saved.unique_key] = saved
            keys.add(saved.unique_key)
        return keys

    @staticmethod
    def _adopted_state(assignment: Assignment, task: OutlookTask) -> SyncState:
        """State for a task that already exists, built so the next diff only fixes real drift.

        Title and due date come from the task, so differences get corrected. The submission
        state is the Canvas one when the task is already completed: the user (or an earlier
        run) completed it, and it must stay completed even if Canvas shows no submission.
        An open task is recorded as not submitted, so a submitted assignment completes it.
        """
        submitted = task.is_completed and assignment.is_submitted
        return SyncState(
            canvas_course_id=assignment.course_id,
            canvas_assignment_id=assignment.id,
            outlook_task_id=str(task.id),
            last_seen_submission_state="submitted" if submitted else "not_submitted",
            last_seen_due_date=task.due_date.isoformat() if task.due_date else None,
            last_seen_title=task.title,
            is_archived=False,
        )

    def _create_task_id(self, assignment: Assignment) -> str:
        created_task = self._retry_operation(
            lambda: self.outlook.create_task(self._task_list_id, self._build_task(assignment)),
            f"create task {assignment.display_title}",
        )
        return str(created_task.id)

    def _find_existing_tasks(self, assignments: list[Assignment]) -> dict[tuple[int, int], OutlookTask]:
        """Tasks already in the list for these assignments (matched on body metadata)."""
        wanted = {a.unique_key for a in assignments}
        found: dict[tuple[int, int], OutlookTask] = {}
        for task in self.outlook.get_tasks(str(self._task_list_id)):
            meta = CanvasTaskMetadata.from_body_content(task.body_content or "")
            if meta is None or not task.id:
                continue
            key = (meta.canvas_course_id, meta.canvas_assignment_id)
            if key in wanted and key not in found:
                found[key] = task
        return found

    def _create_task(self, assignment: Assignment, *, save: bool = True) -> SyncState:
        new_state = self._new_state(assignment, self._create_task_id(assignment))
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
