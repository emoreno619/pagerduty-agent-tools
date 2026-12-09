import httpx
import pytest

from pagerduty import PagerDuty, PagerDutyError


@pytest.fixture
def upstream(monkeypatch):
    replies, requests, waits = [], [], []
    monkeypatch.setattr("pagerduty.time.sleep", waits.append)

    def respond(request):
        requests.append((request.method, str(request.url)))
        reply = replies.pop(0)
        if isinstance(reply, Exception):
            raise reply
        return reply

    with httpx.Client(
        base_url="https://example.invalid", transport=httpx.MockTransport(respond)
    ) as client:
        yield PagerDuty(client), replies, requests, waits


@pytest.mark.parametrize(
    "first",
    [
        httpx.ConnectError("refused"),
        httpx.ConnectTimeout("connect"),
        httpx.ReadError("closed"),
        httpx.ReadTimeout("read"),
        httpx.Response(408),
        httpx.Response(502),
        httpx.Response(503),
        httpx.Response(504),
        httpx.Response(429),
    ],
)
def test_transient_failure_replays_the_same_get_once(upstream, first):
    api, replies, requests, waits = upstream
    replies.extend([first, httpx.Response(200, json={"incidents": []})])
    assert api.get("/incidents", offset=4, limit=2) == {"incidents": []}
    assert requests == [("GET", "https://example.invalid/incidents?offset=4&limit=2")] * 2
    assert waits == ([1.0] if isinstance(first, httpx.Response) and first.status_code == 429 else [0.2])


@pytest.mark.parametrize(
    ("reply", "message"),
    [
        (httpx.Response(400), "400"),
        (httpx.Response(401), "401"),
        (httpx.Response(403), "403"),
        (httpx.Response(404), "404"),
        (httpx.Response(500), "500"),
        (httpx.Response(200, text="?"), "unreadable"),
        (httpx.PoolTimeout("busy"), "could not be reached"),
        (httpx.Response(503, headers={"retry-after": "5"}), "Retry in 5 seconds"),
        (httpx.Response(429, headers={"ratelimit-reset": "unknown"}), "Retry later"),
    ],
)
def test_nonretryable_or_deferred_failure_returns_immediately(upstream, reply, message):
    api, replies, requests, waits = upstream
    replies.append(reply)
    with pytest.raises(PagerDutyError, match=message):
        api.get("/incidents")
    assert len(requests) == 1 and waits == []


@pytest.mark.parametrize(
    ("first", "last", "message"),
    [
        (
            httpx.ReadTimeout("read"),
            httpx.Response(429, headers={"retry-after": "1"}),
            "Retry in 1 second",
        ),
        (
            httpx.Response(429, headers={"ratelimit-reset": "0"}),
            httpx.ConnectTimeout("connect"),
            "could not be reached",
        ),
        (
            httpx.Response(502),
            httpx.Response(503, headers={"retry-after": "7"}),
            "503. Retry in 7 seconds",
        ),
    ],
)
def test_mixed_failures_share_one_retry_and_report_the_last_failure(upstream, first, last, message):
    api, replies, requests, _ = upstream
    replies.extend([first, last])
    with pytest.raises(PagerDutyError, match=message):
        api.get("/incidents")
    assert len(requests) == 2


@pytest.mark.parametrize("status", [429, 503])
def test_unreadable_retry_after_gets_one_immediate_attempt(upstream, status):
    api, replies, requests, waits = upstream
    headers = {"retry-after": "unknown", "ratelimit-reset": "60"}
    replies.extend([httpx.Response(status, headers=headers), httpx.Response(status, headers=headers)])
    with pytest.raises(PagerDutyError, match="Retry later") as error:
        api.get("/incidents")
    assert error.value.status == status
    assert len(requests) == 2 and waits == []


def test_http_date_takes_precedence_and_only_short_waits_are_retried(upstream, monkeypatch):
    api, replies, requests, waits = upstream
    monkeypatch.setattr("pagerduty.time.time", lambda: 1_767_225_600)
    replies.extend(
        [
            httpx.Response(503, headers={"retry-after": "Thu, 01 Jan 2026 00:00:05 GMT"}),
            httpx.Response(
                429, headers={"retry-after": "Thu, 01 Jan 2026 00:00:01 GMT", "ratelimit-reset": "90"}
            ),
            httpx.Response(200, json={"incidents": []}),
        ]
    )
    with pytest.raises(PagerDutyError, match="503. Retry in 5 seconds"):
        api.get("/incidents")
    assert api.get("/incidents") == {"incidents": []}
    assert len(requests) == 3 and waits == [1.0]
