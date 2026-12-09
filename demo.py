"""Exercise the tools through MCP over stdio. Defaults to the synthetic account."""

import argparse
import asyncio
import json
import os
import sys
from pathlib import Path

from mcp import ClientSession, StdioServerParameters, stdio_client


def server_params(live: bool) -> StdioServerParameters:
    env = {}
    args = ["-m", "examples.fixture_server"]
    if live:
        if not (token := os.environ.get("PAGERDUTY_API_TOKEN")):
            raise SystemExit("Set PAGERDUTY_API_TOKEN before running the live demo.")
        env["PAGERDUTY_API_TOKEN"] = token
        args = ["server.py"]
    return StdioServerParameters(
        command=sys.executable, args=args, env=env, cwd=Path(__file__).resolve().parent
    )


async def demo(live: bool, service: str):
    async with (
        stdio_client(server_params(live)) as (reader, writer),
        ClientSession(reader, writer) as client,
    ):
        await client.initialize()
        print("Tools:", ", ".join(t.name for t in (await client.list_tools()).tools))

        async def call(name, **arguments):
            result = await client.call_tool(name, arguments)
            if result.is_error:
                raise SystemExit(result.content[0].text)
            print(name, json.dumps(result.structured_content, indent=2))
            return result.structured_content

        coverage = await call("who_is_on_call", service=service)
        if coverage["status"] in ("confirmation_required", "ambiguous"):
            print("Choose a service from the candidates above, then rerun with --service <ID>.")
            return
        page = await call("list_open_incidents", urgency="high", limit=5)
        if page["incidents"]:
            await call("get_incident_context", incident=page["incidents"][0]["number"])


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument(
        "--live", action="store_true", help="Use the account attached to PAGERDUTY_API_TOKEN"
    )
    parser.add_argument(
        "--service", default="Payments", help="Service name or ID for the on-call lookup"
    )
    args = parser.parse_args()
    asyncio.run(demo(args.live, args.service))
