"""Microsoft Graph API client for Outlook Tasks."""

import logging
import time
from pathlib import Path
from typing import Optional
from urllib.parse import urlsplit

import msal
import requests
from requests.adapters import HTTPAdapter
from urllib3.util.retry import Retry

from .models import (
    AuthenticationError,
    GraphAPIError,
    OutlookTask,
    TaskList,
    TaskStatus,
    build_update_payload,
)

logger = logging.getLogger(__name__)


class OutlookClient:
    """Client for Microsoft Graph API - Outlook Tasks (Microsoft To Do)."""

    GRAPH_BASE_URL = "https://graph.microsoft.com/v1.0"
    TASK_LISTS_ENDPOINT = "/me/todo/lists"
    TASKS_ENDPOINT = "/me/todo/lists/{list_id}/tasks"
    TASK_ENDPOINT = "/me/todo/lists/{list_id}/tasks/{task_id}"
    BATCH_LIMIT = 20

    def __init__(
        self,
        client_id: str,
        tenant_id: str,
        redirect_uri: str = "http://localhost:8400",
        scopes: tuple[str, ...] = ("Tasks.ReadWrite", "User.Read"),
        token_cache_path: Optional[Path] = None,
        timeout: float = 30.0,
        max_retries: int = 3,
    ):
        self.client_id = client_id
        self.tenant_id = tenant_id
        self.redirect_uri = redirect_uri
        self.scopes = list(scopes)
        self.token_cache_path = token_cache_path
        self.timeout = timeout
        self._max_retries = max_retries

        self._token_cache = msal.SerializableTokenCache()
        if self.token_cache_path and self.token_cache_path.exists():
            self._token_cache.deserialize(self.token_cache_path.read_text())

        self._msal_app = msal.PublicClientApplication(
            client_id,
            authority=f"https://login.microsoftonline.com/{tenant_id}",
            token_cache=self._token_cache,
        )
        self._access_token: Optional[str] = None

        self._session = requests.Session()
        retry_strategy = Retry(
            total=max_retries,
            backoff_factor=1,
            status_forcelist=[429, 500, 502, 503, 504],
            allowed_methods=["GET", "POST", "PATCH", "DELETE"],
        )
        self._session.mount("https://", HTTPAdapter(max_retries=retry_strategy))
        # $batch must never be resent by the transport: a dropped connection can
        # leave some items created, and a blind resend would duplicate them.
        self._batch_session = requests.Session()
        logger.info(f"Outlook client initialized for tenant {tenant_id}")

    def __repr__(self) -> str:
        return f"OutlookClient(client_id='{self.client_id[:8]}...', tenant_id='{self.tenant_id}')"

    def _save_token_cache(self) -> None:
        if self.token_cache_path and self._token_cache.has_state_changed:
            self.token_cache_path.parent.mkdir(parents=True, exist_ok=True)
            self.token_cache_path.write_text(self._token_cache.serialize())

    def authenticate(self) -> None:
        """Authenticate silently via cache or fall back to interactive OAuth."""
        logger.info("Authenticating with Microsoft Graph...")
        accounts = self._msal_app.get_accounts()
        if accounts:
            result = self._msal_app.acquire_token_silent(self.scopes, account=accounts[0])
            if result and "access_token" in result:
                self._access_token = result["access_token"]
                self._save_token_cache()
                logger.info("Silent authentication successful")
                return
            if result and "error" in result:
                logger.warning(f"Silent auth failed: {result.get('error_description')}")

        logger.info("Interactive authentication required. Opening browser...")
        result = self._msal_app.acquire_token_interactive(
            scopes=self.scopes, redirect_uri=self.redirect_uri
        )
        if "access_token" in result:
            self._access_token = result["access_token"]
            self._save_token_cache()
            logger.info("Interactive authentication successful")
        else:
            error_msg = result.get("error_description", result.get("error", "Unknown error"))
            logger.error(f"Authentication failed: {error_msg}")
            raise AuthenticationError(f"Authentication failed: {error_msg}")

    def _get_headers(self) -> dict[str, str]:
        if not self._access_token:
            raise AuthenticationError("Not authenticated. Call authenticate() first.")
        return {
            "Authorization": f"Bearer {self._access_token}",
            "Content-Type": "application/json",
        }

    def _make_request(
        self,
        method: str,
        endpoint: str,
        data: Optional[dict] = None,
        params: Optional[dict] = None,
        _attempt: int = 0,
        session: Optional[requests.Session] = None,
    ) -> dict | list | None:
        url = endpoint if endpoint.startswith("http") else f"{self.GRAPH_BASE_URL}{endpoint}"
        try:
            response = (session or self._session).request(
                method=method,
                url=url,
                headers=self._get_headers(),
                json=data,
                params=params,
                timeout=self.timeout,
            )
            if response.status_code == 429 and _attempt < self._max_retries:
                retry_after = int(response.headers.get("Retry-After", 60))
                logger.warning(f"Rate limited. Waiting {retry_after} seconds...")
                time.sleep(retry_after)
                return self._make_request(
                    method, endpoint, data, params, _attempt=_attempt + 1, session=session
                )

            if response.status_code == 401 and _attempt < 1:
                logger.info("Token expired, refreshing...")
                self._access_token = None
                self.authenticate()
                return self._make_request(
                    method, endpoint, data, params, _attempt=_attempt + 1, session=session
                )

            response.raise_for_status()
            return None if response.status_code == 204 else response.json()

        except requests.exceptions.HTTPError as e:
            error_msg = f"Graph API error: {e}"
            error_code = None
            try:
                error_body = e.response.json()
                if "error" in error_body:
                    error_msg = f"Graph API error: {error_body['error'].get('message', str(e))}"
                    error_code = error_body["error"].get("code")
            except (ValueError, AttributeError):
                pass
            logger.error(error_msg)
            raise GraphAPIError(
                error_msg,
                status_code=e.response.status_code if e.response is not None else None,
                error_code=error_code,
            ) from e
        except requests.exceptions.RequestException as e:
            error_msg = f"Graph request failed: {e}"
            logger.error(error_msg)
            raise GraphAPIError(error_msg) from e

    def _check_next_link(self, next_link: str, seen: set[str]) -> None:
        """Refuse nextLinks that loop or point away from the configured Graph host."""
        if next_link in seen:
            raise GraphAPIError(f"Graph returned a repeated @odata.nextLink, stopping: {next_link}")
        if next_link.startswith("http"):
            target = urlsplit(next_link)
            graph = urlsplit(self.GRAPH_BASE_URL)
            if (target.scheme, target.netloc.lower()) != (graph.scheme, graph.netloc.lower()):
                raise GraphAPIError(
                    f"Refusing to follow @odata.nextLink to {target.netloc}; "
                    f"the access token is only sent to {graph.netloc}"
                )

    def _get_pages(self, endpoint: str) -> list[dict]:
        pages: list[dict] = []
        seen: set[str] = set()
        next_link: str | None = endpoint
        while next_link:
            self._check_next_link(next_link, seen)
            seen.add(next_link)
            response = self._make_request("GET", next_link)
            pages.append(response)
            next_link = response.get("@odata.nextLink")
        return pages

    def get_task_lists(self) -> list[TaskList]:
        return [
            TaskList.from_api_response(item)
            for page in self._get_pages(self.TASK_LISTS_ENDPOINT)
            for item in page.get("value", [])
        ]

    def create_task_list(self, name: str) -> TaskList:
        logger.info(f"Creating task list: {name}")
        response = self._make_request("POST", self.TASK_LISTS_ENDPOINT, data={"displayName": name})
        return TaskList.from_api_response(response)

    def get_or_create_task_list(self, name: str) -> TaskList:
        for task_list in self.get_task_lists():
            if task_list.display_name == name:
                return task_list
        return self.create_task_list(name)

    def get_tasks(self, list_id: str) -> list[OutlookTask]:
        return [
            OutlookTask.from_api_response(item)
            for page in self._get_pages(self.TASKS_ENDPOINT.format(list_id=list_id))
            for item in page.get("value", [])
        ]

    def get_task(self, list_id: str, task_id: str) -> Optional[OutlookTask]:
        endpoint = self.TASK_ENDPOINT.format(list_id=list_id, task_id=task_id)
        try:
            return OutlookTask.from_api_response(self._make_request("GET", endpoint))
        except GraphAPIError as e:
            if e.status_code == 404:
                return None
            raise

    def create_task(self, list_id: str, task: OutlookTask) -> OutlookTask:
        logger.info(f"Creating task: {task.title}")
        endpoint = self.TASKS_ENDPOINT.format(list_id=list_id)
        return OutlookTask.from_api_response(
            self._make_request("POST", endpoint, data=task.to_api_payload())
        )

    def create_tasks_batch(
        self, list_id: str, tasks: list[OutlookTask]
    ) -> list[OutlookTask | GraphAPIError]:
        """Create up to BATCH_LIMIT tasks with one Graph $batch call.

        Returns one entry per input task, in order: the created task, or the
        GraphAPIError for that item. Items rejected with 429 are resent after their
        own Retry-After (a throttled item was not applied). Any other failure,
        including a 5xx, comes back as that item's error: a 5xx can follow a
        create that went through, so the caller must read the list back instead
        of resending. A whole-request failure raises GraphAPIError, and in that
        case the caller cannot assume the tasks were not created.
        """
        if len(tasks) > self.BATCH_LIMIT:
            raise ValueError(f"A Graph batch holds at most {self.BATCH_LIMIT} requests")
        endpoint = self.TASKS_ENDPOINT.format(list_id=list_id)
        results: list[Optional[OutlookTask | GraphAPIError]] = [None] * len(tasks)
        pending = list(range(len(tasks)))

        for attempt in range(self._max_retries + 1):
            body = {
                "requests": [
                    {
                        "id": str(i),
                        "method": "POST",
                        "url": endpoint,
                        "headers": {"Content-Type": "application/json"},
                        "body": tasks[i].to_api_payload(),
                    }
                    for i in pending
                ]
            }
            response = self._make_request("POST", "/$batch", data=body, session=self._batch_session)
            items = response.get("responses") if isinstance(response, dict) else None
            if not isinstance(items, list):
                raise GraphAPIError("Unexpected $batch response: no 'responses' list")
            replies = {str(r.get("id")): r for r in items if isinstance(r, dict)}
            if any(str(i) not in replies for i in pending):
                # Some items have no answer, so we cannot tell what happened to them.
                raise GraphAPIError("Unexpected $batch response: items missing from the reply")

            retry: list[int] = []
            wait = 0
            for i in pending:
                reply = replies[str(i)]
                status = reply.get("status")
                payload = reply.get("body") or {}
                if isinstance(status, int) and 200 <= status < 300:
                    try:
                        results[i] = OutlookTask.from_api_response(payload)
                    except (KeyError, ValueError, TypeError, AttributeError) as e:
                        raise GraphAPIError(f"Unexpected $batch item body: {e}") from e
                    continue
                error = payload.get("error", {}) if isinstance(payload, dict) else {}
                results[i] = GraphAPIError(
                    f"Graph API error: {error.get('message', status)}",
                    status_code=status,
                    error_code=error.get("code"),
                )
                if status == 429 and attempt < self._max_retries:
                    headers = {k.lower(): v for k, v in (reply.get("headers") or {}).items()}
                    try:
                        wait = max(wait, int(headers["retry-after"]))
                    except (KeyError, ValueError, TypeError):
                        wait = max(wait, 2**attempt)  # no usable Retry-After: back off exponentially
                    retry.append(i)
            if not retry:
                break
            logger.warning(f"{len(retry)} batched creates throttled. Waiting {wait} seconds...")
            time.sleep(wait)
            pending = retry

        return [r if r is not None else GraphAPIError("No result") for r in results]

    def update_task(self, list_id: str, task_id: str, updates: dict) -> OutlookTask:
        logger.info(f"Updating task {task_id}: {list(updates.keys())}")
        endpoint = self.TASK_ENDPOINT.format(list_id=list_id, task_id=task_id)
        response = self._make_request("PATCH", endpoint, data=build_update_payload(updates))
        return OutlookTask.from_api_response(response)

    def complete_task(self, list_id: str, task_id: str) -> OutlookTask:
        return self.update_task(list_id, task_id, {"status": TaskStatus.COMPLETED})

    def reopen_task(self, list_id: str, task_id: str) -> OutlookTask:
        return self.update_task(list_id, task_id, {"status": TaskStatus.NOT_STARTED})

    def delete_task(self, list_id: str, task_id: str) -> None:
        endpoint = self.TASK_ENDPOINT.format(list_id=list_id, task_id=task_id)
        self._make_request("DELETE", endpoint)

    def close(self) -> None:
        self._save_token_cache()
        self._session.close()
        self._batch_session.close()

    def __enter__(self) -> "OutlookClient":
        return self

    def __exit__(self, exc_type, exc_val, exc_tb) -> None:
        self.close()
