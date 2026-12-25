"""Benchmark the Canvas assignment fetch against a local Canvas stub.

Usage:
    PYTHONPATH=. python bench/bench_canvas.py [--courses 8] [--per-course 25] [--latency 0.15] [--runs 5]

The stub can also return Canvas's 403 rate-limit response (throttle_first /
throttle_forever) so tests can exercise the backoff.
"""

from __future__ import annotations

import argparse
import json
import statistics
import sys
import threading
import time
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path

sys.dont_write_bytecode = True
PROJECT_ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(PROJECT_ROOT))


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


def main() -> None:
    parser = argparse.ArgumentParser()
    parser.add_argument("--courses", type=int, default=8)
    parser.add_argument("--per-course", type=int, default=25)
    parser.add_argument("--latency", type=float, default=0.15)
    parser.add_argument("--runs", type=int, default=5)
    args = parser.parse_args()

    from src.canvas.client import CanvasClient

    stub = CanvasStub(args.courses, args.per_course, args.latency)
    times = []
    for _ in range(args.runs):
        with CanvasClient(stub.url, "tok") as client:
            start = time.perf_counter()
            count = len(client.get_all_assignments())
            times.append(time.perf_counter() - start)
    print(f"canvas fetch {args.courses}x{args.per_course} ({count} assignments): "
          f"median {statistics.median(times):.2f}s min {min(times):.2f} max {max(times):.2f} "
          f"(n={args.runs})")


if __name__ == "__main__":
    main()
