"""Parallel Canvas course fetch, against a local Canvas stub."""

from __future__ import annotations

import threading
import time
import types

import pytest
from stubs import Canvas

from bench.bench_canvas import CanvasStub
from src.canvas.client import CanvasClient
from src.canvas.models import CanvasAPIError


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


# --- Canvas rate limit with the thread pool ---------------------------------------


@pytest.fixture(autouse=True)
def fast_backoff(monkeypatch):
    monkeypatch.setattr(CanvasClient, "RATE_LIMIT_BACKOFF", 0.2)


def test_parallel_fetch_recovers_from_rate_limit_mid_fetch():
    stub = CanvasStub(courses=8, per_course=5, latency=0.0, throttle_first=6)
    with CanvasClient(stub.url, "tok") as c:
        ids = [a.id for a in c.get_all_assignments()]
    assert stub.throttled == 6
    assert ids == [cid * 1000 + i for cid in range(1, 9) for i in range(5)]  # no page lost


def test_permanent_rate_limit_gives_up_after_bounded_retries():
    stub = CanvasStub(courses=8, per_course=5, latency=0.0, throttle_forever=True)
    with CanvasClient(stub.url, "tok", max_retries=2) as c, pytest.raises(CanvasAPIError):
        c.get_all_assignments()
    # pauses are shared: far fewer than the 4 workers x 2 retries they would take alone
    assert 2 <= c._gate.trips < 4 * 2
    assert stub.throttled <= 4 * 3


def test_plain_403_is_not_retried():
    stub = CanvasStub(courses=2, per_course=1, latency=0.0)
    with CanvasClient(stub.url, "tok") as c:
        c._session.get = lambda *a, **k: types.SimpleNamespace(
            status_code=403, headers={}, json=lambda: {},
            raise_for_status=lambda: (_ for _ in ()).throw(
                __import__("requests").exceptions.HTTPError("403")),
        )
        with pytest.raises(CanvasAPIError):
            c.get_all_assignments()
    assert c._gate.trips == 0


def rate_limited_canvas(first_n: int, latency: float = 0.03):
    """Canvas stub that answers the first `first_n` assignment requests with a rate-limit 403."""
    canvas = Canvas(courses=8, per_course=3, latency=latency)
    seen: list[tuple[float, int]] = []  # (start time, requests in flight at start)
    left = [first_n]
    tripped_at: list[float] = []
    lock = threading.Lock()

    def hook(handler):
        with lock:
            seen.append((time.monotonic(), canvas.inflight))
            if "/assignments" in handler.path and left[0] > 0:
                left[0] -= 1
                if not tripped_at:
                    tripped_at.append(time.monotonic())
                handler._send(403, {"errors": "Rate Limit Exceeded"},
                              headers={"X-Rate-Limit-Remaining": "-0.5"})
                return True
        return None

    canvas.cfg["hook"] = hook
    return canvas.start(), seen, tripped_at


def test_one_rate_limit_pauses_every_worker():
    canvas, seen, tripped_at = rate_limited_canvas(first_n=1)
    try:
        with CanvasClient(canvas.url, "tok") as c:
            ids = [a.id for a in c.get_all_assignments()]
    finally:
        canvas.stop()
    assert len(ids) == 24
    t0 = tripped_at[0]
    # requests that were already in flight may land inside the pause; none may start after it
    # began unless it waited for the pause to end
    late_starts = [t for t, _ in seen if t0 + 0.06 < t < t0 + CanvasClient.RATE_LIMIT_BACKOFF - 0.03]
    assert late_starts == []


def test_after_a_rate_limit_the_rest_of_the_run_is_serial():
    canvas, seen, tripped_at = rate_limited_canvas(first_n=1)
    try:
        with CanvasClient(canvas.url, "tok") as c:
            c.get_all_assignments()
            assert c._gate.trips == 1
    finally:
        canvas.stop()
    after = [n for t, n in seen if t > tripped_at[0] + CanvasClient.RATE_LIMIT_BACKOFF]
    assert after and max(after) == 1
    assert canvas.max_inflight == 4  # it was parallel until the limit hit


def test_no_rate_limit_stays_parallel():
    canvas, _, _ = rate_limited_canvas(first_n=0)
    try:
        with CanvasClient(canvas.url, "tok") as c:
            c.get_all_assignments()
            assert c._gate.trips == 0
    finally:
        canvas.stop()
    assert canvas.max_inflight == 4
