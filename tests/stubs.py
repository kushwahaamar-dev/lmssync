"""Local Graph + Canvas stubs served on 127.0.0.1. No real Microsoft or Canvas endpoint is ever contacted."""

import json
import re
import socket
import threading
import time
import uuid
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from urllib.parse import parse_qs, urlparse

from requests.adapters import HTTPAdapter
from urllib3.util.retry import Retry


class Graph:
    def __init__(self, latency=0.0):
        self.latency = latency
        self.lists = [{"id": "L1", "displayName": "Canvas Assignments"}]
        self.tasks = {}  # id -> task dict (insertion ordered)
        self.lock = threading.RLock()
        self.counts = {
            "post": 0,
            "batch": 0,
            "get": 0,
            "patch": 0,
            "lists_get": 0,
            "lists_post": 0,
        }
        self.lists_page = 100
        self.tasks_page = 100
        self.cfg = {}
        self.fail_once = {}  # key -> remaining
        self.srv = None
        self.max_inflight = 0
        self._inflight = 0

    # -- storage
    def apply(self, body):
        with self.lock:
            tid = "T" + uuid.uuid4().hex[:8]
            t = dict(body)
            t["id"] = tid
            t.setdefault("status", "notStarted")
            t.setdefault("importance", "normal")
            t["createdDateTime"] = "2026-01-01T00:00:00Z"
            t["lastModifiedDateTime"] = "2026-01-01T00:00:00Z"
            self.tasks[tid] = t
            return t

    def titles(self):
        return sorted(t["title"] for t in self.tasks.values())

    def dupes(self):
        from collections import Counter

        return {
            k: v
            for k, v in Counter(
                t["body"]["content"] for t in self.tasks.values() if t.get("body")
            ).items()
            if v > 1
        }

    def start(self):
        g = self

        class H(BaseHTTPRequestHandler):
            protocol_version = "HTTP/1.1"

            def log_message(self, *a):
                pass

            def _send(self, code, obj=None, headers=None):
                data = b"" if obj is None else json.dumps(obj).encode()
                self.send_response(code)
                self.send_header("Content-Type", "application/json")
                self.send_header("Content-Length", str(len(data)))
                for k, v in (headers or {}).items():
                    self.send_header(k, v)
                self.end_headers()
                self.wfile.write(data)

            def _drop(self):
                self.close_connection = True
                try:
                    self.request.shutdown(socket.SHUT_RDWR)
                except OSError:
                    pass

            def _body(self):
                n = int(self.headers.get("Content-Length") or 0)
                return json.loads(self.rfile.read(n) or b"null")

            def do_GET(self):
                self.route("GET")

            def do_POST(self):
                self.route("POST")

            def do_PATCH(self):
                self.route("PATCH")

            def route(self, m):
                with g.lock:
                    g._inflight += 1
                    g.max_inflight = max(g.max_inflight, g._inflight)
                try:
                    time.sleep(g.latency)
                    self.route2(m)
                finally:
                    with g.lock:
                        g._inflight -= 1

            def route2(self, m):
                u = urlparse(self.path)
                path = u.path
                q = parse_qs(u.query)
                path = re.sub(r"^/v1\.0", "", path)
                body = self._body() if m in ("POST", "PATCH") else None
                hook = g.cfg.get("pre")
                if hook:
                    r = hook(m, path, body, self)
                    if r is not None:
                        return
                if m == "GET" and path == "/me/todo/lists":
                    g.counts["lists_get"] += 1
                    return self.page(g.lists, g.lists_page, q, "/v1.0/me/todo/lists")
                if m == "POST" and path == "/me/todo/lists":
                    g.counts["lists_post"] += 1
                    new_list = {
                        "id": f"L{len(g.lists) + 1}",
                        "displayName": body["displayName"],
                    }
                    g.lists.append(new_list)
                    return self._send(201, new_list)
                mt = re.match(r"^/me/todo/lists/([^/]+)/tasks$", path)
                if mt and m == "GET":
                    g.counts["get"] += 1
                    return self.page(list(g.tasks.values()), g.tasks_page, q, path)
                if mt and m == "POST":
                    g.counts["post"] += 1
                    t = g.apply(body)
                    f = g.cfg.get("single_after_apply")
                    if f and f(t, self):
                        return
                    return self._send(201, t)
                mp = re.match(r"^/me/todo/lists/([^/]+)/tasks/([^/]+)$", path)
                if mp and m == "PATCH":
                    g.counts["patch"] += 1
                    t = g.tasks.get(mp.group(2))
                    if not t:
                        return self._send(
                            404,
                            {"error": {"code": "ErrorItemNotFound", "message": "nf"}},
                        )
                    t.update(body)
                    return self._send(200, t)
                if mp and m == "GET":
                    t = g.tasks.get(mp.group(2))
                    if not t:
                        return self._send(
                            404,
                            {"error": {"code": "ErrorItemNotFound", "message": "nf"}},
                        )
                    return self._send(200, t)
                if m == "POST" and path == "/$batch":
                    return self.batch(body)
                self._send(404, {"error": {"code": "nf", "message": path}})

            def page(self, items, size, q, path):
                skip = int(q.get("skip", ["0"])[0])
                chunk = items[skip : skip + size]
                out = {"value": chunk}
                if skip + size < len(items):
                    out["@odata.nextLink"] = (
                        f"http://127.0.0.1:{g.port}{path}?skip={skip + size}"
                    )
                pf = g.cfg.get("page_hook")
                if pf:
                    out = pf(out, skip, self) or out
                self._send(200, out)

            def batch(self, body):
                g.counts["batch"] += 1
                reqs = body["requests"]
                if len(reqs) > 20 or len({r["id"] for r in reqs}) != len(reqs):
                    return self._send(
                        400, {"error": {"code": "BadRequest", "message": "bad batch"}}
                    )
                bf = g.cfg.get("batch_fn")
                if bf:
                    return bf(reqs, self)
                resp = [self.item(r) for r in reqs]
                self._send(200, {"responses": resp})

            def item(self, r):
                t = g.apply(r["body"])
                return {"id": r["id"], "status": 201, "body": t}

        self.srv = ThreadingHTTPServer(("127.0.0.1", 0), H)
        self.srv.daemon_threads = True
        self.port = self.srv.server_address[1]
        self.base = f"http://127.0.0.1:{self.port}/v1.0"
        threading.Thread(
            target=self.srv.serve_forever, kwargs={"poll_interval": 0.01}, daemon=True
        ).start()
        self.Handler = H
        return self

    def stop(self):
        self.srv.shutdown()
        self.srv.server_close()


class Canvas:
    def __init__(self, courses=4, per_course=5, latency=0.0, titles=None):
        self.latency = latency
        self.courses = courses
        self.per = per_course
        self.titles = titles or (lambda c, a: f"C{c}A{a}")
        self.hooks = {}
        self.cfg = {}
        self.inflight = 0
        self.max_inflight = 0
        self.lock = threading.Lock()
        self.reqs = []

    def start(self):
        c = self

        class H(BaseHTTPRequestHandler):
            protocol_version = "HTTP/1.1"

            def log_message(self, *a):
                pass

            def _send(self, code, obj, headers=None):
                data = json.dumps(obj).encode()
                self.send_response(code)
                self.send_header("Content-Type", "application/json")
                self.send_header("Content-Length", str(len(data)))
                for k, v in (headers or {}).items():
                    self.send_header(k, v)
                self.end_headers()
                self.wfile.write(data)

            def do_GET(self):
                with c.lock:
                    c.inflight += 1
                    c.max_inflight = max(c.max_inflight, c.inflight)
                    c.reqs.append(self.path)
                try:
                    time.sleep(c.latency)
                    h = c.cfg.get("hook")
                    if h and h(self) is not None:
                        return
                    p = urlparse(self.path).path
                    if p == "/api/v1/courses":
                        return self._send(
                            200,
                            [
                                {
                                    "id": i + 1,
                                    "name": f"Course{i + 1}",
                                    "course_code": f"CC{i + 1}",
                                    "enrollment_state": "active",
                                }
                                for i in range(c.courses)
                            ],
                        )
                    m = re.match(r"^/api/v1/courses/(\d+)/assignments$", p)
                    if m:
                        cid = int(m.group(1))
                        return self._send(
                            200,
                            [
                                {
                                    "id": cid * 1000 + a,
                                    "name": c.titles(cid, a),
                                    "html_url": f"https://x/c/{cid}/a/{a}",
                                    "due_at": "2026-12-30T12:00:00Z",
                                    "published": True,
                                    "course_id": cid,
                                }
                                for a in range(c.per)
                            ],
                        )
                    self._send(404, {"errors": "nf"})
                finally:
                    with c.lock:
                        c.inflight -= 1

        self.srv = ThreadingHTTPServer(("127.0.0.1", 0), H)
        self.srv.daemon_threads = True
        self.url = f"http://127.0.0.1:{self.srv.server_address[1]}"
        threading.Thread(
            target=self.srv.serve_forever, kwargs={"poll_interval": 0.01}, daemon=True
        ).start()
        return self

    def stop(self):
        self.srv.shutdown()
        self.srv.server_close()


def make_outlook(graph, transport_retry=True):
    from unittest import mock

    from src.outlook.client import OutlookClient

    with mock.patch("msal.PublicClientApplication", lambda *a, **k: None):
        o = OutlookClient("client-id-xyz", "tenant", max_retries=3)
    o.GRAPH_BASE_URL = graph.base
    o._access_token = "tok"
    if transport_retry:  # emulate the https:// retry adapter on http:// for the stub
        o._session.mount(
            "http://",
            HTTPAdapter(
                max_retries=Retry(
                    total=3,
                    backoff_factor=0,
                    status_forcelist=[429, 500, 502, 503, 504],
                    allowed_methods=["GET", "POST", "PATCH", "DELETE"],
                )
            ),
        )
    return o
