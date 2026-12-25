"""Benchmark Canvas fetch and first-sync task creation against local HTTP stubs.

Canvas and Microsoft Graph are both stubbed on localhost, so the real
CanvasClient, OutlookClient, SyncEngine and SQLite store run end to end.
The Graph stub implements POST /me/todo/lists/{id}/tasks and POST /$batch,
caps concurrent requests per mailbox (429 when exceeded), and can inject
per-item 429s or drop the connection after N batch items.

Usage:
    PYTHONPATH=. python bench/bench_sync.py [--tasks 200] [--latency 0.15] [--runs 5]

Graph cost model (--model):
    rtt   single create = latency + 0.05s of server work; a batch pays one latency
          plus ceil(n/4) * 0.05s (Graph runs batch items at most 4 at a time).
    work  single create = 0.2s of pure server work, a batch = ceil(n/4) * 0.2s.
"""

from __future__ import annotations

import argparse
import json
import math
import statistics
import sys
import tempfile
import threading
import time
import types
from concurrent.futures import ThreadPoolExecutor
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path

sys.dont_write_bytecode = True
PROJECT_ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(PROJECT_ROOT))

MAILBOX_CONCURRENCY = 4


class _Server(ThreadingHTTPServer):
    daemon_threads = True


def _serve(handler: type) -> tuple[_Server, int]:
    server = _Server(("127.0.0.1", 0), handler)
    threading.Thread(target=server.serve_forever, daemon=True).start()
    return server, server.server_address[1]


class CanvasStub:
    def __init__(self, courses: int = 8, per_course: int = 25, latency: float = 0.15,
                 throttle_first: int = 0, throttle_forever: bool = False):
        stub = self
        self.throttle_left = throttle_first
        self.throttle_forever = throttle_forever
        self.throttled = 0
        self._lock = threading.Lock()

        class Handler(BaseHTTPRequestHandler):
            def log_message(self, *a: object) -> None:
                pass

            def do_GET(self) -> None:
                time.sleep(stub.latency)
                with stub._lock:
                    throttle = (stub.throttle_forever or stub.throttle_left > 0) and "/assignments" in self.path
                    if throttle:
                        stub.throttle_left -= 1
                        stub.throttled += 1
                if throttle:
                    raw = b'{"errors": [{"message": "403 Forbidden (Rate Limit Exceeded)"}]}'
                    self.send_response(403)
                    self.send_header("X-Rate-Limit-Remaining", "-0.5")
                    self.send_header("Content-Length", str(len(raw)))
                    self.end_headers()
                    self.wfile.write(raw)
                    return
                if self.path.startswith("/api/v1/courses/"):
                    cid = int(self.path.split("/")[4])
                    body = [
                        {
                            "id": cid * 1000 + i,
                            "name": f"A{i}",
                            "due_at": "2027-03-01T10:00:00Z",
                            "html_url": f"http://x/{i}",
                            "published": True,
                            "submission": {
                                "assignment_id": cid * 1000 + i,
                                "workflow_state": "unsubmitted",
                            },
                        }
                        for i in range(stub.per_course)
                    ]
                else:
                    body = [
                        {"id": c, "name": f"Course {c}", "course_code": f"C{c}",
                         "workflow_state": "available"}
                        for c in range(1, stub.courses + 1)
                    ]
                raw = json.dumps(body).encode()
                self.send_response(200)
                self.send_header("Content-Type", "application/json")
                self.send_header("Content-Length", str(len(raw)))
                self.end_headers()
                self.wfile.write(raw)

        self.courses, self.per_course, self.latency = courses, per_course, latency
        self.server, self.port = _serve(Handler)

    @property
    def url(self) -> str:
        return f"http://127.0.0.1:{self.port}"


class GraphStub:
    """Just enough of Microsoft To Do: task lists, task create, task list read, $batch."""

    def __init__(
        self,
        latency: float = 0.15,
        model: str = "rtt",
        item_429_every: int = 0,
        kill_after: int | None = None,
        reject_titles: tuple[str, ...] = (),
        item_503_every: int = 0,
        omit_retry_after: bool = False,
        fail_batches: list[int] | None = None,
        batch_unsupported: bool = False,
        bad_gateway_after_apply: bool = False,
    ):
        self.latency, self.model = latency, model
        self.item_429_every = item_429_every
        self.kill_after = kill_after
        self.reject_titles = reject_titles
        self.item_503_every = item_503_every
        self.omit_retry_after = omit_retry_after
        self.fail_batches = list(fail_batches or [])
        self.batch_unsupported = batch_unsupported
        self.bad_gateway_after_apply = bad_gateway_after_apply
        self.batch_sizes: list[int] = []
        self.tasks: dict[str, dict] = {}
        self.requests = 0
        self.batch_requests = 0
        self.limit_429s = 0
        self.item_429s = 0
        self.max_in_flight = 0
        self._in_flight = 0
        self._item_counter = 0
        self._lock = threading.Lock()
        stub = self

        class Handler(BaseHTTPRequestHandler):
            protocol_version = "HTTP/1.1"

            def log_message(self, *a: object) -> None:
                pass

            def _send(self, status: int, body: object, headers: dict | None = None) -> None:
                raw = json.dumps(body).encode()
                self.send_response(status)
                self.send_header("Content-Type", "application/json")
                self.send_header("Content-Length", str(len(raw)))
                for k, v in (headers or {}).items():
                    self.send_header(k, v)
                self.end_headers()
                self.wfile.write(raw)

            def _enter(self) -> bool:
                with stub._lock:
                    stub.requests += 1
                    stub._in_flight += 1
                    stub.max_in_flight = max(stub.max_in_flight, stub._in_flight)
                    over = stub._in_flight > MAILBOX_CONCURRENCY
                    if over:
                        stub.limit_429s += 1
                if over:
                    self._send(429, {"error": {"code": "TooManyRequests", "message": "limit"}},
                               {"Retry-After": "1"})
                return not over

            def _leave(self) -> None:
                with stub._lock:
                    stub._in_flight -= 1

            def do_GET(self) -> None:
                if not self._enter():
                    return self._leave()
                try:
                    time.sleep(stub.latency)
                    if self.path.endswith("/me/todo/lists"):
                        return self._send(200, {"value": [{"id": "L", "displayName": "Canvas Assignments"}]})
                    with stub._lock:
                        value = list(stub.tasks.values())
                    self._send(200, {"value": value})
                finally:
                    self._leave()

            def do_POST(self) -> None:
                length = int(self.headers.get("Content-Length", 0))
                payload = json.loads(self.rfile.read(length) or b"{}")
                if not self._enter():
                    return self._leave()
                try:
                    if self.path.endswith("/$batch"):
                        self._batch(payload)
                    else:
                        time.sleep(stub.latency + 0.05 if stub.model == "rtt" else 0.2)
                        self._send(*stub._create(payload))
                finally:
                    self._leave()

            def do_PATCH(self) -> None:
                length = int(self.headers.get("Content-Length", 0))
                payload = json.loads(self.rfile.read(length) or b"{}")
                task = stub.tasks.get(self.path.rsplit("/", 1)[-1])
                if task is None:
                    return self._send(404, {"error": {"code": "itemNotFound", "message": "gone"}})
                task.update(payload)
                self._send(200, task)

            def _batch(self, payload: dict) -> None:
                """Behaves as documented for JSON batching on learn.microsoft.com."""
                items = payload.get("requests", [])
                with stub._lock:
                    stub.batch_requests += 1
                    stub.batch_sizes.append(len(items))
                    scripted = stub.fail_batches.pop(0) if stub.fail_batches else None
                ids = [str(item.get("id", "")).lower() for item in items]
                if scripted is not None:
                    headers = {"Retry-After": "1"} if scripted == 429 else {}
                    return self._send(scripted, {"error": {"code": "scripted", "message": "x"}}, headers)
                if stub.batch_unsupported or len(items) > 20 or len(set(ids)) != len(ids):
                    return self._send(400, {"error": {"code": "BadRequest", "message": "bad batch"}})
                bad_gateway = stub.bad_gateway_after_apply
                stub.bad_gateway_after_apply = False
                # Graph hands Outlook at most four unordered items at a time.
                rounds = math.ceil(len(items) / MAILBOX_CONCURRENCY)
                time.sleep(stub.latency + 0.05 * rounds if stub.model == "rtt" else 0.2 * rounds)
                responses: list[dict] = []
                lock = threading.Lock()
                killed = threading.Event()

                def run(n_item: tuple[int, dict]) -> None:
                    n, item = n_item
                    if stub.kill_after is not None and n >= stub.kill_after:
                        killed.set()
                        return
                    with stub._lock:
                        stub._item_counter += 1
                        counter = stub._item_counter
                    if stub.item_429_every and counter % stub.item_429_every == 0:
                        stub.item_429s += 1
                        headers = {} if stub.omit_retry_after else {"Retry-After": "1"}
                        reply = {"id": item["id"], "status": 429, "headers": headers,
                                 "body": {"error": {"code": "TooManyRequests", "message": "slow"}}}
                    elif stub.item_503_every and counter % stub.item_503_every == 0:
                        reply = {"id": item["id"], "status": 503, "headers": {"Retry-After": "1"},
                                 "body": {"error": {"code": "serviceNotAvailable", "message": "x"}}}
                    elif item.get("body") is not None and "content-type" not in {
                        k.lower() for k in item.get("headers", {})
                    }:
                        reply = {"id": item["id"], "status": 400,
                                 "body": {"error": {"code": "BadRequest", "message": "Content-Type"}}}
                    else:
                        status, body = stub._create(item["body"])
                        reply = {"id": item["id"], "status": status,
                                 "headers": {"Content-Type": "application/json"}, "body": body}
                    with lock:
                        responses.append(reply)

                with ThreadPoolExecutor(MAILBOX_CONCURRENCY) as pool:
                    list(pool.map(run, enumerate(items)))
                if killed.is_set():
                    stub.kill_after = None  # drop the connection once, after applying the first N
                    self.close_connection = True
                    self.connection.shutdown(2)
                    return
                if bad_gateway:  # the creates were applied, but the caller never learns it
                    return self._send(502, {"error": {"code": "BadGateway", "message": "x"}})
                responses.reverse()  # responses may come back in any order
                self._send(200, {"responses": responses})

        self.server, self.port = _serve(Handler)

    def _create(self, payload: dict) -> tuple[int, dict]:
        if any(payload.get("title", "").endswith(t) for t in self.reject_titles):
            return 400, {"error": {"code": "invalidRequest", "message": "bad title"}}
        with self._lock:
            tid = f"t{len(self.tasks) + 1}"
            self.tasks[tid] = {"id": tid, **payload}
        return 201, self.tasks[tid]

    @property
    def url(self) -> str:
        return f"http://127.0.0.1:{self.port}"


def stub_msal() -> None:
    if "msal" not in sys.modules:
        mod = types.ModuleType("msal")
        mod.SerializableTokenCache = object  # type: ignore[attr-defined]
        mod.PublicClientApplication = object  # type: ignore[attr-defined]
        sys.modules["msal"] = mod


def make_outlook(graph: GraphStub, max_retries: int = 3):
    import msal

    from src.outlook.client import OutlookClient

    msal.SerializableTokenCache = lambda: types.SimpleNamespace(has_state_changed=False)  # type: ignore[attr-defined]
    msal.PublicClientApplication = lambda *a, **k: None  # type: ignore[attr-defined]
    client = OutlookClient("cid", "tid", max_retries=max_retries)
    client.GRAPH_BASE_URL = graph.url
    client._access_token = "test-token"
    return client


def timed(fn):
    start = time.perf_counter()
    result = fn()
    return time.perf_counter() - start, result


def summary(label: str, values: list[float]) -> None:
    print(f"{label}: median {statistics.median(values):.2f}s min {min(values):.2f} "
          f"max {max(values):.2f} (n={len(values)})")


def main() -> None:
    parser = argparse.ArgumentParser()
    parser.add_argument("--tasks", type=int, default=200)
    parser.add_argument("--latency", type=float, default=0.15)
    parser.add_argument("--runs", type=int, default=5)
    parser.add_argument("--courses", type=int, default=8)
    parser.add_argument("--per-course", type=int, default=25)
    parser.add_argument("--model", choices=["rtt", "work"], default="rtt")
    parser.add_argument("--item-429-every", type=int, default=0)
    args = parser.parse_args()

    stub_msal()
    from src.canvas.client import CanvasClient
    from src.storage.state_store import StateStore
    from src.sync.engine import SyncEngine

    canvas = CanvasStub(args.courses, args.per_course, args.latency)

    def fetch() -> int:
        with CanvasClient(canvas.url, "tok") as c:
            return len(c.get_all_assignments())

    summary(f"canvas fetch {args.courses}x{args.per_course}",
            [timed(fetch)[0] for _ in range(args.runs)])

    graph = GraphStub(args.latency, args.model, args.item_429_every)
    db = Path(tempfile.mkdtemp()) / "s.db"
    outlook = make_outlook(graph)

    def sync() -> object:
        with CanvasClient(canvas.url, "tok") as c:
            return SyncEngine(c, outlook, StateStore(db)).sync()

    elapsed, stats = timed(sync)
    print(f"first sync: {elapsed:.2f}s {stats}")
    print(f"  graph requests={graph.requests} batch={graph.batch_requests} "
          f"tasks={len(graph.tasks)} limit_429s={graph.limit_429s} item_429s={graph.item_429s} "
          f"max_in_flight={graph.max_in_flight}")
    summary("steady-state no-op sync", [timed(sync)[0] for _ in range(args.runs)])


if __name__ == "__main__":
    main()
