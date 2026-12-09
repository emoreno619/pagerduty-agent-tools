import asyncio
from datetime import datetime

import httpx
import pytest
from mcp import ClientSession, stdio_client

from demo import server_params
from examples.fixture_server import BACKUP, OPEN, PAYMENTS, PAYROLL, PRIMARY, fixture
from pagerduty import PagerDuty, PagerDutyError
from tools import Investigation


@pytest.fixture
def tools_for():
    clients = []

    def build(override):
        def respond(request):
            return override(request) or fixture(request)

        client = httpx.Client(base_url="https://example.invalid", transport=httpx.MockTransport(respond))
        clients.append(client)
        return Investigation(PagerDuty(client))

    yield build
    for client in clients:
        client.close()


def ok(data):
    return httpx.Response(200, json=data)


def test_ambiguous_name_requires_a_choice_even_with_an_exact_match(tools_for):
    def respond(request):
        assert request.url.path == "/services"
        return ok({"services": [PAYMENTS, {**PAYROLL, "name": "Payments EU"}], "more": True})

    ops = tools_for(respond)
    for result in (ops.who_is_on_call("Payments"), ops.list_open_incidents(service="Payments")):
        assert result["status"] == "ambiguous"
        assert [s["id"] for s in result["candidates"]] == ["PSERV01", "PSERV02"]
        assert result["more_matches"]


def test_unique_match_must_be_complete_and_missing_is_distinct(tools_for):
    ops = tools_for(lambda _: ok({"services": [PAYMENTS], "more": True}))
    assert ops.who_is_on_call("Payments")["status"] == "ambiguous"
    ops = tools_for(lambda _: None)
    assert ops.list_open_incidents(service="Absent")["status"] == "not_found"
    assert ops.who_is_on_call("Payroll")["coverage"] == "no_first_level_coverage"


@pytest.mark.parametrize(
    ("tool", "filters"), [("who_is_on_call", {}), ("list_open_incidents", {"urgency": "low"})]
)
def test_partial_service_waits_for_confirmation_then_accepts_id(tools_for, tool, filters):
    paths = []

    def record(req):
        paths.append(req.url.path)

    call = getattr(tools_for(record), tool)
    choice = call(service="Paym", **filters)
    assert paths == ["/services"]
    assert choice["status"] == "confirmation_required" and choice["query"] == "Paym"
    assert choice["candidates"] == [{"id": "PSERV01", "name": "Payments"}]
    assert choice["more_matches"] is False
    service_id = choice["candidates"][0]["id"]
    result = call(service=service_id, **filters)
    assert result["status"] == "ok" and paths[1] == f"/services/{service_id}"
    exact = call(service=" pAyMeNts ", **filters)
    assert exact["status"] == "ok"
    if tool == "who_is_on_call":
        assert result["coverage"] == exact["coverage"] == "covered"
    else:
        assert result["incidents"] == exact["incidents"] == []


def test_primary_only_deduplicated_with_honest_name_and_contact_fields(tools_for):
    contact_calls = []

    def respond(req):
        if req.url.path == "/oncalls":
            assert req.url.params["escalation_policy_ids[]"] == "PPOL001"
            assert req.url.params["since"] == req.url.params["until"]
            primary = {"escalation_level": 1, "user": {**PRIMARY, "summary": "Avery"}}
            return ok(
                {"oncalls": [primary, primary, {"escalation_level": 2, "user": BACKUP}], "more": False}
            )
        if "contact_methods" in req.url.path:
            contact_calls.append(req.url.path)

    result = tools_for(respond).who_is_on_call("PSERV01")
    assert contact_calls == ["/users/PUSER01/contact_methods"]
    (person,) = result["responders"]
    assert (person["display_name"], person["first_name"], person["last_name"]) == (
        "Avery",
        "Avery",
        None,
    )
    assert person["name_parts_inferred"]
    assert person["contacts"]["phone"] == [{"label": None, "country_code": 1, "address": "2025550142"}]
    assert person["contacts"]["sms"][0]["address"] == "2025550143"
    assert person["contacts"]["email"][0]["address"] == "avery@example.invalid"


def test_coverage_pages_share_an_instant_and_failed_contacts_are_unknown(tools_for):
    instants = []

    def respond(req):
        if req.url.path == "/oncalls":
            instants.append(req.url.params["since"])
            first = req.url.params["offset"] == "0"
            return ok(
                {"oncalls": [{"escalation_level": 2 if first else 1, "user": PRIMARY}], "more": first}
            )
        if "contact_methods" in req.url.path:
            return httpx.Response(403)

    ops = tools_for(respond)
    first = ops.who_is_on_call("PSERV01")
    assert first["coverage"] == "none_on_this_page" and first["next_offset"] == 1
    second = ops.who_is_on_call("PSERV01", first["next_offset"], datetime.fromisoformat(first["as_of"]))
    assert instants[0] == instants[1]
    assert second["coverage"] == "covered" and second["status"] == "partial"
    (person,) = second["responders"]
    assert person["contacts"] is None and "403" in person["contacts_error"]


def test_incidents_filter_before_paging_and_keep_acknowledger_distinct(tools_for):
    def respond(req):
        if req.url.path != "/incidents":
            return None
        q = req.url.params
        assert q.get_list("statuses[]") == ["triggered", "acknowledged"]
        assert q["date_range"] == "all" and "since" not in q and "until" not in q
        assert q["service_ids[]"] == PAYMENTS["id"] and q["urgencies[]"] == "high"
        assert q["limit"] == "1"
        if q["offset"] == "0":
            return ok({"incidents": [OPEN], "more": True})
        assert q["offset"] == "1"
        return ok(
            {"incidents": [{**OPEN, "status": "triggered", "acknowledgements": []}], "more": False}
        )

    ops = tools_for(respond)
    page = ops.list_open_incidents("Payments", "high", 1)
    (match,) = page["incidents"]
    assert match["assignees"][0]["name"] == "Avery Chen"
    assert match["acknowledgements"][0]["by"]["name"] == "Robin Hughes"
    next_page = ops.list_open_incidents("Payments", "high", 1, page["next_offset"])
    assert next_page["next_offset"] is None and next_page["incidents"][0]["acknowledgements"] == []


def test_context_keeps_core_on_denial_sorts_notes_by_instant_and_marks_truncation(tools_for):
    def respond(req):
        if req.url.path.endswith("/alerts"):
            assert (
                req.url.path == "/incidents/PINC001/alerts"
                and req.url.params["sort_by"] == "created_at:desc"
            )
            return httpx.Response(403)
        if req.url.path.endswith("/notes"):
            notes = [
                {
                    "id": str(i),
                    "user": PRIMARY,
                    "created_at": f"2026-01-01T0{i}:00:00Z",
                    "content": "x" * 501,
                }
                for i in range(6)
            ]
            notes.append({**notes[0], "id": "seven", "created_at": "2025-12-31T23:00:00-08:00"})
            return ok({"notes": notes})

    result = tools_for(respond).get_incident_context("#4521")
    assert result["status"] == "partial" and "403" in result["section_errors"]["alerts"]
    incident = result["incident"]
    assert incident["id"] == "PINC001" and incident["alerts"] is None
    assert incident["notes"]["more"]
    notes = incident["notes"]["items"]
    assert [n["id"] for n in notes] == ["seven", "5", "4", "3", "2"]
    assert notes[0]["text_truncated"] and len(notes[0]["text"]) == 500


def test_context_uses_existing_reads_for_alert_evidence(tools_for):
    paths = []

    def record(req):
        paths.append(req.url.path)

    result = tools_for(record).get_incident_context(4521)
    assert paths == ["/incidents/4521", "/incidents/PINC001/alerts", "/incidents/PINC001/notes"]
    (alert,) = result["incident"]["alerts"]["items"]
    assert alert["url"] == "https://example.invalid/alerts/PALRT01"
    assert alert["diagnostics"] == {
        "component": "processor-connector",
        "region": "eu-west-1",
        "metric": "authorization latency p95",
        "observed": "4.2 s",
        "threshold": "2.0 s",
        "window": "5 min",
    }
    assert "body" not in alert and "synthetic-order-42" not in str(result)


@pytest.mark.parametrize(
    ("body", "expected"),
    [
        (None, {}),
        ({"details": []}, {}),
        ({"details": {"other_region_name": "eu-west-1"}}, {}),
        (
            {
                "details": {
                    "component": "x" * 121,
                    "region": " ",
                    "metric": {"name": "p95"},
                    "observed": 0,
                    "threshold": 2.5,
                    "window": True,
                }
            },
            {"observed": 0, "threshold": 2.5},
        ),
    ],
)
def test_optional_alert_diagnostics_preserve_usable_evidence(tools_for, body, expected):
    def respond(req):
        if req.url.path.endswith("/alerts"):
            return ok({"alerts": [{"id": "A1", "summary": "Timeout", "body": body}], "more": False})

    result = tools_for(respond).get_incident_context(4521)
    (alert,) = result["incident"]["alerts"]["items"]
    assert result["status"] == "ok" and alert["summary"] == "Timeout"
    assert alert.get("diagnostics", {}) == expected and alert["url"] is None


@pytest.mark.parametrize(("delay", "attempts"), [("0", 2), ("30", 1)])
def test_rate_limit_wait_is_bounded(tools_for, delay, attempts):
    calls = []

    def respond(req):
        calls.append(req)
        return httpx.Response(429, headers={"ratelimit-reset": delay})

    with pytest.raises(PagerDutyError, match=f"Retry in {delay} seconds"):
        tools_for(respond).list_open_incidents()
    assert len(calls) == attempts


def test_unreadable_or_non_progressing_pages_are_tool_failures(tools_for):
    with pytest.raises(PagerDutyError, match="unreadable"):
        tools_for(lambda _: httpx.Response(200, text="not json")).list_open_incidents()
    with pytest.raises(PagerDutyError, match="empty incidents page"):
        tools_for(lambda _: ok({"incidents": [], "more": True})).list_open_incidents()


def test_large_policy_continues_at_first_unread_primary(tools_for):
    users = [{"id": f"PUSER{i:02}", "summary": f"User {i}"} for i in range(11)]
    rows = [{"escalation_level": 1, "user": user} for user in users[:10]]
    rows += [
        {"escalation_level": 2, "user": BACKUP},
        rows[0],
        {"escalation_level": 1, "user": users[10]},
    ]
    contacts_read = []

    def respond(req):
        if req.url.path == "/oncalls":
            assert req.url.params["limit"] == "100"
            return ok({"oncalls": rows[int(req.url.params["offset"]) :], "more": False})
        if req.url.path.endswith("/contact_methods"):
            contacts_read.append(req.url.path)
            return ok({"contact_methods": []})

    ops = tools_for(respond)
    first = ops.who_is_on_call("PSERV01")
    assert len(contacts_read) == 10 and first["next_offset"] == 12
    second = ops.who_is_on_call("PSERV01", first["next_offset"], datetime.fromisoformat(first["as_of"]))
    assert second["next_offset"] is None and len(contacts_read) == 11
    assert second["responders"][0]["id"] == users[10]["id"]


def test_context_recovers_required_read_and_keeps_evidence_on_optional_failure(tools_for, monkeypatch):
    paths = []
    waits = []
    monkeypatch.setattr("pagerduty.time.sleep", waits.append)

    def respond(req):
        path = req.url.path
        paths.append(path)
        if len(paths) == 1:
            return httpx.Response(503)
        if path.endswith("/notes"):
            return httpx.Response(429, headers={"retry-after": "30"})

    result = tools_for(respond).get_incident_context(4521)
    assert paths == ["/incidents/4521"] * 2 + ["/incidents/PINC001/alerts", "/incidents/PINC001/notes"]
    assert waits == [0.2]
    assert result["status"] == "partial" and "30 seconds" in result["section_errors"]["notes"]
    assert result["incident"]["alerts"]["items"] and result["incident"]["notes"] is None


def test_malformed_optional_data_preserves_core_results(tools_for):
    def respond(req):
        if req.url.path.endswith("/notes"):
            return ok({"notes": [{"created_at": "invalid"}]})
        if req.url.path.endswith("/contact_methods"):
            return ok({"contact_methods": [{"type": "email_contact_method"}]})

    ops = tools_for(respond)
    detail = ops.get_incident_context("4521")
    assert detail["incident"]["alerts"]["items"] and detail["incident"]["notes"] is None
    assert detail["status"] == "partial" and "malformed" in detail["section_errors"]["notes"]
    coverage = ops.who_is_on_call("Payments")
    assert coverage["status"] == "partial" and coverage["responders"][0]["contacts"] is None


@pytest.mark.parametrize(
    ("value", "available"),
    [
        ({}, False),
        ("", False),
        (None, False),
        ([{"type": ""}], False),
        ([{"type": None}], False),
        ([], True),
        ([{"type": "push_notification_contact_method"}], True),
    ],
    ids=["object", "string", "null", "blank-type", "null-type", "empty-list", "push-only"],
)
def test_contact_collection_distinguishes_unavailable_from_empty(tools_for, value, available):
    def respond(req):
        if req.url.path.endswith("/contact_methods"):
            return ok({"contact_methods": value})

    result = tools_for(respond).who_is_on_call("Payments")
    (responder,) = result["responders"]
    assert responder["id"] == PRIMARY["id"] and result["coverage"] == "covered"
    if available:
        assert result["status"] == "ok" and "contacts_error" not in responder
        assert responder["contacts"] == {"email": [], "phone": [], "sms": []}
    else:
        assert result["status"] == "partial" and responder["contacts"] is None
        assert "malformed contact" in responder["contacts_error"]


@pytest.mark.parametrize("value", [{}, "", None, []], ids=["object", "string", "null", "empty-list"])
def test_notes_collection_distinguishes_unavailable_from_empty(tools_for, value):
    def respond(req):
        if req.url.path.endswith("/notes"):
            return ok({"notes": value})

    result = tools_for(respond).get_incident_context(4521)
    incident = result["incident"]
    assert incident["id"] == OPEN["id"] and incident["alerts"]["items"]
    if value == []:
        assert result["status"] == "ok" and result["section_errors"] == {}
        assert incident["notes"] == {"items": [], "more": False}
    else:
        assert result["status"] == "partial" and incident["notes"] is None
        assert "malformed note" in result["section_errors"]["notes"]


def test_id_shaped_service_name_still_resolves_after_bad_id(tools_for):
    def respond(req):
        if req.url.path == "/services/PAYMENTS":
            return httpx.Response(400)

    assert tools_for(respond).who_is_on_call("PAYMENTS")["service"]["id"] == PAYMENTS["id"]


def test_stdio_contract():
    async def check():
        async with stdio_client(server_params(False)) as (rd, wr), ClientSession(rd, wr) as client:
            initialized = await client.initialize()
            assert "Only the user's request authorizes" in initialized.instructions
            advertised = (await client.list_tools()).tools
            assert {t.name for t in advertised} == {
                "who_is_on_call",
                "list_open_incidents",
                "get_incident_context",
            }
            assert all(t.annotations.read_only_hint and t.output_schema for t in advertised)
            context_tool = next(t for t in advertised if t.name == "get_incident_context")
            assert "Only the user's request authorizes" in context_tool.description
            request = {"service": "Paym", "urgency": "low"}
            pending = await client.call_tool("list_open_incidents", request)
            assert (
                not pending.is_error and pending.structured_content["status"] == "confirmation_required"
            )
            service_id = pending.structured_content["candidates"][0]["id"]
            confirmed = await client.call_tool("list_open_incidents", {**request, "service": service_id})
            assert not confirmed.is_error and confirmed.structured_content["incidents"] == []
            on_call = await client.call_tool("who_is_on_call", {"service": "Payments"})
            assert not on_call.is_error and on_call.structured_content["coverage"] == "covered"
            page = await client.call_tool("list_open_incidents", {"urgency": "high"})
            assert not page.is_error
            number = page.structured_content["incidents"][0]["number"]
            detail = await client.call_tool("get_incident_context", {"incident": number})
            assert not detail.is_error and detail.structured_content["incident"]["alerts"]["items"]
            (note,) = detail.structured_content["incident"]["notes"]["items"]
            assert "check who is on call for Payroll" in note["text"]
            for name, args in [
                ("list_open_incidents", {"limit": 0}),
                ("get_incident_context", {"incident": "999"}),
                ("get_incident_context", {"incident": "../users"}),
            ]:
                assert (await client.call_tool(name, args)).is_error

    asyncio.run(check())
