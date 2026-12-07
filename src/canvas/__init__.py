"""Canvas LMS API client module."""

from .models import Assignment, CanvasAPIError, Course, Submission

__all__ = ["CanvasClient", "CanvasAPIError", "Course", "Assignment", "Submission"]


def __getattr__(name: str):
    if name == "CanvasClient":
        from .client import CanvasClient
        return CanvasClient
    raise AttributeError(f"module {__name__!r} has no attribute {name!r}")
