"""Property-based tests (Hypothesis) for lmssync invariants and bug regressions."""

from __future__ import annotations

import sqlite3
import tempfile
from datetime import date, datetime, timedelta, timezone
from pathlib import Path
from typing import Optional

import pytest
from hypothesis import given, settings, strategies as st

from src.canvas.models import (
    Assignment,
    Course,
    Submission,
    normalize_due_date,
    parse_iso_datetime,
)
from src.outlook.models import CanvasTaskMetadata, OutlookTask, TaskList, TaskStatus, build_update_payload
from src.storage.models import SyncState
from src.storage.state_store import StateStore
from src.sync.diff import ChangeType, compute_deleted_assignments, compute_diff
from src.sync.engine import SyncEngine


# ---------------------------------------------------------------------------
# Reusable strategies
# ---------------------------------------------------------------------------

pos_ids = st.integers(min_value=1, max_value=100_000)
safe_text = st.text(
    alphabet=st.characters(blacklist_categories=("Cs", "Cc")),
    min_size=1,
    max_size=40,
)
tz_offsets = st.integers(min_value=-12 * 60, max_value=14 * 60).map(
    lambda mins: timezone(timedelta(minutes=mins))
)
aware_datetimes = st.builds(
    lambda dt, tz: dt.replace(tzinfo=timezone.utc).astimezone(tz),
    st.datetimes(min_value=datetime(2020, 1, 1), max_value=datetime(2030, 12, 31)),
    tz_offsets,
)
workflow_states = st.sampled_from(
    ["unsubmitted", "submitted", "graded", "pending_review", "unknown"]
)


@st.composite
def assignments_strategy(draw, *, unique_keys: bool = True, max_size: int = 12):
    """Generate a list of Assignments with optional duplicate keys."""
    n = draw(st.integers(min_value=0, max_value=max_size))
    result: list[Assignment] = []
    used: set[tuple[int, int]] = set()
    for _ in range(n):
        cid = draw(st.integers(min_value=1, max_value=5))
        aid = draw(st.integers(min_value=1, max_value=30))
        if unique_keys and (cid, aid) in used:
            continue
        used.add((cid, aid))
        wf = draw(workflow_states)
        sub_at = draw(st.one_of(st.none(), aware_datetimes))
        has_sub = draw(st.booleans())
        sub = (
            Submission(assignment_id=aid, submitted_at=sub_at, workflow_state=wf)
            if has_sub
            else None
        )
        due_at = draw(st.one_of(st.none(), aware_datetimes))
        result.append(
            Assignment(
                id=aid,
                course_id=cid,
                course_name=f"C{cid}",
                name=draw(safe_text),
                description=None,
                due_at=due_at,
                html_url=f"https://canvas.example.com/courses/{cid}/assignments/{aid}",
                points_possible=100.0,
                submission=sub,
                published=True,
            )
        )
    return result


class _InMemoryCanvas:
    def __init__(self, assignments: list[Assignment]):
        self.assignments = assignments

    def get_all_assignments(self) -> list[Assignment]:
        return list(self.assignments)


class _InMemoryOutlook:
    def __init__(self) -> None:
        self._seq = 0
        self.tasks: dict[str, OutlookTask] = {}
        self.create_calls = 0
        self.update_calls = 0

    def get_or_create_task_list(self, name: str) -> TaskList:
        return TaskList(id="list-1", display_name=name)

    def create_task(self, list_id: str, task: OutlookTask) -> OutlookTask:
        self.create_calls += 1
        self._seq += 1
        tid = f"task-{self._seq}"
        created = OutlookTask(
            id=tid,
            title=task.title,
            body_content=task.body_content,
            due_date=task.due_date,
            status=task.status,
        )
        self.tasks[tid] = created
        return created

    def update_task(self, list_id: str, task_id: str, updates: dict) -> OutlookTask:
        self.update_calls += 1
        task = self.tasks[task_id]
        if "title" in updates:
            task.title = updates["title"]
        if "status" in updates:
            task.status = updates["status"]
        if "due_date" in updates:
            task.due_date = updates["due_date"]
        return task


# ---------------------------------------------------------------------------
# 1. Sync Idempotency & Duplicate Prevention
# ---------------------------------------------------------------------------


@settings(max_examples=40, deadline=None)
@given(assignments=assignments_strategy(unique_keys=False, max_size=15))
def test_sync_twice_is_idempotent_zero_duplicates(assignments: list[Assignment]):
    """Syncing the same assignment set twice creates zero duplicates and performs zero writes on run 2."""
    with tempfile.TemporaryDirectory() as tmp:
        store = StateStore(Path(tmp) / "sync.db")
        try:
            canvas = _InMemoryCanvas(assignments)
            outlook = _InMemoryOutlook()
            engine = SyncEngine(canvas, outlook, store)

            stats1 = engine.sync()
            assert stats1.errors == 0
            unique_keys = {a.unique_key for a in assignments}
            assert len(outlook.tasks) == len(unique_keys)
            assert store.count(include_archived=False) == len(unique_keys)

            creates_before = outlook.create_calls
            updates_before = outlook.update_calls

            stats2 = engine.sync()
            assert stats2.errors == 0
            assert stats2.created == 0
            assert stats2.archived == 0
            assert outlook.create_calls == creates_before
            # If Canvas returned duplicate keys with different payloads in the same batch,
            # run 1 leaves the last payload stored; if unique_keys, run 2 has zero updates too.
            if len(assignments) == len(unique_keys):
                assert stats2.updated == 0
                assert stats2.completed == 0
                assert stats2.reopened == 0
                assert stats2.skipped == len(unique_keys)
                assert outlook.update_calls == updates_before
        finally:
            store.close()


@settings(max_examples=40, deadline=None)
@given(
    cid=pos_ids,
    aid=pos_ids,
    initial_due=aware_datetimes,
    title=safe_text,
)
def test_clearing_due_date_is_idempotent(
    cid: int, aid: int, initial_due: datetime, title: str
):
    """Regression for HEAD bug: clearing due_at -> None must persist None and not loop updates forever."""
    with tempfile.TemporaryDirectory() as tmp:
        store = StateStore(Path(tmp) / "sync.db")
        try:
            a_with_due = Assignment(
                id=aid,
                course_id=cid,
                course_name="CS",
                name=title,
                description=None,
                due_at=initial_due,
                html_url="",
                points_possible=10.0,
            )
            a_cleared = Assignment(
                id=aid,
                course_id=cid,
                course_name="CS",
                name=title,
                description=None,
                due_at=None,
                html_url="",
                points_possible=10.0,
            )
            canvas = _InMemoryCanvas([a_with_due])
            outlook = _InMemoryOutlook()
            engine = SyncEngine(canvas, outlook, store)

            assert engine.sync().created == 1

            canvas.assignments = [a_cleared]
            s2 = engine.sync()
            assert s2.updated == 1
            assert store.get(cid, aid).last_seen_due_date is None

            # Third sync with still-cleared due date MUST be a pure NO_CHANGE
            updates_before = outlook.update_calls
            s3 = engine.sync()
            assert s3.skipped == 1
            assert s3.updated == 0
            assert outlook.update_calls == updates_before
        finally:
            store.close()


@settings(max_examples=30, deadline=None)
@given(cid=pos_ids, aid=pos_ids, title=safe_text)
def test_reappearing_archived_assignment_unarchives_idempotently(
    cid: int, aid: int, title: str
):
    """Regression for HEAD bug: archived assignment that reappears unarchives once, then NO_CHANGE."""
    with tempfile.TemporaryDirectory() as tmp:
        store = StateStore(Path(tmp) / "sync.db")
        try:
            asgn = Assignment(
                id=aid,
                course_id=cid,
                course_name="CS",
                name=title,
                description=None,
                due_at=None,
                html_url="",
                points_possible=None,
            )
            canvas = _InMemoryCanvas([asgn])
            outlook = _InMemoryOutlook()
            engine = SyncEngine(canvas, outlook, store)

            assert engine.sync().created == 1

            # Disappear -> archived
            canvas.assignments = []
            assert engine.sync().archived == 1
            assert store.get(cid, aid).is_archived is True

            # Reappear -> unarchived, zero duplicate tasks created
            canvas.assignments = [asgn]
            s_reappear = engine.sync()
            assert s_reappear.created == 0
            assert s_reappear.updated == 1
            assert len(outlook.tasks) == 1
            assert store.get(cid, aid).is_archived is False

            # Next sync -> pure NO_CHANGE
            s_again = engine.sync()
            assert s_again.skipped == 1
            assert s_again.updated == 0
        finally:
            store.close()


# ---------------------------------------------------------------------------
# 2. Due-Date & Timezone Normalization
# ---------------------------------------------------------------------------


@settings(max_examples=100)
@given(
    utc_dt=st.datetimes(
        min_value=datetime(2020, 1, 1),
        max_value=datetime(2030, 12, 31),
        timezones=st.just(timezone.utc),
    ),
    tz1=tz_offsets,
    tz2=tz_offsets,
)
def test_timezone_normalization_invariant(utc_dt: datetime, tz1: timezone, tz2: timezone):
    """Same UTC instant expressed in any two timezone offsets normalizes to the exact same date."""
    dt1 = utc_dt.astimezone(tz1)
    dt2 = utc_dt.astimezone(tz2)
    assert normalize_due_date(dt1) == normalize_due_date(dt2) == utc_dt.date()

    # ISO string round-trip preserves normalized date
    parsed1 = parse_iso_datetime(dt1.isoformat())
    parsed2 = parse_iso_datetime(dt2.isoformat())
    assert normalize_due_date(parsed1) == normalize_due_date(parsed2) == utc_dt.date()

    # OutlookTask.from_api_response also normalizes consistently
    task = OutlookTask.from_api_response(
        {"id": "t1", "title": "X", "dueDateTime": {"dateTime": dt1.isoformat(), "timeZone": "UTC"}}
    )
    assert task.due_date == utc_dt.date()


# ---------------------------------------------------------------------------
# 3. Canvas-to-Outlook ID Mapping Bijection
# ---------------------------------------------------------------------------


@settings(max_examples=30, deadline=None)
@given(
    cid1=pos_ids,
    aid1=pos_ids,
    cid2=pos_ids,
    aid2=pos_ids,
    task_id=st.text(min_size=1, max_size=20),
)
def test_state_store_enforces_bijection_without_deleting_existing_row(
    cid1: int, aid1: int, cid2: int, aid2: int, task_id: str
):
    """Regression for INSERT OR REPLACE bug: colliding outlook_task_id must raise, never delete row 1."""
    if (cid1, aid1) == (cid2, aid2):
        return
    with tempfile.TemporaryDirectory() as tmp:
        store = StateStore(Path(tmp) / "sync.db")
        try:
            s1 = store.save(
                SyncState(
                    canvas_course_id=cid1,
                    canvas_assignment_id=aid1,
                    outlook_task_id=task_id,
                    last_seen_title="First",
                )
            )
            with pytest.raises(sqlite3.IntegrityError):
                store.save(
                    SyncState(
                        canvas_course_id=cid2,
                        canvas_assignment_id=aid2,
                        outlook_task_id=task_id,
                        last_seen_title="Second",
                    )
                )
            # First row MUST still exist untouched!
            preserved = store.get(cid1, aid1)
            assert preserved is not None
            assert preserved.outlook_task_id == task_id
            assert preserved.created_at == s1.created_at
            assert store.get(cid2, aid2) is None
        finally:
            store.close()


# ---------------------------------------------------------------------------
# 4. Status Transition Monotonicity & Diff Soundness
# ---------------------------------------------------------------------------


@settings(max_examples=100)
@given(
    cid=pos_ids,
    aid=pos_ids,
    wf=workflow_states,
    sub_at=st.one_of(st.none(), aware_datetimes),
    due_at=st.one_of(st.none(), aware_datetimes),
    stored_sub=st.sampled_from(["submitted", "not_submitted"]),
    stored_due=st.one_of(
        st.none(),
        st.dates(min_value=date(2020, 1, 1), max_value=date(2030, 12, 31)).map(date.isoformat),
    ),
    title=safe_text,
    stored_title=safe_text,
    is_archived=st.booleans(),
    has_task_id=st.booleans(),
)
def test_compute_diff_exclusivity_and_monotonicity(
    cid: int,
    aid: int,
    wf: str,
    sub_at: Optional[datetime],
    due_at: Optional[datetime],
    stored_sub: str,
    stored_due: Optional[str],
    title: str,
    stored_title: str,
    is_archived: bool,
    has_task_id: bool,
):
    """DiffResult obeys mutual exclusivity and exact change-detection invariants."""
    sub = Submission(assignment_id=aid, submitted_at=sub_at, workflow_state=wf)
    # Submission monotonicity: non-null submitted_at ALWAYS implies is_submitted
    if sub_at is not None:
        assert sub.is_submitted is True

    asgn = Assignment(
        id=aid,
        course_id=cid,
        course_name="C",
        name=title,
        description=None,
        due_at=due_at,
        html_url="",
        points_possible=None,
        submission=sub,
    )
    state = (
        SyncState(
            canvas_course_id=cid,
            canvas_assignment_id=aid,
            outlook_task_id="task-1" if has_task_id else None,
            last_seen_submission_state=stored_sub,
            last_seen_due_date=stored_due,
            last_seen_title=stored_title,
            is_archived=is_archived,
        )
        if has_task_id
        else None
    )

    diff = compute_diff(asgn, state)
    changes = set(diff.changes)

    # Non-empty changes always
    assert len(changes) >= 1
    # SUBMITTED and UNSUBMITTED are mutually exclusive
    assert not ({ChangeType.SUBMITTED, ChangeType.UNSUBMITTED} <= changes)
    # NO_CHANGE is exclusive with every other change type
    if ChangeType.NO_CHANGE in changes:
        assert changes == {ChangeType.NO_CHANGE}
        assert diff.needs_update is False
    else:
        assert diff.needs_update is True
    # NEW_ASSIGNMENT is exclusive with all update change types
    if ChangeType.NEW_ASSIGNMENT in changes:
        assert changes == {ChangeType.NEW_ASSIGNMENT}


# ---------------------------------------------------------------------------
# 5. Metadata Round-trip, Deletion Algebra, and ID Validation
# ---------------------------------------------------------------------------


@settings(max_examples=50)
@given(
    cid=pos_ids,
    aid=pos_ids,
    path=st.text(alphabet="abcdefghijklmnopqrstuvwxyz0123456789/_-", min_size=1, max_size=30),
)
def test_canvas_task_metadata_roundtrip(cid: int, aid: int, path: str):
    """CanvasTaskMetadata serializes and deserializes losslessly."""
    url = f"https://canvas.example.com/{path}"
    meta = CanvasTaskMetadata(canvas_course_id=cid, canvas_assignment_id=aid, canvas_url=url)
    parsed = CanvasTaskMetadata.from_body_content(meta.to_body_content())
    assert parsed == meta


@settings(max_examples=50)
@given(
    current=st.sets(st.tuples(pos_ids, pos_ids), max_size=20),
    synced=st.sets(st.tuples(pos_ids, pos_ids), max_size=20),
)
def test_compute_deleted_assignments_set_algebra(current, synced):
    """Deleted keys are disjoint from current and subset of synced."""
    deleted = compute_deleted_assignments(current, synced)
    assert deleted.isdisjoint(current)
    assert deleted <= synced
    assert deleted | (synced & current) == synced


@given(bad_id=st.one_of(st.integers(max_value=0), st.booleans()))
def test_course_and_assignment_reject_invalid_ids(bad_id):
    """Course and Assignment reject booleans and non-positive integers."""
    with pytest.raises(ValueError):
        Course(id=bad_id, name="X", code="X", enrollment_state="active")
    with pytest.raises(ValueError):
        Assignment(
            id=bad_id,
            course_id=1,
            course_name="X",
            name="A",
            description=None,
            due_at=None,
            html_url="",
            points_possible=None,
        )
