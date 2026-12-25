"""First-sync batching and parallel Canvas fetch, against local HTTP stubs."""

from __future__ import annotations

import os
import subprocess
import sys
import time
import types
from pathlib import Path

import pytest

from bench.bench_sync import CanvasStub, GraphStub, make_outlook
from src.canvas.client import CanvasClient
from src.canvas.models import CanvasAPIError
from src.outlook.models import GraphAPIError, OutlookTask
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


# --- readback and crash recovery -------------------------------------------------


def titles_unique(graph) -> bool:
    bodies = [t["body"]["content"] for t in graph.tasks.values()]
    return len(bodies) == len(set(bodies))


class Crash(BaseException):
    """Stands in for the process dying; not an Exception, so the engine cannot swallow it."""


def rerun_and_check(canvas, graph, db):
    stats, _ = run_sync(canvas, graph, db)
    assert stats.errors == 0
    assert len(graph.tasks) == 48 and titles_unique(graph)
    assert StateStore(db).count() == 48
    again, _ = run_sync(canvas, graph, db)
    assert again.created == 0 and again.updated == 0 and len(graph.tasks) == 48


def test_crash_before_send_loses_nothing(canvas, tmp_path, monkeypatch):
    graph = GraphStub(latency=0)
    outlook = make_outlook(graph)
    calls = {"n": 0}
    real = outlook.create_tasks_batch

    def dies_on_second(list_id, tasks):
        calls["n"] += 1
        if calls["n"] == 2:
            raise Crash
        return real(list_id, tasks)

    outlook.create_tasks_batch = dies_on_second
    with CanvasClient(canvas.url, "tok") as c, pytest.raises(Crash):
        SyncEngine(c, outlook, StateStore(tmp_path / "s.db")).sync()
    assert len(graph.tasks) == 20 and StateStore(tmp_path / "s.db").count() == 20
    rerun_and_check(canvas, graph, tmp_path / "s.db")


def test_crash_after_response_before_save_creates_no_duplicates(canvas, tmp_path, monkeypatch):
    graph = GraphStub(latency=0)

    def dies(self, states):
        raise Crash

    monkeypatch.setattr(StateStore, "save_many", dies)
    with CanvasClient(canvas.url, "tok") as c, pytest.raises(Crash):
        SyncEngine(c, make_outlook(graph), StateStore(tmp_path / "s.db")).sync()
    assert len(graph.tasks) == 20 and StateStore(tmp_path / "s.db").count() == 0
    monkeypatch.undo()
    rerun_and_check(canvas, graph, tmp_path / "s.db")


def test_crash_mid_save_creates_no_duplicates(canvas, tmp_path, monkeypatch):
    graph = GraphStub(latency=0)
    real = StateStore.save_many

    def half_then_die(self, states):
        states = list(states)
        real(self, states[: len(states) // 2])
        raise Crash

    monkeypatch.setattr(StateStore, "save_many", half_then_die)
    with CanvasClient(canvas.url, "tok") as c, pytest.raises(Crash):
        SyncEngine(c, make_outlook(graph), StateStore(tmp_path / "s.db")).sync()
    assert StateStore(tmp_path / "s.db").count() == 10
    monkeypatch.undo()
    rerun_and_check(canvas, graph, tmp_path / "s.db")


CHILD = """
import os, sys, types
sys.path.insert(0, os.getcwd())
from bench.bench_sync import make_outlook
from src.canvas.client import CanvasClient
from src.storage.state_store import StateStore
from src.sync.engine import SyncEngine
real = StateStore.save_many
def die(self, states):
    states = list(states)
    if os.environ["KILL"] == "mid_save":
        real(self, states[: len(states) // 2])
    os._exit(9)
StateStore.save_many = die
outlook = make_outlook(types.SimpleNamespace(url=os.environ["GRAPH"]))
with CanvasClient(os.environ["CANVAS"], "tok") as c:
    SyncEngine(c, outlook, StateStore(sys.argv[1])).sync()
"""


@pytest.mark.parametrize("kill", ["after_response", "mid_save"])
def test_real_process_kill_then_rerun(canvas, tmp_path, kill):
    graph = GraphStub(latency=0)
    env = {**os.environ, "KILL": kill, "GRAPH": graph.url, "CANVAS": canvas.url, "PYTHONPATH": "."}
    done = subprocess.run([sys.executable, "-c", CHILD, str(tmp_path / "s.db")], env=env,
                          capture_output=True, timeout=60)
    assert done.returncode == 9, done.stderr.decode()[-500:]
    assert len(graph.tasks) == 20
    rerun_and_check(canvas, graph, tmp_path / "s.db")


def test_adopted_task_that_drifted_gets_updated(canvas, tmp_path, monkeypatch):
    graph = GraphStub(latency=0)

    def dies(self, states):
        raise Crash

    monkeypatch.setattr(StateStore, "save_many", dies)
    with CanvasClient(canvas.url, "tok") as c, pytest.raises(Crash):
        SyncEngine(c, make_outlook(graph), StateStore(tmp_path / "s.db")).sync()
    monkeypatch.undo()
    first = next(iter(graph.tasks.values()))
    first["title"] = "renamed in To Do"
    stats, _ = run_sync(canvas, graph, tmp_path / "s.db")
    assert len(graph.tasks) == 48 and titles_unique(graph)
    assert stats.created == 28 and stats.updated == 1 and stats.errors == 0


def test_failed_readback_degrades_to_one_by_one(canvas, tmp_path):
    graph = GraphStub(latency=0)
    outlook = make_outlook(graph)

    def broken(list_id):
        raise GraphAPIError("down")

    outlook.get_tasks = broken
    with CanvasClient(canvas.url, "tok") as c:
        stats = SyncEngine(c, outlook, StateStore(tmp_path / "s.db"), retry_delay=0).sync()
    assert stats.created == 48 and graph.batch_requests == 0 and len(graph.tasks) == 48


def test_unverifiable_unknown_outcome_creates_nothing_twice(canvas, tmp_path):
    graph = GraphStub(latency=0, kill_after=5)
    outlook = make_outlook(graph)
    real_get, calls = outlook.get_tasks, {"n": 0}

    def second_readback_fails(list_id):
        calls["n"] += 1
        if calls["n"] == 2:
            raise GraphAPIError("down")
        return real_get(list_id)

    outlook.get_tasks = second_readback_fails
    with CanvasClient(canvas.url, "tok") as c:
        stats = SyncEngine(c, outlook, StateStore(tmp_path / "s.db"), retry_delay=0).sync()
    assert stats.errors == 20
    assert len(graph.tasks) == 5 + 28  # 5 from the dropped batch, 28 from the other batches
    outlook.get_tasks = real_get
    rerun_and_check(canvas, graph, tmp_path / "s.db")


# --- documented Graph $batch behaviour ---------------------------------------------


def test_batches_never_exceed_twenty_and_run_one_at_a_time(canvas, tmp_path):
    graph = GraphStub(latency=0)
    run_sync(canvas, graph, tmp_path / "s.db")
    assert graph.batch_sizes == [20, 20, 8]
    assert graph.max_in_flight == 1 and graph.limit_429s == 0


def test_client_refuses_more_than_twenty():
    outlook = make_outlook(GraphStub(latency=0))
    with pytest.raises(ValueError):
        outlook.create_tasks_batch("L", [OutlookTask(title=str(i)) for i in range(21)])


def test_results_follow_input_order_even_when_responses_do_not(tmp_path):
    graph = GraphStub(latency=0)
    outlook = make_outlook(graph)
    tasks = [OutlookTask(title=f"t{i}") for i in range(15)]
    results = outlook.create_tasks_batch("L", tasks)
    assert [r.title for r in results] == [t.title for t in tasks]


def test_throttled_item_without_retry_after_backs_off_exponentially(canvas, tmp_path, no_sleep, monkeypatch):
    waits: list[float] = []
    monkeypatch.setattr(time, "sleep", lambda s: waits.append(s) if s >= 1 else None)
    graph = GraphStub(latency=0, item_429_every=4, omit_retry_after=True)
    stats, _ = run_sync(canvas, graph, tmp_path / "s.db")
    assert stats.errors == 0 and len(graph.tasks) == 48
    assert waits and set(waits) <= {1, 2, 4}


def test_item_503_is_retried(canvas, tmp_path, no_sleep):
    graph = GraphStub(latency=0, item_503_every=6)
    stats, _ = run_sync(canvas, graph, tmp_path / "s.db")
    assert stats.errors == 0 and len(graph.tasks) == 48 and titles_unique(graph)


def test_item_429_gives_up_after_max_retries_without_duplicates(canvas, tmp_path, no_sleep):
    graph = GraphStub(latency=0, item_429_every=1)  # every item throttled, forever
    stats, _ = run_sync(canvas, graph, tmp_path / "s.db")
    assert stats.errors == 48 and len(graph.tasks) == 0
    graph.item_429_every = 0
    stats, _ = run_sync(canvas, graph, tmp_path / "s.db")
    assert stats.created == 48 and len(graph.tasks) == 48


def test_whole_batch_429_honours_retry_after(canvas, tmp_path, no_sleep):
    graph = GraphStub(latency=0, fail_batches=[429])
    stats, _ = run_sync(canvas, graph, tmp_path / "s.db")
    assert stats.errors == 0 and len(graph.tasks) == 48 and titles_unique(graph)
    assert no_sleep and no_sleep[0] == 1


def test_whole_batch_502_is_unknown_and_checked_before_retrying(canvas, tmp_path):
    graph = GraphStub(latency=0, fail_batches=[502])
    stats, _ = run_sync(canvas, graph, tmp_path / "s.db")
    assert stats.errors == 0 and len(graph.tasks) == 48 and titles_unique(graph)


def test_batch_unsupported_falls_back_to_single_creates(canvas, tmp_path):
    graph = GraphStub(latency=0, batch_unsupported=True)
    stats, _ = run_sync(canvas, graph, tmp_path / "s.db")
    assert stats.created == 48 and stats.errors == 0 and len(graph.tasks) == 48
    assert graph.batch_requests == 1  # gave up on batching after the first rejection


@pytest.mark.parametrize("status", [401, 403])
def test_auth_failure_on_a_batch_fails_fast_without_creating(canvas, tmp_path, status):
    graph = GraphStub(latency=0)
    outlook = make_outlook(graph)
    sent = {"n": 0}

    def rejected(list_id, tasks):
        sent["n"] += 1
        raise GraphAPIError("auth", status_code=status)

    outlook.create_tasks_batch = rejected
    with CanvasClient(canvas.url, "tok") as c:
        stats = SyncEngine(c, outlook, StateStore(tmp_path / "s.db"), retry_delay=0).sync()
    assert stats.errors == 48 and stats.created == 0
    assert sent["n"] == 1 and len(graph.tasks) == 0  # no further batches, no single creates


@pytest.mark.parametrize("status", [404, 405, 501])
def test_batch_endpoint_missing_degrades_to_single_creates(canvas, tmp_path, status):
    graph = GraphStub(latency=0, fail_batches=[status])
    stats, _ = run_sync(canvas, graph, tmp_path / "s.db")
    assert stats.created == 48 and stats.errors == 0
    assert len(graph.tasks) == 48 and titles_unique(graph) and graph.batch_requests == 1


def test_item_headers_are_case_insensitive_and_content_type_is_sent(tmp_path):
    graph = GraphStub(latency=0)
    outlook = make_outlook(graph)
    assert len(outlook.create_tasks_batch("L", [OutlookTask(title="a"), OutlookTask(title="b")])) == 2
    assert all(isinstance(r, OutlookTask) for r in outlook.create_tasks_batch("L", [OutlookTask(title="c")]))


def test_502_after_the_batch_was_applied_creates_no_duplicates(canvas, tmp_path):
    graph = GraphStub(latency=0, bad_gateway_after_apply=True)
    stats, _ = run_sync(canvas, graph, tmp_path / "s.db")
    assert stats.errors == 0 and stats.created == 48
    assert len(graph.tasks) == 48 and titles_unique(graph)


def test_batch_session_has_no_transport_retries():
    outlook = make_outlook(GraphStub(latency=0))
    adapter = outlook._batch_session.get_adapter("https://graph.microsoft.com")
    assert adapter.max_retries.total == 0 or adapter.max_retries.total is False


# --- Canvas rate limit with the thread pool ---------------------------------------


def test_parallel_fetch_recovers_from_rate_limit_mid_fetch(monkeypatch):
    sleeps: list[float] = []
    monkeypatch.setattr(time, "sleep", lambda s: sleeps.append(s) if s >= 1 else None)
    stub = CanvasStub(courses=8, per_course=5, latency=0.0, throttle_first=6)
    with CanvasClient(stub.url, "tok") as c:
        ids = [a.id for a in c.get_all_assignments()]
    assert stub.throttled == 6 and sleeps and set(sleeps) == {10}
    assert ids == [cid * 1000 + i for cid in range(1, 9) for i in range(5)]  # no page lost


def test_parallel_fetch_gives_up_after_bounded_retries(monkeypatch):
    sleeps: list[float] = []
    monkeypatch.setattr(time, "sleep", lambda s: sleeps.append(s) if s >= 1 else None)
    stub = CanvasStub(courses=8, per_course=5, latency=0.0, throttle_forever=True)
    with CanvasClient(stub.url, "tok", max_retries=2) as c, pytest.raises(CanvasAPIError):
        c.get_all_assignments()
    assert len(sleeps) <= 4 * 2  # only the four in-flight courses back off; queued ones never start


def test_plain_403_is_not_retried(monkeypatch):
    sleeps: list[float] = []
    monkeypatch.setattr(time, "sleep", lambda s: sleeps.append(s) if s >= 1 else None)
    stub = CanvasStub(courses=2, per_course=1, latency=0.0)
    with CanvasClient(stub.url, "tok") as c:
        c._session.get = lambda *a, **k: types.SimpleNamespace(
            status_code=403, headers={}, json=lambda: {},
            raise_for_status=lambda: (_ for _ in ()).throw(
                __import__("requests").exceptions.HTTPError("403")),
        )
        with pytest.raises(CanvasAPIError):
            c.get_all_assignments()
    assert not sleeps
