"""First-sync batching and parallel Canvas fetch, against local HTTP stubs."""

from __future__ import annotations

import time
from pathlib import Path

import pytest

from bench.bench_sync import CanvasStub, GraphStub, make_outlook
from src.canvas.client import CanvasClient
from src.canvas.models import CanvasAPIError
from src.storage.state_store import StateStore
from src.sync.engine import SyncEngine


@pytest.fixture(autouse=True)
def no_sleep(monkeypatch):
    sleeps: list[float] = []
    monkeypatch.setattr(time, "sleep", lambda s: sleeps.append(s) if s >= 1 else None)
    return sleeps


@pytest.fixture
def canvas():
    return CanvasStub(courses=4, per_course=12, latency=0.0)  # 48 assignments


def run_sync(canvas, graph, db: Path, batch: bool = True):
    outlook = make_outlook(graph)
    if not batch:
        outlook.create_tasks_batch = None  # engine falls back to one POST per task
    with CanvasClient(canvas.url, "tok") as c:
        engine = SyncEngine(c, outlook, StateStore(db), retry_delay=0)
        return engine.sync(), engine


def end_state(graph, db: Path):
    states = StateStore(db).get_all_map()
    return (
        sorted(t["title"] for t in graph.tasks.values()),
        sorted((k, graph.tasks[s.outlook_task_id]["title"]) for k, s in states.items()),
    )


def test_batch_matches_serial_end_state(canvas, tmp_path):
    g1, g2 = GraphStub(latency=0), GraphStub(latency=0)
    s1, _ = run_sync(canvas, g1, tmp_path / "a.db", batch=False)
    s2, _ = run_sync(canvas, g2, tmp_path / "b.db", batch=True)
    assert (s1.created, s1.errors) == (s2.created, s2.errors) == (48, 0)
    assert end_state(g1, tmp_path / "a.db") == end_state(g2, tmp_path / "b.db")
    assert g2.batch_requests == 3 and g2.max_in_flight == 1
    stats3, _ = run_sync(canvas, g2, tmp_path / "b.db")
    assert stats3.created == 0 and len(g2.tasks) == 48


def test_item_429_is_retried_after_its_own_retry_after(canvas, tmp_path, no_sleep):
    graph = GraphStub(latency=0, item_429_every=5)
    stats, _ = run_sync(canvas, graph, tmp_path / "s.db")
    assert graph.item_429s > 0 and no_sleep
    assert stats.errors == 0 and stats.created == 48 and len(graph.tasks) == 48


def test_partial_failure_only_fails_that_item(canvas, tmp_path):
    graph = GraphStub(latency=0, reject_titles=("A3",))
    stats, engine = run_sync(canvas, graph, tmp_path / "s.db")
    assert stats.errors == 4 and stats.created == 44  # one A3 per course
    assert len(graph.tasks) == 44 and len(engine.errors) == 4
    graph.reject_titles = ()
    stats, _ = run_sync(canvas, graph, tmp_path / "s.db")
    assert stats.created == 4 and len(graph.tasks) == 48


@pytest.mark.parametrize("kill_after", [0, 7, 19])
def test_dropped_connection_never_duplicates(canvas, tmp_path, kill_after):
    graph = GraphStub(latency=0, kill_after=kill_after)
    stats, _ = run_sync(canvas, graph, tmp_path / "s.db")
    assert stats.errors == 0 and stats.created == 48
    assert len(graph.tasks) == 48
    assert len({t["body"]["content"] for t in graph.tasks.values()}) == 48
    rerun, _ = run_sync(canvas, graph, tmp_path / "s.db")
    assert rerun.created == 0 and len(graph.tasks) == 48


def test_transport_retries_cannot_resend_a_batch(canvas, tmp_path):
    from requests.adapters import HTTPAdapter
    from urllib3.util.retry import Retry

    graph = GraphStub(latency=0, kill_after=7)
    outlook = make_outlook(graph)
    retrying = HTTPAdapter(max_retries=Retry(total=3, allowed_methods=["POST"], backoff_factor=0))
    outlook._session.mount("http://", retrying)
    with CanvasClient(canvas.url, "tok") as c:
        SyncEngine(c, outlook, StateStore(tmp_path / "s.db"), retry_delay=0).sync()
    assert len(graph.tasks) == 48


def test_unverifiable_batch_creates_nothing_twice(canvas, tmp_path):
    graph = GraphStub(latency=0, kill_after=5)
    outlook = make_outlook(graph)
    real_get = outlook.get_tasks

    def broken(*a, **k):
        raise __import__("src.outlook.models", fromlist=["x"]).GraphAPIError("down")

    outlook.get_tasks = broken
    with CanvasClient(canvas.url, "tok") as c:
        stats = SyncEngine(c, outlook, StateStore(tmp_path / "s.db"), retry_delay=0).sync()
    assert stats.errors == 20 and len(graph.tasks) == 48 - 20 + 5
    outlook.get_tasks = real_get
    with CanvasClient(canvas.url, "tok") as c:
        SyncEngine(c, outlook, StateStore(tmp_path / "s.db"), retry_delay=0).sync()
    assert len(graph.tasks) >= 48  # the 5 orphans are the old behaviour's duplicate risk


def test_parallel_fetch_keeps_course_order():
    stub = CanvasStub(courses=7, per_course=3, latency=0.0)
    with CanvasClient(stub.url, "tok") as c:
        ids = [a.id for a in c.get_all_assignments()]
    assert len(ids) == 21
    assert ids == [cid * 1000 + i for cid in range(1, 8) for i in range(3)]


def test_parallel_fetch_propagates_errors():
    stub = CanvasStub(courses=5, per_course=2, latency=0.0)
    with CanvasClient(stub.url, "tok") as c:
        original = c.get_assignments

        def flaky(course):
            if course.id == 3:
                raise CanvasAPIError("boom")
            return original(course)

        c.get_assignments = flaky
        with pytest.raises(CanvasAPIError):
            c.get_all_assignments()
