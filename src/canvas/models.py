"""Canvas LMS data models. All IDs are positive integers forming primary identity."""

import re
from dataclasses import dataclass
from datetime import date, datetime, timezone
from typing import Optional


class CanvasAPIError(Exception):
    """Raised when Canvas API returns an error."""

    def __init__(
        self,
        message: str,
        status_code: Optional[int] = None,
        response: Optional[dict] = None,
    ):
        super().__init__(message)
        self.status_code = status_code
        self.response = response


def parse_iso_datetime(value: Optional[str]) -> Optional[datetime]:
    """Parse an ISO-8601 datetime string (handling trailing 'Z')."""
    if not value:
        return None
    if value.endswith("Z"):
        value = value[:-1] + "+00:00"
    # Graph sends 7 fractional digits; fromisoformat on 3.10 takes only 3 or 6.
    value = re.sub(r"(\.\d{6})\d+", r"\1", value)
    return datetime.fromisoformat(value)


def normalize_due_date(due_at: Optional[datetime]) -> Optional[date]:
    """Convert a due_at datetime to a canonical UTC calendar date."""
    if due_at is None:
        return None
    if due_at.tzinfo is not None:
        return due_at.astimezone(timezone.utc).date()
    return due_at.date()


@dataclass(frozen=True)
class Course:
    """Represents a Canvas course."""

    id: int
    name: str
    code: str
    enrollment_state: str

    def __post_init__(self):
        if not isinstance(self.id, int) or isinstance(self.id, bool) or self.id <= 0:
            raise ValueError(f"Course ID must be a positive integer, got {self.id}")

    @classmethod
    def from_api_response(cls, data: dict) -> "Course":
        return cls(
            id=int(data["id"]),
            name=data.get("name", "Unknown Course"),
            code=data.get("course_code", ""),
            enrollment_state=data.get("enrollment_state", "unknown"),
        )


@dataclass(frozen=True)
class Submission:
    """Represents a user's submission for an assignment."""

    assignment_id: int
    submitted_at: Optional[datetime]
    workflow_state: str
    score: Optional[float] = None
    grade: Optional[str] = None

    _SUBMITTED_STATES = frozenset(("submitted", "graded", "pending_review"))

    @property
    def is_submitted(self) -> bool:
        return self.submitted_at is not None or self.workflow_state in self._SUBMITTED_STATES

    @classmethod
    def from_api_response(cls, data: dict) -> "Submission":
        return cls(
            assignment_id=int(data["assignment_id"]),
            submitted_at=parse_iso_datetime(data.get("submitted_at")),
            workflow_state=data.get("workflow_state", "unsubmitted"),
            score=data.get("score"),
            grade=data.get("grade"),
        )


@dataclass(frozen=True)
class Assignment:
    """Represents a Canvas assignment. Unique identity is (course_id, id)."""

    id: int
    course_id: int
    course_name: str
    name: str
    description: Optional[str]
    due_at: Optional[datetime]
    html_url: str
    points_possible: Optional[float]
    submission: Optional[Submission] = None
    published: bool = True

    def __post_init__(self):
        if not isinstance(self.id, int) or isinstance(self.id, bool) or self.id <= 0:
            raise ValueError(f"Assignment ID must be a positive integer, got {self.id}")
        if not isinstance(self.course_id, int) or isinstance(self.course_id, bool) or self.course_id <= 0:
            raise ValueError(f"Course ID must be a positive integer, got {self.course_id}")

    @property
    def unique_key(self) -> tuple[int, int]:
        return (self.course_id, self.id)

    @property
    def display_title(self) -> str:
        return f"[{self.course_name}] {self.name}"

    @property
    def is_submitted(self) -> bool:
        return self.submission is not None and self.submission.is_submitted

    @property
    def normalized_due_date(self) -> Optional[date]:
        return normalize_due_date(self.due_at)

    @classmethod
    def from_api_response(
        cls,
        data: dict,
        course_id: int,
        course_name: str,
        submission: Optional[Submission] = None,
    ) -> "Assignment":
        return cls(
            id=int(data["id"]),
            course_id=course_id,
            course_name=course_name,
            name=data.get("name", "Untitled Assignment"),
            description=data.get("description"),
            due_at=parse_iso_datetime(data.get("due_at")),
            html_url=data.get("html_url", ""),
            points_possible=data.get("points_possible"),
            submission=submission,
            published=data.get("published", True),
        )
