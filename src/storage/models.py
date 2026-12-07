"""Persistent state storage models for Canvas-to-Outlook synchronization."""

from dataclasses import dataclass
from datetime import date, datetime
from typing import Optional


@dataclass
class SyncState:
    """Synchronized state of a Canvas assignment."""

    canvas_course_id: int
    canvas_assignment_id: int
    outlook_task_id: Optional[str] = None
    last_seen_submission_state: str = "not_submitted"
    last_seen_due_date: Optional[str] = None
    last_seen_title: str = ""
    last_synced_at: Optional[datetime] = None
    is_archived: bool = False
    created_at: Optional[datetime] = None

    @property
    def unique_key(self) -> tuple[int, int]:
        return (self.canvas_course_id, self.canvas_assignment_id)

    @property
    def is_synced(self) -> bool:
        return self.outlook_task_id is not None

    @property
    def was_submitted(self) -> bool:
        return self.last_seen_submission_state == "submitted"

    @property
    def due_date_as_date(self) -> Optional[date]:
        return date.fromisoformat(self.last_seen_due_date) if self.last_seen_due_date else None

    def to_dict(self) -> dict:
        return {
            "canvas_course_id": self.canvas_course_id,
            "canvas_assignment_id": self.canvas_assignment_id,
            "outlook_task_id": self.outlook_task_id,
            "last_seen_submission_state": self.last_seen_submission_state,
            "last_seen_due_date": self.last_seen_due_date,
            "last_seen_title": self.last_seen_title,
            "last_synced_at": self.last_synced_at.isoformat() if self.last_synced_at else None,
            "is_archived": self.is_archived,
            "created_at": self.created_at.isoformat() if self.created_at else None,
        }

    @classmethod
    def from_dict(cls, data: dict) -> "SyncState":
        last_synced = data.get("last_synced_at")
        created = data.get("created_at")
        return cls(
            canvas_course_id=data["canvas_course_id"],
            canvas_assignment_id=data["canvas_assignment_id"],
            outlook_task_id=data.get("outlook_task_id"),
            last_seen_submission_state=data.get("last_seen_submission_state", "not_submitted"),
            last_seen_due_date=data.get("last_seen_due_date"),
            last_seen_title=data.get("last_seen_title", ""),
            last_synced_at=datetime.fromisoformat(last_synced) if last_synced else None,
            is_archived=bool(data.get("is_archived", False)),
            created_at=datetime.fromisoformat(created) if created else None,
        )

    @classmethod
    def from_row(cls, row: tuple) -> "SyncState":
        (
            course_id,
            assignment_id,
            outlook_task_id,
            submission_state,
            due_date,
            title,
            last_synced_at,
            is_archived,
            created_at,
        ) = row
        return cls(
            canvas_course_id=course_id,
            canvas_assignment_id=assignment_id,
            outlook_task_id=outlook_task_id,
            last_seen_submission_state=submission_state or "not_submitted",
            last_seen_due_date=due_date,
            last_seen_title=title or "",
            last_synced_at=datetime.fromisoformat(last_synced_at) if last_synced_at else None,
            is_archived=bool(is_archived),
            created_at=datetime.fromisoformat(created_at) if created_at else None,
        )
