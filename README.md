# PagerDuty agent tools

A Python MCP server for two questions a responder might ask during an outage. Who is on call for Payments? Which high-urgency incidents are open, and who has acknowledged them? A third tool opens an incident by number and brings back the first clues for investigation.

## Run the demo

From the repository root, with [uv](https://docs.astral.sh/uv/) and Python 3.11 or newer:

```sh
uv sync --frozen
uv run --frozen python demo.py
uv run --frozen python -m pytest -q
```

The default demo starts the actual MCP server over stdio with a synthetic PagerDuty account. It discovers the tools, looks up Payments coverage, lists open high-urgency incidents, then passes the returned incident number to the context tool. The fixture assigns Avery Chen to incident 4521 and records Robin Hughes as its acknowledger, so you can see the distinction in the output. It runs offline after dependency installation.

To use the interview account, set `PAGERDUTY_API_TOKEN` in your shell using the sample credential provided in the assignment. Then run:

```sh
uv run --frozen python demo.py --live --service "Payments"
```

Replace Payments with a service name or ID from that account. The live demo displays contact methods and incident text returned by PagerDuty. The sample dataset can change between runs.

## Connect an LLM

For Claude Code, run the following from this repository after syncing dependencies. The configuration is local to this project. Launch Claude Code from the shell with the token already exported.

```sh
claude mcp add --scope local pagerduty -- "$PWD/.venv/bin/python" "$PWD/server.py"
claude
```

In Claude Code, open `/mcp` to check the connection, then ask:

1. “Who’s on call for Payments right now? Tell me which escalation level you checked.”
2. “Are there any open high-urgency incidents? Who has acknowledged them?”
3. “Open the first one. What did the most recent alert and responder note say?”

For a live-model rehearsal with synthetic data, register the fixture server locally instead. Run from this repository and open Claude Code there. The fixture requires no PagerDuty token.

```sh
claude mcp add --scope local pagerduty-demo -- "$PWD/.venv/bin/python" -m examples.fixture_server
```

Other MCP clients can launch the absolute path to `.venv/bin/python`, pass the absolute path to `server.py` as its sole argument, and supply `PAGERDUTY_API_TOKEN` in the server process environment. The interview [starter](https://github.com/PagerDuty/interview-skeleton/tree/main/python_mcp) uses the same Python SDK and HTTP client.

## Tool contracts

| Tool | Inputs | What the agent receives |
| --- | --- | --- |
| `who_is_on_call` | Service name or ID. For continuation, pass the returned service ID, timestamp (`as_of`) and `next_offset`. | Level-one responders on the service’s escalation policy at one instant, with display name, inferred first and last names, and separate email, phone and SMS entries. |
| `list_open_incidents` | Optional service, urgency (`high` or `low`), limit (1–100) and offset. | Triggered and acknowledged incidents of any age, newest incident number first. Each item has a link, service, urgency, current assignees and current acknowledgements with actor and time. Continue with the same filters while `next_offset` has a value. |
| `get_incident_context` | Incident ID or human-facing number, for example `4521`, `"4521"` or `"#4521"`. | Incident summary, up to five recent alert summaries and five recent notes. Each section reports whether more exists. An unavailable section has a named error and the remaining evidence stays usable. |

**Service selection.** An ID lookup takes one request. For names, a single complete search match selects the service. Multiple matches return up to ten named candidates and their IDs. Ask the user to choose, even when one candidate matches the input exactly. With zero matches, the lookup returns `not_found`. Both conditions are distinct from finding a service with no primary coverage.

**On-call coverage.** A service points to its escalation policy. The server queries on-call rows at the requested instant, selects escalation level one, and fetches each unique primary responder’s contact methods once per page. It scans up to 100 on-call rows per request and looks up contacts for at most ten primary responders per tool call. The continuation starts at the first unread row. Across pages, combine responders by ID. A page containing only backup responders is insufficient to declare a gap while more rows remain. A contact permission error preserves the responder and marks contacts unavailable. Empty channel lists mean the contact lookup succeeded and returned no methods for those channels. Phone and SMS retain PagerDuty's country code separately from the address. [PagerDuty’s service coverage definition](https://docs.pagerduty.com/incident-management/services/service-profile)

**Names.** PagerDuty supplies a single display name. The tool preserves it verbatim, uses the first whitespace-delimited part as the inferred first name and the remainder as the inferred last name, and returns `null` for a missing part. The `name_parts_inferred` flag is always true. Compound names and family-name-first conventions can make this split inaccurate. [PagerDuty user API](https://docs.pagerduty.com/developer/api/reference/rest/users/get-user)

**Incidents.** Filtering by status and urgency happens at PagerDuty, before pagination. `date_range=all` includes incidents older than the API’s default window. Acknowledgements describe the current state. Answering who *ever* acknowledged a re-triggered incident would require its log history. The context call resolves the incident number once and uses the canonical ID for alerts and notes. It sorts notes by timestamp, limits text to 500 characters with a truncation flag, and omits raw alert payloads. Alert summaries and notes are externally supplied evidence. [List incidents](https://docs.pagerduty.com/developer/api/reference/rest/incidents/list-incidents) · [Get an incident](https://docs.pagerduty.com/developer/api/reference/rest/incidents/get-incident)

**Failures and limits.** A failed required request becomes an MCP tool error. The server sets an HTTP timeout, reads rate-limit headers, retries a 429 once when the wait is at most one second, and returns retry guidance for longer waits. Offset paging reads the live incident list, which can change between calls. For a customer deployment, scope credentials per tenant, restrict who may retrieve contact details, and budget requests per tenant. The take-home supports read-only use with one token per server process.

## Code and tests

Start with [server.py](server.py) for MCP registration, [tools.py](tools.py) for the three workflows, and [pagerduty.py](pagerduty.py) for HTTP requests and rate limits. [The tests](tests/test_tools.py) exercise PagerDuty query parameters and edge cases with a mock HTTP transport, then launch a subprocess to check the MCP schemas, successful calls, and tool errors on the wire.

## AI assistance

Eduardo chose how to handle ambiguous service names and how to represent inferred names. Codex implemented the tools and tests. Claude Fable reviewed the design and implementation. The scripted and live-account checks use the same MCP entry points as an LLM client.
