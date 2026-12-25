"""Pagination against a local HTTP stub: loops, foreign hosts and long lists."""

import pytest
from stubs import Graph, make_outlook

from src.outlook.models import GraphAPIError


@pytest.fixture
def g():
    g = Graph().start()
    yield g
    g.stop()


def fill_lists(g, n, page):
    g.lists = [{"id": f"X{i}", "displayName": f"List{i}"} for i in range(n)]
    g.lists_page = page


def fill_tasks(g, n, page):
    for i in range(n):
        g.apply({"title": f"t{i}", "body": {"content": f"c{i}", "contentType": "text"}})
    g.tasks_page = page


def link(g, path, skip):
    return f"http://127.0.0.1:{g.port}/v1.0{path}?skip={skip}"


def test_many_pages(g):
    fill_lists(g, 1234, 100)
    assert len(make_outlook(g).get_task_lists()) == 1234
    assert g.counts["lists_get"] == 13


def test_exact_multiple_and_empty(g):
    fill_lists(g, 300, 100)
    assert len(make_outlook(g).get_task_lists()) == 300
    fill_lists(g, 0, 100)
    assert make_outlook(g).get_task_lists() == []


def test_empty_first_page_with_next_link_continues(g):
    fill_lists(g, 5, 100)
    g.cfg["page_hook"] = lambda out, skip, h: (
        {"value": [], "@odata.nextLink": link(g, "/me/todo/lists", 100)} if skip == 0 else None
    )
    assert make_outlook(g).get_task_lists() == []
    assert g.counts["lists_get"] == 2


def test_target_list_on_page_two_is_not_recreated(g):
    fill_lists(g, 120, 100)
    g.lists.append({"id": "T", "displayName": "Canvas Assignments"})
    assert make_outlook(g).get_or_create_task_list("Canvas Assignments").id == "T"
    assert g.counts["lists_post"] == 0


def test_page_two_failure_creates_no_list(g):
    fill_lists(g, 150, 100)

    def fail_page_two(m, path, body, h):
        if m == "GET" and "skip=100" in h.path:
            h._send(500, {"error": {"code": "x", "message": "boom"}})
            return True

    g.cfg["pre"] = fail_page_two
    with pytest.raises(GraphAPIError):
        make_outlook(g, transport_retry=False).get_or_create_task_list("Canvas Assignments")
    assert g.counts["lists_post"] == 0


def test_repeated_next_link_in_lists_stops_with_error(g):
    fill_lists(g, 5, 100)
    g.cfg["page_hook"] = lambda out, skip, h: {
        "value": out["value"],
        "@odata.nextLink": link(g, "/me/todo/lists", 0),
    }
    with pytest.raises(GraphAPIError, match="repeated @odata.nextLink"):
        make_outlook(g).get_task_lists()
    assert g.counts["lists_get"] == 2


def test_repeated_next_link_in_tasks_stops_with_error(g):
    fill_tasks(g, 5, 100)
    path = "/me/todo/lists/L1/tasks"
    g.cfg["page_hook"] = lambda out, skip, h: {
        "value": out["value"],
        "@odata.nextLink": link(g, path, 0),
    }
    with pytest.raises(GraphAPIError, match="repeated @odata.nextLink"):
        make_outlook(g).get_tasks("L1")
    assert g.counts["get"] == 2


def test_long_task_list_is_fully_read(g):
    fill_tasks(g, 250, 100)
    assert len(make_outlook(g).get_tasks("L1")) == 250
    assert g.counts["get"] == 3


@pytest.mark.parametrize("which", ["lists", "tasks"])
def test_token_never_sent_to_another_host(g, which):
    fill_lists(g, 5, 100)
    fill_tasks(g, 5, 100)
    other = Graph().start()
    seen = []
    other.cfg["pre"] = lambda m, p, b, h: seen.append(h.headers.get("Authorization"))
    foreign = f"http://127.0.0.1:{other.port}/v1.0/me/todo/lists?skip=0"
    g.cfg["page_hook"] = lambda out, skip, h: {"value": out["value"], "@odata.nextLink": foreign}
    o = make_outlook(g)
    try:
        with pytest.raises(GraphAPIError, match="Refusing to follow"):
            o.get_task_lists() if which == "lists" else o.get_tasks("L1")
    finally:
        other.stop()
    assert seen == []


def test_same_host_different_port_is_refused(g):
    fill_lists(g, 5, 100)
    g.cfg["page_hook"] = lambda out, skip, h: {
        "value": out["value"],
        "@odata.nextLink": f"http://127.0.0.1:{g.port + 1}/v1.0/me/todo/lists?skip=0",
    }
    with pytest.raises(GraphAPIError, match="Refusing to follow"):
        make_outlook(g).get_task_lists()


@pytest.mark.parametrize("code", [401, 403])
def test_auth_errors_carry_status_code(g, code):
    o = make_outlook(g, transport_retry=False)
    o.authenticate = lambda: setattr(o, "_access_token", "t2")
    g.cfg["pre"] = lambda m, p, b, h: (
        h._send(code, {"error": {"code": "denied", "message": "x"}}),
        True,
    )[1]
    with pytest.raises(GraphAPIError) as exc:
        o.get_task_lists()
    assert exc.value.status_code == code
