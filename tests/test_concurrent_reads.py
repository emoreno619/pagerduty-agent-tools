from concurrent.futures import Future, ThreadPoolExecutor
from threading import Barrier, Event

import httpx
import pytest

from pagerduty import PagerDuty, PagerDutyError


@pytest.mark.parametrize("outcome", ["success", "rate_limit", "read_timeout"])
def test_overlapping_reads_share_one_operation_and_later_reads_start_fresh(monkeypatch, outcome):
    entered, joined = Event(), Event()
    calls = []

    class ObservedFuture(Future):
        def result(self, timeout=None):
            joined.set()
            return super().result(timeout)

    monkeypatch.setattr("pagerduty.Future", ObservedFuture)
    monkeypatch.setattr("pagerduty.time.sleep", lambda _: None)

    def respond(request):
        calls.append(request.url)
        if len(calls) == 1:
            entered.set()
            assert joined.wait(5)
            if outcome == "rate_limit":
                return httpx.Response(429, headers={"retry-after": "30"})
        if outcome == "read_timeout" and len(calls) <= 2:
            raise httpx.ReadTimeout("timeout")
        return httpx.Response(200, json={"read": len(calls)})

    with httpx.Client(
        base_url="https://example.invalid", transport=httpx.MockTransport(respond)
    ) as client:
        api = PagerDuty(client)
        with ThreadPoolExecutor(2) as workers:
            first = workers.submit(api.get, "/incidents")
            assert entered.wait(5)
            second = workers.submit(api.get, "/incidents")
            if outcome == "success":
                left, right = first.result(5), second.result(5)
                assert left == right == {"read": 1} and left is not right
            else:
                message = "30 seconds" if outcome == "rate_limit" else "could not be reached"
                for result in (first, second):
                    with pytest.raises(PagerDutyError, match=message):
                        result.result(5)
        expected_attempts = 2 if outcome == "read_timeout" else 1
        assert len(calls) == expected_attempts
        assert api.get("/incidents") == {"read": expected_attempts + 1}


@pytest.mark.parametrize("boundary", ["filters", "credential"])
def test_distinct_reads_proceed_independently(boundary):
    both_in_transport = Barrier(2)

    def respond(request):
        both_in_transport.wait(timeout=5)
        return httpx.Response(
            200, json={"user": request.headers["X-Test-User"], "filter": request.url.query.decode()}
        )

    transport = httpx.MockTransport(respond)
    with (
        httpx.Client(
            base_url="https://example.invalid", headers={"X-Test-User": "a"}, transport=transport
        ) as a,
        httpx.Client(
            base_url="https://example.invalid", headers={"X-Test-User": "b"}, transport=transport
        ) as b,
        ThreadPoolExecutor(2) as workers,
    ):
        left = PagerDuty(a)
        right = PagerDuty(b) if boundary == "credential" else left
        urgency = "high" if boundary == "credential" else "low"
        first = workers.submit(left.get, "/incidents", urgency="high")
        second = workers.submit(right.get, "/incidents", urgency=urgency)
        assert first.result(5) == {"user": "a", "filter": "urgency=high"}
        assert second.result(5) == {
            "user": "b" if boundary == "credential" else "a",
            "filter": f"urgency={urgency}",
        }
