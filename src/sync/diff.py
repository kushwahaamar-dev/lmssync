"""Diff detection for comparing Canvas assignments against stored sync state."""

from dataclasses import dataclass, field
from datetime import date
from enum import Enum, auto
from typing import Optional

from ..canvas.models import Assignment
from ..storage.models import SyncState


class ChangeType(Enum):
    """Types of changes detected between Canvas and stored state."""

    NEW_ASSIGNMENT = auto()
    SUBMITTED = auto()
    UNSUBMITTED = auto()
    DUE_DATE_CHANGED = auto()
    TITLE_CHANGED = auto()
    UNARCHIVED = auto()
    DELETED = auto()
    NO_CHANGE = auto()


@dataclass
class DiffResult:
    """Result of comparing a Canvas assignment against stored state."""

    assignment: Assignment
    state: Optional[SyncState]
    changes: list[ChangeType] = field(default_factory=list)
    new_title: Optional[str] = None
    new_due_date: Optional[date] = None
    new_submission_state: Optional[str] = None

    @property
    def is_new(self) -> bool:
        return ChangeType.NEW_ASSIGNMENT in self.changes

    @property
    def needs_update(self) -> bool:
        return bool(self.changes) and ChangeType.NO_CHANGE not in self.changes

    @property
    def needs_completion_change(self) -> bool:
        return ChangeType.SUBMITTED in self.changes or ChangeType.UNSUBMITTED in self.changes

    def __repr__(self) -> str:
        return f"DiffResult(assignment={self.assignment.unique_key}, changes={[c.name for c in self.changes]})"


def compute_diff(assignment: Assignment, state: Optional[SyncState]) -> DiffResult:
    """Compute the diff between a Canvas assignment and stored state."""
    current_due = assignment.normalized_due_date
    current_title = assignment.display_title
    current_submitted = assignment.is_submitted

    if state is None or state.outlook_task_id is None:
        return DiffResult(
            assignment=assignment,
            state=state,
            changes=[ChangeType.NEW_ASSIGNMENT],
            new_title=current_title,
            new_due_date=current_due,
            new_submission_state="submitted" if current_submitted else "not_submitted",
        )

    changes: list[ChangeType] = []
    new_submission_state: Optional[str] = None
    new_due_date: Optional[date] = None
    new_title: Optional[str] = None

    if state.is_archived:
        changes.append(ChangeType.UNARCHIVED)

    if current_submitted and not state.was_submitted:
        changes.append(ChangeType.SUBMITTED)
        new_submission_state = "submitted"
    elif not current_submitted and state.was_submitted:
        changes.append(ChangeType.UNSUBMITTED)
        new_submission_state = "not_submitted"

    if current_due != state.due_date_as_date:
        changes.append(ChangeType.DUE_DATE_CHANGED)
        new_due_date = current_due

    if current_title != state.last_seen_title:
        changes.append(ChangeType.TITLE_CHANGED)
        new_title = current_title

    if not changes:
        changes.append(ChangeType.NO_CHANGE)

    return DiffResult(
        assignment=assignment,
        state=state,
        changes=changes,
        new_title=new_title,
        new_due_date=new_due_date,
        new_submission_state=new_submission_state,
    )


def compute_deleted_assignments(
    current_assignment_keys: set[tuple[int, int]],
    synced_assignment_keys: set[tuple[int, int]],
) -> set[tuple[int, int]]:
    """Return synced assignment keys that no longer exist in Canvas."""
    return synced_assignment_keys - current_assignment_keys
