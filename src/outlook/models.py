"""Microsoft Graph / Outlook Tasks data models."""

from dataclasses import dataclass, field
from datetime import date, datetime
from enum import Enum
from typing import Optional

from ..canvas.models import normalize_due_date, parse_iso_datetime


class GraphAPIError(Exception):
    """Raised when Microsoft Graph API returns an error."""

    def __init__(
        self,
        message: str,
        status_code: Optional[int] = None,
        error_code: Optional[str] = None,
    ):
        super().__init__(message)
        self.status_code = status_code
        self.error_code = error_code


class AuthenticationError(GraphAPIError):
    """Raised when authentication fails."""


class TaskStatus(Enum):
    """Outlook task status values."""

    NOT_STARTED = "notStarted"
    IN_PROGRESS = "inProgress"
    COMPLETED = "completed"
    WAITING_ON_OTHERS = "waitingOnOthers"
    DEFERRED = "deferred"


class TaskImportance(Enum):
    """Outlook task importance levels."""

    LOW = "low"
    NORMAL = "normal"
    HIGH = "high"


def build_update_payload(updates: dict) -> dict:
    """Build minimal Microsoft Graph PATCH payload for changed task fields."""
    payload: dict = {}
    if "title" in updates:
        payload["title"] = updates["title"]
    if "status" in updates:
        status = updates["status"]
        payload["status"] = status.value if isinstance(status, TaskStatus) else status
    if "due_date" in updates:
        due = updates["due_date"]
        payload["dueDateTime"] = (
            {"dateTime": f"{due.isoformat()}T00:00:00", "timeZone": "UTC"}
            if due
            else None
        )
    if "body_content" in updates:
        payload["body"] = {"content": updates["body_content"], "contentType": "text"}
    return payload


@dataclass(frozen=True)
class TaskList:
    """Represents an Outlook Task List."""

    id: str
    display_name: str
    is_owner: bool = True
    is_shared: bool = False

    @classmethod
    def from_api_response(cls, data: dict) -> "TaskList":
        return cls(
            id=data["id"],
            display_name=data.get("displayName", ""),
            is_owner=data.get("isOwner", True),
            is_shared=data.get("isShared", False),
        )


@dataclass
class OutlookTask:
    """Represents an Outlook Task (Microsoft To Do)."""

    title: str
    body_content: str = ""
    due_date: Optional[date] = None
    status: TaskStatus = TaskStatus.NOT_STARTED
    importance: TaskImportance = TaskImportance.NORMAL
    categories: list[str] = field(default_factory=list)
    id: Optional[str] = None
    created_datetime: Optional[datetime] = None
    last_modified_datetime: Optional[datetime] = None
    completed_datetime: Optional[datetime] = None

    @property
    def is_completed(self) -> bool:
        return self.status == TaskStatus.COMPLETED

    def to_api_payload(self) -> dict:
        payload: dict = {
            "title": self.title,
            "status": self.status.value,
            "importance": self.importance.value,
        }
        if self.body_content:
            payload["body"] = {"content": self.body_content, "contentType": "text"}
        if self.due_date:
            payload["dueDateTime"] = {
                "dateTime": f"{self.due_date.isoformat()}T00:00:00",
                "timeZone": "UTC",
            }
        if self.categories:
            payload["categories"] = self.categories
        return payload

    def to_update_payload(self, changes_only: dict) -> dict:
        return build_update_payload(changes_only)

    @classmethod
    def from_api_response(cls, data: dict) -> "OutlookTask":
        due_date = None
        due_info = data.get("dueDateTime")
        if due_info and due_info.get("dateTime"):
            due_str = due_info["dateTime"]
            due_date = (
                normalize_due_date(parse_iso_datetime(due_str))
                if "T" in due_str
                else date.fromisoformat(due_str)
            )

        completed_info = data.get("completedDateTime")
        completed = (
            parse_iso_datetime(completed_info.get("dateTime"))
            if completed_info
            else None
        )
        body = data.get("body")
        body_content = body.get("content", "") if body else ""

        return cls(
            id=data["id"],
            title=data.get("title", ""),
            body_content=body_content,
            due_date=due_date,
            status=TaskStatus(data.get("status", "notStarted")),
            importance=TaskImportance(data.get("importance", "normal")),
            categories=data.get("categories", []),
            created_datetime=parse_iso_datetime(data.get("createdDateTime")),
            last_modified_datetime=parse_iso_datetime(data.get("lastModifiedDateTime")),
            completed_datetime=completed,
        )


@dataclass
class CanvasTaskMetadata:
    """Metadata embedded in task body to identify Canvas source."""

    canvas_course_id: int
    canvas_assignment_id: int
    canvas_url: str

    def to_body_content(self) -> str:
        return (
            f"Canvas Assignment\n"
            f"================\n"
            f"Course ID: {self.canvas_course_id}\n"
            f"Assignment ID: {self.canvas_assignment_id}\n"
            f"URL: {self.canvas_url}\n"
            f"\n"
            f"---\n"
            f"Synced from Canvas LMS"
        )

    @classmethod
    def from_body_content(cls, content: str) -> Optional["CanvasTaskMetadata"]:
        try:
            course_id = None
            assignment_id = None
            url = ""
            for line in content.strip().split("\n"):
                if line.startswith("Course ID:"):
                    course_id = int(line.split(":", 1)[1].strip())
                elif line.startswith("Assignment ID:"):
                    assignment_id = int(line.split(":", 1)[1].strip())
                elif line.startswith("URL:"):
                    url = line.split(":", 1)[1].strip()
                    if url and "://" not in url:
                        url = "https:" + url
            if course_id and assignment_id:
                return cls(
                    canvas_course_id=course_id,
                    canvas_assignment_id=assignment_id,
                    canvas_url=url,
                )
            return None
        except (ValueError, IndexError):
            return None
