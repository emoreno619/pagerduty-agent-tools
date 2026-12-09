# PagerDuty agent tools architecture

A responder can ask who is on call, which incidents are open, and what evidence is available for one incident. The MCP client manages the conversation. A local Python process translates each tool call into PagerDuty reads and returns structured results. PagerDuty owns the incident and scheduling data.

[Open the offline diagram sheet](docs/architecture-diagrams.html) in a browser from a local checkout for screen sharing. The same diagrams render inline on GitHub.

## Local system

```mermaid
flowchart LR
    accTitle: Local MCP architecture
    accDescr: One local server shares in-progress PagerDuty GETs under its credential. The investigation tools select up to six named alert diagnostics before returning incident context to the client over stdio.
    C["MCP client<br/>Claude Code or demo.py"]
    subgraph S["One local server process"]
        M["MCP SDK<br/>server.py"]
        T["Investigation tools<br/>Select up to six alert diagnostics"]
        H["PagerDuty client<br/>Share in-flight GETs"]
        M <--> T <--> H
    end
    E["Process environment"]
    P["PagerDuty<br/>REST API"]
    C <-->|stdio calls and results| M
    E -.->|API token| H
    H <-->|HTTPS GET| P
```

The client launches the server, discovers its three tool schemas, and calls them over stdin and stdout. The server builds one HTTP client with the token from `PAGERDUTY_API_TOKEN`. Anyone who can invoke that process can exercise the reads the token permits. Provision a read-only token in PagerDuty. The MCP `readOnlyHint` describes the tools to the client. The HTTP wrapper issues GETs, and PagerDuty enforces the credential’s permissions. [Server entry point](server.py) · [HTTP client](pagerduty.py) · [PagerDuty API keys](https://docs.pagerduty.com/account-admin/api-access-keys)

Incident titles, alert summaries, selected diagnostic values and responder notes reach the model as fields in tool results. A responder can write a note asking whoever reads it to look up another service. The server instructions and incident tool descriptions tell the client to use that text as evidence. Only the user's request authorizes additional calls or disclosure. The client enforces this distinction when it chooses its next action. The synthetic Payments fixture exercises that boundary with a note about Payroll. [Model rehearsal](README.md#connect-an-llm) · [Fixture](examples/fixture_server.py)

| Tool | Upstream reads on the successful path | What the responder can conclude |
| --- | --- | --- |
| `who_is_on_call` | Resolve service → query on-calls for its escalation policy → fetch contact methods for each distinct first-level responder on the page. | A page scans up to 100 on-call rows and fetches contacts for up to ten people. Continue with the same service ID and `as_of` instant. A denied contact read leaves the responder visible with contacts marked unavailable. |
| `list_open_incidents` | Optionally resolve service → query incidents with status, urgency and service filters applied upstream. | Triggered and acknowledged incidents of any age qualify. Assignees and current acknowledgers are separate fields. The live list can shift between offset pages. |
| `get_incident_context` | Resolve an incident ID or number → fetch alerts → fetch notes using the canonical incident ID. | The incident is required. An alert keeps its summary and any PagerDuty link when no diagnostic field matches. A failed optional section is marked unavailable while evidence from the other section stays usable. [Six-field contract and customer mapping criteria](README.md#how-much-alert-detail-belongs-in-a-handoff) |

The server keeps its HTTP connection pool in memory. The caller carries the service ID, filters and continuation fields between calls, so a new server process can continue a read against PagerDuty. The fixed on-call timestamp pins the question to the same instant. It does not freeze later corrections to a schedule.

A service-scoped incident question with a known ID normally costs two upstream GETs. A coverage question with three primary responders costs five GETs across the service, on-call and contact endpoints. The HTTP client sets a five-second timeout on each network operation. Repeating an entire tool call would reread successful sections and spend quota on them again.

Each upstream GET may make one extra attempt with the same URL and query. Connect or read errors and timeouts, plus HTTP 408, 429, 502, 503 and 504, share that allowance. If a read times out and the second attempt returns 429, the caller gets the rate-limit guidance immediately. A failed required read becomes a tool error. A failed optional read leaves that section unavailable and preserves the evidence already retrieved. [HTTP wrapper](pagerduty.py) · [Retry tests](tests/test_retries.py) · [Partial-result tests](tests/test_tools.py)

For those HTTP statuses, `Retry-After` takes precedence and accepts seconds or an HTTP date. A malformed value gets one immediate retry. On a 429 without that header, the client uses PagerDuty’s relative `ratelimit-reset`, defaults to one second when both headers are absent, and returns “retry later” for an unreadable reset. Other transient failures default to 200 milliseconds. A valid delay above one second returns to the caller immediately with the wait. Authentication and permission errors require a credential change. A generic 500 gives no indication when the same query might succeed. Both cases, local connection-pool exhaustion and malformed response bodies surface on the first attempt. The take-home keeps per-operation timeouts. The hosted design below adds a whole-call deadline to bound the combined latency of sequential reads. [HTTP Retry-After](https://www.rfc-editor.org/rfc/rfc9110#section-10.2.3)

## Concurrent clients, quota and freshness

The HTTP client shares an in-progress GET when another caller asks for the same URL and query with the same process credential. Both callers receive the outcome of that read, including any retry. Each decodes its own result. Once the read completes, the next call goes to PagerDuty. Different filters, pagination offsets, or on-call timestamps produce separate reads. Each stdio process has its own credential, connection pool and set of in-progress requests. [HTTP client](pagerduty.py) · [Concurrency tests](tests/test_concurrent_reads.py)

```mermaid
sequenceDiagram
    accTitle: Overlapping incident reads in one process
    accDescr: Two overlapping calls share one incident-list GET and its rate-limit error. A later independent call sends a fresh GET.
    participant A as Caller A
    participant B as Caller B
    participant H as PagerDuty client
    participant P as PagerDuty API
    A->>H: List open incidents
    H->>P: GET /incidents
    B->>H: Same query while A is waiting
    P-->>H: 429, retry after 30 seconds
    H-->>A: Rate-limit error and wait
    H-->>B: Same error and wait
    B->>H: Later call with the same query
    H->>P: Fresh GET /incidents
    P-->>H: Current incident list
    H-->>B: Return current list
```

In a synthetic burst, 64 simultaneous requests for incident 4521 needed 192 GETs before sharing. With sharing they needed six in one server process and 24 across eight processes. The single process handled two groups of overlapping calls. With just one caller in each of eight processes, all 24 GETs still went upstream. These were warm MCP sessions, three runs per arrangement, with 50 ms added to each synthetic GET. The counts show quota savings for repeated work in the same process. Production latency and the frequency of duplicate reads would need separate measurement.

In a separate run, the synthetic upstream allowed 12 GETs across eight processes and returned 429 with a 30-second wait for the rest. All eight callers received the core incident and explicit section errors. All 24 GETs were attempted. This is the failure case a cross-client budget would need to address.

| Decision | Tradeoff and when to revisit |
| --- | --- |
| Read completed answers fresh | A new incident can appear immediately after an empty list, an override can change who is on call, and a caller can lose access to contacts. Consider a short-lived cache for service metadata only if repeated reads materially consume quota, callers agree on acceptable staleness, and the cache accounts for changes in permissions. Service-name searches must still detect newly ambiguous matches. |
| Let a new read proceed after a 429 | The active GET honors its retry policy. A later independent request can try again. This can spend another request during the reset window. A cooldown stored in one process would leave other clients unaware, and an operation-specific limit could unnecessarily suppress healthy reads if applied to the whole account. |
| Coordinate budgets at a shared deployment boundary | Before hosting multiple clients on one quota, identify which workers, credentials and operations share it. Meter upstream attempts, including retries. Let those workers share admission decisions and the reset time, and apply caller authorization before sharing data. Track GETs per tool call, quota remaining, 429s and partial responses by operation. Recurring throttling across independent clients would also justify moving coordination into a shared service. [PagerDuty rate-limit scopes and headers](https://docs.pagerduty.com/developer/rest-api-rate-limits) |

## A partial service name takes two turns

```mermaid
sequenceDiagram
    accTitle: Confirming a service before listing incidents
    accDescr: The first call searches for Paym and returns a candidate. After the responder confirms Payments, the client retries with the service ID and the original low urgency filter.
    participant U as Responder
    participant C as MCP client
    participant S as Tool server
    participant P as PagerDuty
    U->>C: Any low-urgency incidents on Paym?
    C->>S: List open incidents for Paym, urgency low
    S->>P: Search services for Paym
    P-->>S: Payments, ID PSERV01
    S-->>C: confirmation_required and candidate
    C-->>U: Did you mean Payments?
    U->>C: Yes
    C->>S: Retry with PSERV01, urgency low
    S->>P: Resolve PSERV01, then list its open low-urgency incidents
    P-->>S: Empty page, no more results
    S-->>C: ok, empty incident list
    C-->>U: No open low-urgency incidents on Payments
```

This is the synthetic account’s result. The first tool call ends after service search. The client owns the question and waits for the next user message. A subsequent ID lookup trusts the client’s selection. A unique exact name takes the one-call path. Multiple candidates require a choice even when one name matches exactly. The offline server uses the production tool implementations with an in-memory HTTP fixture. [Service-selection contract](README.md#how-should-the-agent-select-a-service) · [Fixture](examples/fixture_server.py)

## Proposed hosted deployment

```mermaid
flowchart LR
    accTitle: Proposed multi-customer deployment
    accDescr: The proposed service verifies each caller and authorizes each read. Workers use a tenant credential and coordinate attempts and cooldowns across the workers sharing an upstream quota.
    C["Customer<br/>MCP client"]
    subgraph H["Hosted MCP service · proposed"]
        A["Authenticate caller<br/>and identify tenant"]
        Z["Authorize resource<br/>and requested fields"]
        T["Run authorized<br/>tool reads"]
        A --> Z --> T
        Q["Shared quota budget<br/>and cooldown"]
        T <-->|Each GET attempt| Q
    end
    V["Credential store"]
    P["Tenant's<br/>PagerDuty account"]
    C -->|HTTPS + access token| A
    V -.->|Scoped credential| T
    T <-->|HTTPS GET| P
```

The first deployment change is the trust boundary. Validate an access token issued for the hosted MCP service and derive the tenant and principal from trusted identity data. On every call, enforce the caller’s rights to the service or incident and to sensitive fields such as phone numbers and note text. Select the upstream PagerDuty credential using that verified identity. Keep retrieved note and alert content within the same tenant’s authorized model session. Apply a whole-call deadline and per-tenant request budgets. Workers that consume the same upstream quota would reserve each GET attempt, including retries, against a shared budget and honor its cooldown. Record tool, tenant, latency, rate limits and partial outcomes while excluding credentials, contact values and note bodies from telemetry. [MCP authorization](https://modelcontextprotocol.io/specification/latest/basic/authorization) · [PagerDuty authentication](https://docs.pagerduty.com/developer/authentication)

**If a write tool is added.** Today, repeating a lookup consumes quota and can return fresher data while leaving PagerDuty state intact. Adding an incident note changes that property. Authorize the write and confirm its target and text. Persist a tenant-scoped operation key bound to the incident and payload before dispatch. A repeated key with the same payload should return the recorded result. A different payload should be rejected. The note endpoint has no documented idempotency-key parameter. If the response is lost, compare upstream notes with the recorded operation. Matching note text alone can be ambiguous. Keep the outcome unknown for review when the evidence cannot establish whether the write succeeded. [Create an incident note](https://docs.pagerduty.com/developer/api/reference/rest/incidents/create-incident-note) · [HTTP idempotency](https://www.rfc-editor.org/rfc/rfc9110#section-9.2.2)
