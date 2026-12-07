"""Microsoft Graph / Outlook Tasks API client module."""

from .models import (
    AuthenticationError,
    CanvasTaskMetadata,
    GraphAPIError,
    OutlookTask,
    TaskImportance,
    TaskList,
    TaskStatus,
)

__all__ = [
    "OutlookClient",
    "GraphAPIError",
    "AuthenticationError",
    "OutlookTask",
    "TaskList",
    "TaskStatus",
    "TaskImportance",
    "CanvasTaskMetadata",
]


def __getattr__(name: str):
    if name == "OutlookClient":
        from .client import OutlookClient
        return OutlookClient
    raise AttributeError(f"module {__name__!r} has no attribute {name!r}")
