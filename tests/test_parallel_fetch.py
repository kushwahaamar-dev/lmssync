"""Parallel Canvas course fetch, against a local Canvas stub."""

from __future__ import annotations

import time
import types

import pytest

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
