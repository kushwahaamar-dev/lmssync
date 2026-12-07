"""
Repeatable benchmark for lmssync hot paths.

Measures:
1. Full SyncEngine.sync() cycle (initial create, steady-state no-op re-sync,
   partial updates + due-date changes, and archiving deleted assignments)
   using in-memory mock Canvas/Outlook clients over real SQLite StateStore.
2. StateStore bulk save/get/archive operations.
3. Model parsing + compute_diff throughput.

Usage:
    /Users/amar/Codes/ak/_overhaul/.venv/bin/python bench/benchmark.py
"""

from __future__ import annotations

import statistics
import sys
import tempfile
import time
import types
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Optional

PROJECT_ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(PROJECT_ROOT))


def _ensure_optional_stubs() -> None:
    """Stub optional HTTP/OAuth deps if not installed in the benchmark venv."""
    if "requests" not in sys.modules:
        try:
            import requests  # noqa: F401
        except ImportError:
            req = types.ModuleType("requests")
            req.Session = object
            req.exceptions = types.SimpleNamespace(
                HTTPError=Exception,
                RequestException=Exception,
            )
            adapters = types.ModuleType("requests.adapters")
            adapters.HTTPAdapter = object
            urllib3 = types.ModuleType("urllib3")
            urllib3_util = types.ModuleType("urllib3.util")
            urllib3_retry = types.ModuleType("urllib3.util.retry")
            urllib3_retry.Retry = object
            sys.modules["requests"] = req
            sys.modules["requests.adapters"] = adapters
            sys.modules["urllib3"] = urllib3
            sys.modules["urllib3.util"] = urllib3_util
            sys.modules["urllib3.util.retry"] = urllib3_retry

    if "msal" not in sys.modules:
        try:
            import msal  # noqa: F401
        except ImportError:
            msal = types.ModuleType("msal")
            msal.SerializableTokenCache = object
            msal.PublicClientApplication = object
            sys.modules["msal"] = msal


_ensure_optional_stubs()

from src.canvas.models import Assignment, Submission  # noqa: E402
from src.outlook.models import OutlookTask, TaskList, TaskStatus  # noqa: E402
from src.storage.models import SyncState  # noqa: E402
from src.storage.state_store import StateStore  # noqa: E402
from src.sync.diff import compute_diff  # noqa: E402
from src.sync.engine import SyncEngine  # noqa: E402


class MockCanvasClient:
    def __init__(self, assignments: list[Assignment]):
        self.assignments = assignments

    def get_all_assignments(self) -> list[Assignment]:
        return self.assignments


class MockOutlookClient:
    def __init__(self) -> None:
        self._counter = 0
        self.tasks: dict[str, OutlookTask] = {}

    def get_or_create_task_list(self, name: str) -> TaskList:
        return TaskList(id="list-1", display_name=name)

    def create_task(self, list_id: str, task: OutlookTask) -> OutlookTask:
        self._counter += 1
        task_id = f"task-{self._counter}"
        created = OutlookTask(
            id=task_id,
            title=task.title,
            body_content=task.body_content,
            due_date=task.due_date,
            status=task.status,
        )
        self.tasks[task_id] = created
        return created

    def update_task(self, list_id: str, task_id: str, updates: dict) -> OutlookTask:
        task = self.tasks[task_id]
        if "title" in updates:
            task.title = updates["title"]
        if "status" in updates:
            task.status = updates["status"]
        if "due_date" in updates:
            task.due_date = updates["due_date"]
        return task


def make_assignments(n: int, *, submitted_every: int = 4, day_offset: int = 0) -> list[Assignment]:
    base_due = datetime(2026, 2, 1, 23, 59, 0, tzinfo=timezone.utc) + timedelta(days=day_offset)
    result = []
    for i in range(1, n + 1):
        course_id = 100 + (i % 10)
        is_sub = (i % submitted_every == 0)
        sub = Submission(
            assignment_id=i,
            submitted_at=base_due - timedelta(days=1) if is_sub else None,
            workflow_state="submitted" if is_sub else "unsubmitted",
        )
        result.append(
            Assignment(
                id=i,
                course_id=course_id,
                course_name=f"Course {course_id}",
                name=f"Assignment {i}",
                description=f"<p>Body {i}</p>",
                due_at=base_due + timedelta(days=i % 30),
                html_url=f"https://canvas.example.com/courses/{course_id}/assignments/{i}",
                points_possible=100.0,
                submission=sub,
                published=True,
            )
        )
    return result


def bench_sync_lifecycle(n: int = 300, runs: int = 7) -> dict[str, list[float]]:
    timings: dict[str, list[float]] = {
        "initial_sync": [],
        "noop_resync": [],
        "update_and_archive": [],
    }
    initial_assignments = make_assignments(n, submitted_every=4, day_offset=0)
    # 20% deleted, 25% updated (title/due/submission)
    updated_assignments = make_assignments(int(n * 0.8), submitted_every=2, day_offset=1)

    for _ in range(runs):
        with tempfile.TemporaryDirectory() as tmpdir:
            db_path = Path(tmpdir) / "sync.db"
            store = StateStore(db_path)
            canvas = MockCanvasClient(initial_assignments)
            outlook = MockOutlookClient()
            engine = SyncEngine(canvas, outlook, store)

            t0 = time.perf_counter()
            stats1 = engine.sync()
            t1 = time.perf_counter()
            assert stats1.created == n and stats1.errors == 0
            timings["initial_sync"].append((t1 - t0) * 1000.0)

            t0 = time.perf_counter()
            stats2 = engine.sync()
            t1 = time.perf_counter()
            assert stats2.skipped == n and stats2.errors == 0
            timings["noop_resync"].append((t1 - t0) * 1000.0)

            canvas.assignments = updated_assignments
            t0 = time.perf_counter()
            stats3 = engine.sync()
            t1 = time.perf_counter()
            assert stats3.archived == n - int(n * 0.8) and stats3.errors == 0
            timings["update_and_archive"].append((t1 - t0) * 1000.0)

            if hasattr(store, "close"):
                store.close()

    return timings


def bench_parse_and_diff(n: int = 2000, runs: int = 7) -> list[float]:
    raw_items = [
        {
            "id": i,
            "name": f"Assignment {i}",
            "description": "<p>desc</p>",
            "due_at": f"2026-03-{(i % 28) + 1:02d}T23:59:00Z",
            "html_url": f"https://canvas.example.com/courses/101/assignments/{i}",
            "points_possible": 100.0,
            "published": True,
            "submission": {
                "assignment_id": i,
                "submitted_at": "2026-03-01T12:00:00Z" if i % 2 == 0 else None,
                "workflow_state": "submitted" if i % 2 == 0 else "unsubmitted",
            },
        }
        for i in range(1, n + 1)
    ]
    states = {
        (101, i): SyncState(
            canvas_course_id=101,
            canvas_assignment_id=i,
            outlook_task_id=f"task-{i}",
            last_seen_submission_state="submitted" if i % 2 == 0 else "not_submitted",
            last_seen_due_date=f"2026-03-{(i % 28) + 1:02d}",
            last_seen_title=f"[CS101] Assignment {i}",
        )
        for i in range(1, n + 1)
    }

    samples: list[float] = []
    for _ in range(runs):
        t0 = time.perf_counter()
        for item in raw_items:
            sub = Submission.from_api_response(item["submission"])
            asgn = Assignment.from_api_response(item, 101, "CS101", submission=sub)
            compute_diff(asgn, states[(101, asgn.id)])
        t1 = time.perf_counter()
        samples.append((t1 - t0) * 1000.0)
    return samples


def summarize(name: str, samples: list[float]) -> None:
    med = statistics.median(samples)
    mn = min(samples)
    mx = max(samples)
    print(f"{name:24s}: median={med:8.2f} ms  (min={mn:7.2f}, max={mx:7.2f}, runs={len(samples)})")


def main() -> None:
    import logging
    logging.disable(logging.CRITICAL)

    print("=== lmssync Benchmark ===")
    lifecycle = bench_sync_lifecycle(n=300, runs=7)
    for k, v in lifecycle.items():
        summarize(f"sync/{k}", v)
    parse_diff = bench_parse_and_diff(n=2000, runs=7)
    summarize("parse_and_diff (2000)", parse_diff)


if __name__ == "__main__":
    main()
