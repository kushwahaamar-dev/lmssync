"""Unit tests for diff computation logic."""

from datetime import date, datetime, timezone

import pytest

from src.canvas.models import Assignment, Submission
from src.storage.models import SyncState
from src.sync.diff import ChangeType, DiffResult, compute_deleted_assignments, compute_diff


class TestChangeType:
    """Tests for ChangeType enum."""

    def test_change_types_exist(self):
        """All expected change types are defined."""
        assert ChangeType.NO_CHANGE is not None
        assert ChangeType.NEW_ASSIGNMENT is not None
        assert ChangeType.SUBMITTED is not None
        assert ChangeType.UNSUBMITTED is not None
        assert ChangeType.DUE_DATE_CHANGED is not None
        assert ChangeType.TITLE_CHANGED is not None
        assert ChangeType.UNARCHIVED is not None
        assert ChangeType.DELETED is not None


class TestDiffResult:
    """Tests for DiffResult dataclass."""

    @pytest.fixture
    def sample_assignment(self) -> Assignment:
        return Assignment(
            id=1,
            course_id=10,
            course_name="CS101",
            name="HW 1",
            description=None,
            due_at=None,
            html_url="",
            points_possible=None,
        )

    def test_needs_update_for_new_assignment(self, sample_assignment: Assignment):
        """NEW_ASSIGNMENT requires update and sets is_new."""
        diff = DiffResult(
            assignment=sample_assignment,
            state=None,
            changes=[ChangeType.NEW_ASSIGNMENT],
        )
        assert diff.is_new is True
        assert diff.needs_update is True

    def test_no_update_for_no_change(self, sample_assignment: Assignment):
        """NO_CHANGE does not require update."""
        diff = DiffResult(
            assignment=sample_assignment,
            state=None,
            changes=[ChangeType.NO_CHANGE],
        )
        assert diff.is_new is False
        assert diff.needs_update is False


class TestComputeDiff:
    """Tests for compute_diff function."""

    @pytest.fixture
    def base_assignment(self) -> Assignment:
        """Create base assignment for testing."""
        return Assignment(
            id=67890,
            course_id=12345,
            course_name="CS101",
            name="Test Assignment",
            description=None,
            due_at=datetime(2026, 1, 20, 23, 59, 0, tzinfo=timezone.utc),
            html_url="https://canvas.example.com/assignments/67890",
            points_possible=100.0,
            submission=Submission(
                assignment_id=67890,
                submitted_at=None,
                workflow_state="unsubmitted",
            ),
            published=True,
        )

    def test_new_assignment_returns_new(self, base_assignment: Assignment):
        """New assignment with no stored state returns NEW_ASSIGNMENT."""
        diff = compute_diff(assignment=base_assignment, state=None)

        assert diff.changes == [ChangeType.NEW_ASSIGNMENT]
        assert diff.is_new is True
        assert diff.needs_update is True
        assert diff.new_due_date == date(2026, 1, 20)
        assert diff.new_title == "[CS101] Test Assignment"

    def test_no_change_when_identical(self, base_assignment: Assignment):
        """NO_CHANGE when assignment matches stored state."""
        stored = SyncState(
            canvas_course_id=12345,
            canvas_assignment_id=67890,
            outlook_task_id="task-123",
            last_seen_submission_state="not_submitted",
            last_seen_due_date="2026-01-20",
            last_seen_title="[CS101] Test Assignment",
        )

        diff = compute_diff(assignment=base_assignment, state=stored)

        assert diff.changes == [ChangeType.NO_CHANGE]
        assert diff.needs_update is False

    def test_submission_change_detected(self):
        """Submission state change detection."""
        submitted_assignment = Assignment(
            id=67890,
            course_id=12345,
            course_name="CS101",
            name="Test Assignment",
            description=None,
            due_at=datetime(2026, 1, 20, 23, 59, 0, tzinfo=timezone.utc),
            html_url="https://canvas.example.com/assignments/67890",
            points_possible=100.0,
            submission=Submission(
                assignment_id=67890,
                submitted_at=datetime(2026, 1, 18, 10, 0, 0, tzinfo=timezone.utc),
                workflow_state="submitted",
            ),
            published=True,
        )

        stored = SyncState(
            canvas_course_id=12345,
            canvas_assignment_id=67890,
            outlook_task_id="task-123",
            last_seen_submission_state="not_submitted",
            last_seen_due_date="2026-01-20",
            last_seen_title="[CS101] Test Assignment",
        )

        diff = compute_diff(assignment=submitted_assignment, state=stored)

        assert diff.changes == [ChangeType.SUBMITTED]
        assert diff.needs_update is True
        assert diff.needs_completion_change is True
        assert diff.new_submission_state == "submitted"

    def test_due_date_change_detected(self, base_assignment: Assignment):
        """Due date change detection."""
        stored = SyncState(
            canvas_course_id=12345,
            canvas_assignment_id=67890,
            outlook_task_id="task-123",
            last_seen_submission_state="not_submitted",
            last_seen_due_date="2026-01-15",
            last_seen_title="[CS101] Test Assignment",
        )

        diff = compute_diff(assignment=base_assignment, state=stored)

        assert diff.changes == [ChangeType.DUE_DATE_CHANGED]
        assert diff.new_due_date == date(2026, 1, 20)

    def test_title_change_detected(self, base_assignment: Assignment):
        """Title change detection."""
        stored = SyncState(
            canvas_course_id=12345,
            canvas_assignment_id=67890,
            outlook_task_id="task-123",
            last_seen_submission_state="not_submitted",
            last_seen_due_date="2026-01-20",
            last_seen_title="[CS101] Old Title",
        )

        diff = compute_diff(assignment=base_assignment, state=stored)

        assert diff.changes == [ChangeType.TITLE_CHANGED]
        assert diff.new_title == "[CS101] Test Assignment"

    def test_reopen_when_unsubmitted_again(self):
        """UNSUBMITTED when submission removed."""
        assignment = Assignment(
            id=67890,
            course_id=12345,
            course_name="CS101",
            name="Test Assignment",
            description=None,
            due_at=None,
            html_url="",
            points_possible=None,
            submission=Submission(
                assignment_id=67890,
                submitted_at=None,
                workflow_state="unsubmitted",
            ),
        )

        stored = SyncState(
            canvas_course_id=12345,
            canvas_assignment_id=67890,
            outlook_task_id="task-123",
            last_seen_submission_state="submitted",
            last_seen_due_date=None,
            last_seen_title="[CS101] Test Assignment",
        )

        diff = compute_diff(assignment=assignment, state=stored)

        assert diff.changes == [ChangeType.UNSUBMITTED]
        assert diff.needs_update is True
        assert diff.needs_completion_change is True
        assert diff.new_submission_state == "not_submitted"

    def test_unarchived_detected(self, base_assignment: Assignment):
        """Reappearing archived assignment emits UNARCHIVED."""
        stored = SyncState(
            canvas_course_id=12345,
            canvas_assignment_id=67890,
            outlook_task_id="task-123",
            last_seen_submission_state="not_submitted",
            last_seen_due_date="2026-01-20",
            last_seen_title="[CS101] Test Assignment",
            is_archived=True,
        )

        diff = compute_diff(assignment=base_assignment, state=stored)
        assert diff.changes == [ChangeType.UNARCHIVED]
        assert diff.needs_update is True

    def test_compute_deleted_assignments(self):
        """Deleted assignments are synced keys absent from current Canvas keys."""
        current = {(1, 10), (1, 20)}
        synced = {(1, 10), (1, 30), (2, 40)}
        assert compute_deleted_assignments(current, synced) == {(1, 30), (2, 40)}
