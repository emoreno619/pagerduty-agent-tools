"""Small read-only client for the PagerDuty REST API v2."""

import math
import time

import httpx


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


def retry_delay(headers: httpx.Headers) -> float:
    # PagerDuty's ratelimit-reset is seconds until reset.
    value = headers.get("retry-after") or headers.get("ratelimit-reset") or "1"
    try:
        delay = float(value)
    except ValueError:
        return math.inf
    return delay if math.isfinite(delay) and delay >= 0 else math.inf


class PagerDuty:
    def __init__(self, client: httpx.Client):
        self.client = client

    def get(self, path: str, **params) -> dict:
        try:
            response = self.client.get(path, params=params)
            if response.status_code == 429:
                delay = retry_delay(response.headers)
                if delay <= 1:
                    time.sleep(delay)
                    response = self.client.get(path, params=params)
        except httpx.RequestError:
            raise PagerDutyError("PagerDuty could not be reached. Retry the request.") from None

        status = response.status_code
        if status == 429:
            delay = retry_delay(response.headers)
            when = f"in {math.ceil(delay)} seconds" if math.isfinite(delay) else "later"
            raise PagerDutyError(f"PagerDuty rate limit reached. Retry {when}.", status)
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
