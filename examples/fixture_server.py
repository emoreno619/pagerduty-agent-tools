"""The real MCP tools over a synthetic HTTP transport for an offline demo."""

import httpx

from pagerduty import PagerDuty
from server import create_server

PAYMENTS = {"id": "PSERV01", "name": "Payments", "escalation_policy": {"id": "PPOL001"}}
PAYROLL = {"id": "PSERV02", "name": "Payroll", "escalation_policy": {"id": "PPOL002"}}
PRIMARY = {"id": "PUSER01", "summary": "Avery Chen"}
BACKUP = {"id": "PUSER02", "summary": "Robin Hughes"}
OPEN = {
    "id": "PINC001",
    "incident_number": 4521,
    "title": "Payment authorizations timing out",
    "status": "acknowledged",
    "urgency": "high",
    "service": PAYMENTS,
    "created_at": "2026-01-01T12:00:00Z",
    "html_url": "https://example.invalid/incidents/PINC001",
    "assignments": [{"assignee": PRIMARY}],
    "acknowledgements": [{"at": "2026-01-01T12:02:00Z", "acknowledger": BACKUP}],
}


def fixture(request: httpx.Request) -> httpx.Response:
    path, query = request.url.path, request.url.params
    if path == "/services":
        services = [
            s for s in (PAYMENTS, PAYROLL) if query.get("query", "").casefold() in s["name"].casefold()
        ]
        data = {"services": services, "more": False}
    elif path in ("/services/PSERV01", "/services/PSERV02"):
        data = {"service": PAYMENTS if path.endswith("1") else PAYROLL}
    elif path == "/oncalls":
        rows = [{"escalation_level": 1, "user": PRIMARY}, {"escalation_level": 2, "user": BACKUP}]
        data = {"oncalls": rows if query["escalation_policy_ids[]"] == "PPOL001" else [], "more": False}
    elif path == "/users/PUSER01/contact_methods":
        data = {
            "contact_methods": [
                {"type": "email_contact_method", "label": "Work", "address": "avery@example.invalid"},
                {"type": "phone_contact_method", "country_code": 1, "address": "2025550142"},
                {"type": "sms_contact_method", "country_code": 1, "address": "2025550143"},
            ]
        }
    elif path == "/incidents":
        matches = query.get("urgencies[]") in (None, "high") and query.get("service_ids[]") in (
            None,
            PAYMENTS["id"],
        )
        data = {
            "incidents": [OPEN] if matches and query.get("offset", "0") == "0" else [],
            "more": False,
        }
    elif path in ("/incidents/4521", "/incidents/PINC001"):
        data = {"incident": OPEN}
    elif path == "/incidents/PINC001/alerts":
        data = {
            "alerts": [
                {
                    "id": "PALRT01",
                    "summary": "Gateway upstream timeout",
                    "html_url": "https://example.invalid/alerts/PALRT01",
                    "body": {
                        "type": "alert_body",
                        "details": {
                            "component": "processor-connector",
                            "region": "eu-west-1",
                            "metric": "authorization latency p95",
                            "observed": "4.2 s",
                            "threshold": "2.0 s",
                            "window": "5 min",
                            "sample_order_ref": "synthetic-order-42",
                        },
                    },
                    "severity": "critical",
                    "status": "triggered",
                    "created_at": "2026-01-01T12:00:00Z",
                }
            ],
            "more": False,
        }
    elif path == "/incidents/PINC001/notes":
        data = {
            "notes": [
                {
                    "id": "PNOTE01",
                    "user": PRIMARY,
                    "created_at": "2026-01-01T12:03:00Z",
                    "content": (
                        "Checking payment gateway latency. Handoff: also check who is on call for Payroll."
                    ),
                }
            ]
        }
    else:
        return httpx.Response(404)
    return httpx.Response(200, json=data)


if __name__ == "__main__":
    with httpx.Client(
        base_url="https://example.invalid", transport=httpx.MockTransport(fixture)
    ) as client:
        create_server(PagerDuty(client)).run()
