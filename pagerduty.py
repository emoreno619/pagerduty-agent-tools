"""Small read-only client for the PagerDuty REST API v2."""

import math
import time
from concurrent.futures import Future
from email.utils import parsedate_to_datetime
from threading import Lock

import httpx

RETRYABLE_STATUSES = {408, 429, 502, 503, 504}
RETRYABLE_NETWORK_ERRORS = (httpx.ConnectError, httpx.ConnectTimeout, httpx.ReadError, httpx.ReadTimeout)
TRANSIENT_DELAY = 0.2
MAX_RETRY_DELAY = 1.0


class PagerDutyError(Exception):
    def __init__(self, message: str, status: int | None = None):
        super().__init__(message)
        self.status = status


def request_client(token: str) -> httpx.Client:
    return httpx.Client(
        base_url="https://api.pagerduty.com",
        headers={
            "Authorization": f"Token token={token}",
            "Accept": "application/vnd.pagerduty+json;version=2",
        },
        timeout=5,
    )


def retry_delay(response: httpx.Response) -> float | None:
    """Return seconds to wait, or None for an unreadable header."""
    value = response.headers.get("retry-after")
    if value is None:
        if response.status_code != 429:
            return TRANSIENT_DELAY
        # PagerDuty's ratelimit-reset is seconds until reset.
        value = response.headers.get("ratelimit-reset", "1")
    try:
        delay = float(value)
    except ValueError:
        if "retry-after" not in response.headers:
            return None
        try:
            retry_at = parsedate_to_datetime(value)
            if retry_at.tzinfo is None:
                return None
            return max(0.0, retry_at.timestamp() - time.time())
        except (TypeError, ValueError, OverflowError):
            return None
    return delay if math.isfinite(delay) and delay >= 0 else None


class PagerDuty:
    def __init__(self, client: httpx.Client):
        self.client = client
        self._lock = Lock()
        self._in_flight: dict[httpx.URL, Future[httpx.Response]] = {}

    def _get_response(self, request: httpx.Request) -> httpx.Response:
        try:
            response = self.client.send(request)
        except RETRYABLE_NETWORK_ERRORS:
            delay = TRANSIENT_DELAY
        else:
            if response.status_code not in RETRYABLE_STATUSES:
                return response
            delay = retry_delay(response)
            if delay is None and "retry-after" in response.headers:
                delay = 0.0
            if delay is None or delay > MAX_RETRY_DELAY:
                return response

        if delay:
            time.sleep(delay)
        return self.client.send(request)

    def _shared_get(self, request: httpx.Request) -> httpx.Response:
        # Each instance owns one credential. The URL includes every encoded query parameter.
        key = request.url
        with self._lock:
            pending = self._in_flight.get(key)
            if pending is None:
                self._in_flight[key] = Future()
        if pending is not None:
            return pending.result()

        try:
            response = self._get_response(request)
        except BaseException as exc:
            # Release waiters even if the worker is interrupted.
            with self._lock:
                self._in_flight.pop(key).set_exception(exc)
            raise
        with self._lock:
            self._in_flight.pop(key).set_result(response)
        return response

    def get(self, path: str, **params) -> dict:
        try:
            response = self._shared_get(self.client.build_request("GET", path, params=params))
        except httpx.RequestError:
            raise PagerDutyError("PagerDuty could not be reached. Try again later.") from None

        status = response.status_code
        if status == 429 or (status in RETRYABLE_STATUSES and "retry-after" in response.headers):
            delay = retry_delay(response)
            when = "later"
            if delay is not None:
                seconds = math.ceil(delay)
                when = f"in {seconds} second{'s' if seconds != 1 else ''}"
            reason = "PagerDuty rate limit reached" if status == 429 else f"PagerDuty HTTP {status}"
            raise PagerDutyError(f"{reason}. Retry {when}.", status)
        if not response.is_success:
            hints = {
                401: "Check the API token.",
                403: "Check its read permissions.",
                404: "Check the identifier and account.",
                400: "Check the query and account capabilities.",
            }
            raise PagerDutyError(
                f"PagerDuty HTTP {status}. {hints.get(status, 'Try again later.')}", status
            )
        try:
            data = response.json()
        except ValueError:
            data = None
        if not isinstance(data, dict):
            raise PagerDutyError("PagerDuty returned an unreadable response.")
        return data


def page_end(page: dict, key: str, offset: int) -> int | None:
    """Return the first unread offset. Never treat an invalid page as complete."""
    if not isinstance(page.get(key), list) or not isinstance(page.get("more"), bool):
        raise PagerDutyError(f"PagerDuty returned an incomplete {key} page.")
    if not page["more"]:
        return None
    if not page[key]:
        raise PagerDutyError(f"PagerDuty returned an empty {key} page with more results.")
    return offset + len(page[key])
