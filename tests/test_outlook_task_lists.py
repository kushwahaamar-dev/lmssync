"""Pagination of Graph task lists in OutlookClient."""

import pytest

from src.outlook.client import GraphAPIError, OutlookClient

NEXT = "https://graph.microsoft.com/v1.0/me/todo/lists?$skip=2"


class FakeGraph:
    """Stands in for OutlookClient._make_request, serving canned GET pages."""

    def __init__(self, pages):
        self.pages = list(pages)
        self.calls = []

    def __call__(self, method, endpoint, data=None, params=None, **kwargs):
        self.calls.append((method, endpoint, data))
        if method == "POST":
            return {"id": "new", "displayName": data["displayName"]}
        page = self.pages.pop(0)
        if isinstance(page, Exception):
            raise page
        return page

    def posts(self):
        return [c for c in self.calls if c[0] == "POST"]


def make_client(monkeypatch, pages):
    client = OutlookClient.__new__(OutlookClient)
    graph = FakeGraph(pages)
    monkeypatch.setattr(client, "_make_request", graph)
    return client, graph


def lst(i, name=None):
    return {"id": f"L{i}", "displayName": name or f"List {i}"}


def test_get_task_lists_follows_next_link(monkeypatch):
    client, graph = make_client(
        monkeypatch,
        [
            {"value": [lst(0), lst(1)], "@odata.nextLink": NEXT},
            {"value": [lst(2)]},
        ],
    )
    assert [t.id for t in client.get_task_lists()] == ["L0", "L1", "L2"]
    assert graph.calls[1][1] == NEXT


def test_get_or_create_finds_list_on_later_page(monkeypatch):
    client, graph = make_client(
        monkeypatch,
        [
            {"value": [lst(0), lst(1)], "@odata.nextLink": NEXT},
            {"value": [lst(2, "Canvas Assignments")]},
        ],
    )
    assert client.get_or_create_task_list("Canvas Assignments").id == "L2"
    assert not graph.posts()


def test_single_page_without_next_link(monkeypatch):
    client, graph = make_client(monkeypatch, [{"value": [lst(0)]}])
    assert [t.id for t in client.get_task_lists()] == ["L0"]
    assert len(graph.calls) == 1


def test_creates_list_when_absent_on_every_page(monkeypatch):
    client, graph = make_client(
        monkeypatch,
        [
            {"value": [lst(0)], "@odata.nextLink": NEXT},
            {"value": [lst(1)]},
        ],
    )
    created = client.get_or_create_task_list("Canvas Assignments")
    assert created.display_name == "Canvas Assignments"
    assert len(graph.posts()) == 1


def test_failing_second_page_raises_and_creates_nothing(monkeypatch):
    client, graph = make_client(
        monkeypatch,
        [
            {"value": [lst(0)], "@odata.nextLink": NEXT},
            GraphAPIError("boom", status_code=500),
        ],
    )
    with pytest.raises(GraphAPIError):
        client.get_or_create_task_list("Canvas Assignments")
    assert not graph.posts()
