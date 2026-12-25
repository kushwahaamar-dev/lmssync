"""Unknown create outcomes, read-back and adoption, against local Graph and Canvas stubs.

Everything here talks to 127.0.0.1 stubs; no real Graph, Canvas or Microsoft account.
"""

from __future__ import annotations

import time
from types import SimpleNamespace

import pytest
from stubs import Canvas, Graph, make_outlook

from src.canvas.client import CanvasClient
from src.storage.state_store import StateStore
from src.sync.engine import SyncEngine, batching_disabled

FAST = (0.0, 0.0, 0.0, 0.0)


@pytest.fixture(autouse=True)
def clean_env(monkeypatch):
    monkeypatch.delenv("LMSSYNC_NO_BATCH", raising=False)
    real_sleep = time.sleep
    # Retry-After and backoff sleeps in the clients are skipped; short waits still happen
    monkeypatch.setattr(time, "sleep", lambda s: real_sleep(s) if s < 1 else None)


@pytest.fixture
def env(tmp_path):
    g = Graph().start()
    c = Canvas(courses=2, per_course=10).start()  # 20 assignments
    yield g, c, tmp_path / "s.db"
    g.stop()
    c.stop()


def run(g, c, db, dry=False, waits=FAST, **kw):
    outlook = make_outlook(g, **kw)
    with CanvasClient(c.url, "t") as cc:
        engine = SyncEngine(
            cc, outlook, StateStore(db), retry_delay=0, dry_run=dry, settle_waits=waits
        )
        return engine.sync(), engine


def assert_clean(g, n):
    assert g.dupes() == {}, g.dupes()
    assert len(g.tasks) == n


def commit_then(kind):
    def batch_fn(reqs, h):
        [h.item(r) for r in reqs]  # every item is applied before the reply goes wrong
        if kind == "502":
            return h._send(502, {"error": {"code": "BadGateway", "message": "bg"}})
        if kind == "504":
            return h._send(504, {"error": {"code": "GatewayTimeout", "message": "to"}})
        return h._drop()

    return batch_fn


def test_happy_path_is_one_batch(env):
    g, c, db = env
    s, _ = run(g, c, db)
    assert (s.created, s.errors) == (20, 0) and g.counts["batch"] == 1 and g.counts["post"] == 0
    s, _ = run(g, c, db)
    assert (s.created, s.skipped) == (0, 20)
    assert_clean(g, 20)


@pytest.mark.parametrize("kind", ["502", "504", "drop"])
@pytest.mark.parametrize("transport_retry", [True, False])
def test_commit_then_failure_never_duplicates(env, kind, transport_retry):
    g, c, db = env
    g.cfg["batch_fn"] = commit_then(kind)
    s, _ = run(g, c, db, transport_retry=transport_retry)
    assert s.errors == 0
    assert_clean(g, 20)
    s, _ = run(g, c, db)
    assert s.created == 0
    assert_clean(g, 20)


class LateCommit:
    """Gateway answers 504 at once; the backend then applies `per_read` more items on every list read."""

    def __init__(self, g, per_read):
        self.g, self.per_read, self.pending = g, per_read, []
        g.cfg["batch_fn"] = self.batch_fn
        g.cfg["pre"] = self.on_read

    def batch_fn(self, reqs, h):
        self.pending = [r["body"] for r in reqs]
        h._send(504, {"error": {"code": "GatewayTimeout", "message": "to"}})

    def on_read(self, method, path, body, h):
        if method == "GET" and path.endswith("/tasks"):
            self.drain(self.per_read)

    def drain(self, n=None):
        count = len(self.pending) if n is None else n
        for item in self.pending[:count]:
            self.g.apply(item)
        self.pending = self.pending[count:]


def test_late_commit_after_504_waits_and_adopts(env):
    g, c, db = env
    LateCommit(g, per_read=6)  # all 20 are applied by the fourth read
    s, _ = run(g, c, db, waits=FAST * 3)
    assert s.errors == 0
    assert_clean(g, 20)


def test_late_commit_still_moving_is_left_for_the_next_sync(env):
    g, c, db = env
    late = LateCommit(g, per_read=1)  # one more item per read; the budget allows 5 reads
    s, engine = run(g, c, db, waits=FAST)
    assert s.errors > 0 and s.created < 20
    assert any("left for the next sync" in e.message for e in engine.errors)
    late.drain()  # the backend finishes
    g.cfg.pop("batch_fn")
    g.cfg.pop("pre")
    s, _ = run(g, c, db)
    assert s.errors == 0  # the leftovers are adopted, not created again
    assert_clean(g, 20)


def test_504_that_applied_nothing_creates_each_task_once(env):
    g, c, db = env
    g.cfg["batch_fn"] = lambda reqs, h: h._send(504, {"error": {"code": "x", "message": "to"}})
    s, _ = run(g, c, db)
    assert s.errors == 0 and s.created == 20
    assert_clean(g, 20)


def item_503(applied: bool, ids=("3",)):
    seen: set[str] = set()

    def batch_fn(reqs, h):
        out = []
        for r in reqs:
            first_time = r["id"] in ids and r["id"] not in seen
            reply = h.item(r) if (applied or not first_time) else None
            if first_time:
                seen.add(r["id"])
                reply = {
                    "id": r["id"],
                    "status": 503,
                    "headers": {"Retry-After": "1"},
                    "body": {"error": {"code": "ServiceUnavailable", "message": "su"}},
                }
            out.append(reply)
        h._send(200, {"responses": out})

    return batch_fn


def test_item_503_after_apply_is_not_resent_blindly(env):
    g, c, db = env
    g.cfg["batch_fn"] = item_503(applied=True)
    s, _ = run(g, c, db)
    assert s.errors == 0
    assert_clean(g, 20)
    assert g.counts["post"] == 0


def test_item_503_that_was_not_applied_is_created_after_the_read_back(env):
    g, c, db = env
    g.cfg["batch_fn"] = item_503(applied=False, ids=("3", "9"))
    s, _ = run(g, c, db)
    assert s.errors == 0
    assert_clean(g, 20)


def test_missing_item_in_reply_reads_back(env):
    g, c, db = env
    g.cfg["batch_fn"] = lambda reqs, h: h._send(200, {"responses": [h.item(r) for r in reqs][:-1]})
    s, _ = run(g, c, db)
    assert s.errors == 0
    assert_clean(g, 20)


def test_shuffled_reply_matches_by_id(env):
    g, c, db = env
    g.cfg["batch_fn"] = lambda reqs, h: h._send(200, {"responses": [h.item(r) for r in reqs][::-1]})
    s, _ = run(g, c, db)
    for key, st in StateStore(db).get_all_map().items():
        assert f"Assignment ID: {key[1]}" in g.tasks[st.outlook_task_id]["body"]["content"]
    assert s.created == 20
    assert_clean(g, 20)


def test_paged_read_back_adopts(env):
    g, c, db = env
    g.tasks_page = 3
    g.cfg["batch_fn"] = commit_then("502")
    run(g, c, db)
    assert_clean(g, 20)


def test_read_back_failure_falls_back_to_single_posts(env):
    g, c, db = env

    def pre(m, path, body, h):
        if m == "GET" and path.endswith("/tasks"):
            h._send(500, {"error": {"code": "x", "message": "boom"}})
            return True

    g.cfg["pre"] = pre
    run(g, c, db, transport_retry=False)
    assert_clean(g, 20)


def test_crash_after_batch_then_resync_adopts(env):
    g, c, db = env
    original = StateStore.save_many

    def power_cut(self, states):
        raise RuntimeError("power cut")

    StateStore.save_many = power_cut
    try:
        with pytest.raises(RuntimeError):
            run(g, c, db)
    finally:
        StateStore.save_many = original
    assert len(g.tasks) == 20
    run(g, c, db)
    assert_clean(g, 20)


def test_crash_leaving_one_task_does_not_duplicate_it(tmp_path):
    g = Graph().start()
    c = Canvas(courses=1, per_course=1).start()
    db = tmp_path / "s.db"
    save, save_many = StateStore.save, StateStore.save_many
    boom = lambda self, s: (_ for _ in ()).throw(RuntimeError("crash"))  # noqa: E731
    StateStore.save = StateStore.save_many = boom
    try:
        with pytest.raises(RuntimeError):
            run(g, c, db)
    finally:
        StateStore.save, StateStore.save_many = save, save_many
    assert len(g.tasks) == 1
    s, _ = run(g, c, db)
    assert s.errors == 0
    assert_clean(g, 1)
    g.stop()
    c.stop()


def test_db_loss_keeps_a_task_the_user_completed(tmp_path):
    g = Graph().start()
    c = Canvas(courses=1, per_course=4).start()
    run(g, c, tmp_path / "a.db")
    done = next(iter(g.tasks))
    g.tasks[done]["status"] = "completed"
    g.counts["patch"] = 0
    s, _ = run(g, c, tmp_path / "b.db")  # fresh state database
    assert g.tasks[done]["status"] == "completed"
    assert g.counts["patch"] == 0 and s.reopened == 0
    assert_clean(g, 4)
    g.stop()
    c.stop()


@pytest.mark.parametrize(
    "task_done, assignment_submitted, expected",
    [
        (True, False, "not_submitted"),
        (True, True, "submitted"),
        (False, False, "not_submitted"),
        (False, True, "not_submitted"),
    ],
)
def test_adopted_state_submission(task_done, assignment_submitted, expected):
    assignment = SimpleNamespace(course_id=1, id=2, is_submitted=assignment_submitted)
    task = SimpleNamespace(id="T", is_completed=task_done, due_date=None, title="t")
    assert SyncEngine._adopted_state(assignment, task).last_seen_submission_state == expected


def test_dry_run_writes_nothing(env):
    g, c, db = env
    run(g, c, db, dry=True)
    assert not g.tasks and g.counts["batch"] == 0


@pytest.mark.parametrize("value", ["1", "true", "TRUE", "yes", "on", " On ", "maybe"])
def test_no_batch_values_that_disable(env, monkeypatch, value):
    g, c, db = env
    monkeypatch.setenv("LMSSYNC_NO_BATCH", value)
    assert batching_disabled()
    run(g, c, db)
    assert g.counts["batch"] == 0 and g.counts["post"] == 20


@pytest.mark.parametrize("value", ["", "0", "false", "False", "no", "off", "OFF"])
def test_no_batch_values_that_keep_batching(env, monkeypatch, value):
    g, c, db = env
    monkeypatch.setenv("LMSSYNC_NO_BATCH", value)
    assert not batching_disabled()
    run(g, c, db)
    assert g.counts["batch"] == 1 and g.counts["post"] == 0


def one_500_per_batch():
    """Every batch gets a 500 on its first item, which is never applied."""

    def batch_fn(reqs, h):
        out = [
            {
                "id": reqs[0]["id"],
                "status": 500,
                "body": {"error": {"code": "InternalServerError", "message": "boom"}},
            }
        ]
        out += [h.item(r) for r in reqs[1:]]
        h._send(200, {"responses": out})

    return batch_fn


def run_with_one_500_per_batch(tmp_path, n_tasks, monkeypatch):
    """Returns (stats, graph, settle sleeps, task-list reads) for n_tasks new assignments."""
    waits = (1.0, 2.0, 4.0, 8.0)
    sleeps: list[float] = []
    monkeypatch.setattr(time, "sleep", lambda s: sleeps.append(s) if s >= 1 else None)
    g = Graph().start()
    c = Canvas(courses=10, per_course=n_tasks // 10).start()
    try:
        g.tasks_page = 100_000  # one GET per list read, whatever the list size
        g.cfg["batch_fn"] = one_500_per_batch()
        stats, _ = run(g, c, tmp_path / "s.db", waits=waits)
        return stats, g, sleeps, g.counts["get"]
    finally:
        g.stop()
        c.stop()


def test_unknown_items_are_settled_once_however_many_batches(tmp_path, monkeypatch):
    results = {}
    for n in (10, 100, 500):
        (tmp_path / str(n)).mkdir()
        stats, g, sleeps, reads = run_with_one_500_per_batch(tmp_path / str(n), n, monkeypatch)
        assert stats.errors == 0 and stats.created == n
        assert_clean(g, n)
        results[n] = (sleeps, reads)

    longest_wait = 1.0 + 2.0  # two unchanged re-reads settle the count
    for n, (sleeps, reads) in results.items():
        assert sum(sleeps) <= longest_wait, (n, sleeps)
        assert reads <= 4, (n, reads)  # first read-back, then at most the settle re-reads
    # no growth with the number of batches
    assert results[500][0] == results[10][0]
    assert results[500][1] <= results[10][1] + 1


def test_many_unknown_items_stop_batching_for_the_run(tmp_path, monkeypatch):
    _, g, _, _ = run_with_one_500_per_batch(tmp_path, 500, monkeypatch)
    assert g.counts["batch"] <= 6 + 1  # more than 5 unknown items ends batching
    assert g.counts["post"] >= 380 and len(g.tasks) == 500  # the rest went one by one, once each
