"""HTTP error responses must surface their status code on the API errors."""

import pytest
import requests

from src.canvas.client import CanvasClient
from src.canvas.models import CanvasAPIError
from src.outlook.client import GraphAPIError, OutlookClient


def error_response(status: int) -> requests.Response:
    response = requests.Response()
    response.status_code = status
    response._content = b'{"error": {"message": "nope", "code": "x"}, "errors": "nope"}'
    return response


class StubSession:
    def __init__(self, response):
        self.response = response

    def request(self, **kwargs):
        return self.response

    def get(self, *args, **kwargs):
        return self.response


def outlook_client(status):
    client = OutlookClient.__new__(OutlookClient)
    client._session = StubSession(error_response(status))
    client._access_token = "token"
    client.timeout = 1.0
    client._max_retries = 0
    return client


def canvas_client(status):
    client = CanvasClient.__new__(CanvasClient)
    client._session = StubSession(error_response(status))
    client.base_url = "https://canvas.example/"
    client.timeout = 1.0
    client._max_retries = 0
    return client


def test_error_response_is_falsy_which_is_why_truthiness_checks_fail():
    assert not error_response(404)


@pytest.mark.parametrize("status", [401, 403, 404, 500])
def test_graph_error_carries_status_code(status):
    client = outlook_client(status)
    if status == 401:
        # a 401 triggers one token refresh and a retry; keep that offline
        client.authenticate = lambda: setattr(client, "_access_token", "token")
    with pytest.raises(GraphAPIError) as exc:
        client._make_request("GET", "https://graph.example/x")
    assert exc.value.status_code == status


@pytest.mark.parametrize("status", [401, 403, 404, 500])
def test_canvas_error_carries_status_code(status):
    with pytest.raises(CanvasAPIError) as exc:
        canvas_client(status)._make_request("x")
    assert exc.value.status_code == status


def test_get_task_returns_none_on_404():
    assert outlook_client(404).get_task("list", "task") is None


def test_get_task_still_raises_on_other_errors():
    with pytest.raises(GraphAPIError):
        outlook_client(500).get_task("list", "task")
