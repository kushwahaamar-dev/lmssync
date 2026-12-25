"""Canvas LMS API client: authentication, pagination, retries, and rate-limit handling."""

import logging
import threading
import time
from concurrent.futures import ThreadPoolExecutor
from contextlib import AbstractContextManager, nullcontext
from typing import Iterator, Optional
from urllib.parse import urljoin

import requests
from requests.adapters import HTTPAdapter
from urllib3.util.retry import Retry

from .models import Assignment, CanvasAPIError, Course, Submission

logger = logging.getLogger(__name__)


class _RateLimitGate:
    """One backoff shared by every worker of a client.

    When any request is rate limited, every worker pauses until the same deadline, and
    from then on requests go out one at a time for the rest of the client's life.
    """

    def __init__(self, backoff: float):
        self.backoff = backoff
        self.trips = 0
        self._lock = threading.Lock()
        self._resume_at = 0.0
        self._serial = threading.Lock()

    @property
    def tripped(self) -> bool:
        return self.trips > 0

    def wait(self) -> None:
        with self._lock:
            delay = self._resume_at - time.monotonic()
        if delay > 0:
            time.sleep(delay)

    def mark(self) -> int:
        """Note the current trip count before sending a request."""
        with self._lock:
            return self.trips

    def trip(self, seen: int) -> None:
        """Start a pause, unless one began while this request was in flight."""
        with self._lock:
            if self.trips == seen:
                self.trips += 1
                self._resume_at = time.monotonic() + self.backoff
        self.wait()

    def slot(self) -> AbstractContextManager:
        return self._serial if self.tripped else nullcontext()


class CanvasClient:
    """Client for Canvas LMS API."""

    RATE_LIMIT_BACKOFF = 10.0
    COURSES_ENDPOINT = "/api/v1/courses"
    ASSIGNMENTS_ENDPOINT = "/api/v1/courses/{course_id}/assignments"
    MAX_FETCH_WORKERS = 4
    SUBMISSION_ENDPOINT = "/api/v1/courses/{course_id}/assignments/{assignment_id}/submissions/self"

    def __init__(
        self,
        base_url: str,
        access_token: str,
        timeout: float = 30.0,
        max_retries: int = 3,
    ):
        self.base_url = base_url.rstrip("/")
        self._access_token = access_token
        self.timeout = timeout
        self._max_retries = max_retries
        self._gate = _RateLimitGate(self.RATE_LIMIT_BACKOFF)

        self._session = requests.Session()
        retry_strategy = Retry(
            total=max_retries,
            backoff_factor=1,
            status_forcelist=[429, 500, 502, 503, 504],
            allowed_methods=["GET"],
        )
        adapter = HTTPAdapter(max_retries=retry_strategy)
        self._session.mount("https://", adapter)
        self._session.mount("http://", adapter)
        self._session.headers.update({
            "Authorization": f"Bearer {self._access_token}",
            "Accept": "application/json",
            "Content-Type": "application/json",
        })
        logger.info(f"Canvas client initialized for {self.base_url}")

    def __repr__(self) -> str:
        return f"CanvasClient(base_url='{self.base_url}')"

    @staticmethod
    def _is_rate_limited(response: requests.Response) -> bool:
        if response.status_code != 403:
            return False
        remaining = response.headers.get("X-Rate-Limit-Remaining")
        return bool(remaining) and float(remaining) < 1

    def _get(self, url: str, params: dict | None) -> tuple[requests.Response, int]:
        """GET honouring the shared pause; returns the response and the trip count it was sent under."""
        self._gate.wait()
        with self._gate.slot():
            seen = self._gate.mark()
            return self._session.get(url, params=params, timeout=self.timeout), seen

    def _make_request(
        self,
        endpoint: str,
        params: Optional[dict] = None,
        _attempt: int = 0,
    ) -> dict | list:
        url = urljoin(self.base_url, endpoint)
        try:
            response, seen = self._get(url, params)
            if self._is_rate_limited(response) and _attempt < self._max_retries:
                logger.warning("Rate limited, pausing all Canvas requests before retry...")
                self._gate.trip(seen)
                return self._make_request(endpoint, params, _attempt=_attempt + 1)
            response.raise_for_status()
            return response.json()
        except requests.exceptions.HTTPError as e:
            error_msg = f"Canvas API error: {e}"
            try:
                error_body = e.response.json()
                if "errors" in error_body:
                    error_msg = f"Canvas API error: {error_body['errors']}"
            except (ValueError, AttributeError):
                pass
            logger.error(error_msg)
            raise CanvasAPIError(
                error_msg,
                status_code=e.response.status_code if e.response is not None else None,
            ) from e
        except requests.exceptions.RequestException as e:
            error_msg = f"Canvas request failed: {e}"
            logger.error(error_msg)
            raise CanvasAPIError(error_msg) from e

    def _paginate(self, endpoint: str, params: Optional[dict] = None) -> Iterator[dict]:
        query = dict(params or {})
        query.setdefault("per_page", 100)
        first_url = urljoin(self.base_url, endpoint)
        url: Optional[str] = first_url
        throttled = 0

        while url:
            try:
                response, seen = self._get(url, query if url == first_url else None)
                if self._is_rate_limited(response) and throttled < self._max_retries:
                    throttled += 1
                    logger.warning("Rate limited, pausing all Canvas requests before retry...")
                    self._gate.trip(seen)
                    continue
                response.raise_for_status()
                data = response.json()
                if isinstance(data, list):
                    yield from data
                else:
                    yield data

                url = None
                for link in response.headers.get("Link", "").split(","):
                    if 'rel="next"' in link:
                        url = link.split(";")[0].strip(" <>")
                        break
            except requests.exceptions.RequestException as e:
                logger.error(f"Pagination request failed: {e}")
                raise CanvasAPIError(f"Pagination failed: {e}") from e

    def get_active_courses(self) -> list[Course]:
        logger.info("Fetching active courses...")
        courses = []
        for course_data in self._paginate(
            self.COURSES_ENDPOINT, params={"enrollment_state": "active"}
        ):
            try:
                courses.append(Course.from_api_response(course_data))
            except (KeyError, ValueError) as e:
                logger.warning(f"Skipping malformed course data: {e}")
        logger.info(f"Found {len(courses)} active courses")
        return courses

    def get_assignments(self, course: Course) -> list[Assignment]:
        logger.info(f"Fetching assignments for course: {course.name}")
        endpoint = self.ASSIGNMENTS_ENDPOINT.format(course_id=course.id)
        assignments = []
        for data in self._paginate(endpoint, params={"include[]": "submission"}):
            try:
                if not data.get("published", True):
                    continue
                sub_data = data.get("submission")
                submission = Submission.from_api_response(sub_data) if sub_data else None
                assignments.append(
                    Assignment.from_api_response(
                        data,
                        course_id=course.id,
                        course_name=course.name,
                        submission=submission,
                    )
                )
            except (KeyError, ValueError) as e:
                logger.warning(f"Skipping malformed assignment data: {e}")
        logger.info(f"Found {len(assignments)} assignments in {course.name}")
        return assignments

    def get_submission(self, course_id: int, assignment_id: int) -> Optional[Submission]:
        endpoint = self.SUBMISSION_ENDPOINT.format(
            course_id=course_id, assignment_id=assignment_id
        )
        try:
            return Submission.from_api_response(self._make_request(endpoint))
        except CanvasAPIError as e:
            if e.status_code == 404:
                return None
            raise

    def get_all_assignments(self) -> list[Assignment]:
        courses = self.get_active_courses()
        all_assignments = []
        workers = min(self.MAX_FETCH_WORKERS, len(courses))
        if workers > 1:
            failed = threading.Event()

            def fetch(course: Course) -> list[Assignment]:
                if failed.is_set():  # another course already failed; don't start new work
                    return []
                try:
                    return self.get_assignments(course)
                except BaseException:
                    failed.set()
                    raise

            with ThreadPoolExecutor(max_workers=workers) as pool:
                futures = [pool.submit(fetch, course) for course in courses]
                for future in futures:
                    all_assignments.extend(future.result())
        else:
            for course in courses:
                all_assignments.extend(self.get_assignments(course))
        logger.info(f"Total assignments across all courses: {len(all_assignments)}")
        return all_assignments

    def close(self) -> None:
        self._session.close()

    def __enter__(self) -> "CanvasClient":
        return self

    def __exit__(self, exc_type, exc_val, exc_tb) -> None:
        self.close()
