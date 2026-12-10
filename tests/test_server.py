"""Exercise MCP over HTTP, including per-request credential isolation."""

import asyncio
import json
from pathlib import Path

import httpx
import pytest
from jsonschema import Draft202012Validator

from luma_mcp.server import create_app
from luma_mcp.tools import context

HEADERS = {
    "Accept": "application/json, text/event-stream",
    "MCP-Protocol-Version": "2025-03-26",
}

EMPTY_REQUEST_TOOLS = [
    ("calendars", "get_calendar"),
    ("calendars", "list_contact_tags"),
    ("calendars", "list_event_tags"),
    ("calendars", "list_calendar_admins"),
    ("organizations", "list_organization_admins"),
    ("miscellaneous", "get_self"),
]


@pytest.mark.parametrize(
    "hostname,origin,status",
    [
        ("luma-mcp-91nx.onrender.com", None, 200),
        ("luma-mcp-91nx.onrender.com", "https://luma-mcp-91nx.onrender.com", 200),
        ("luma-mcp-91nx.onrender.com", "https://untrusted.example", 403),
        ("untrusted.example", None, 421),
        ("localhost:8000", "http://localhost:6274", 200),
    ],
)
def test_render_transport_security(monkeypatch, hostname, origin, status):
    monkeypatch.setenv("RENDER_EXTERNAL_HOSTNAME", "luma-mcp-91nx.onrender.com")
    response = asyncio.run(request_from_host(hostname, origin))
    assert response.status_code == status
    if status == 200:
        assert "tools" in response.json()["result"]


def test_public_host_requires_configuration(monkeypatch):
    monkeypatch.delenv("RENDER_EXTERNAL_HOSTNAME", raising=False)
    response = asyncio.run(request_from_host("luma-mcp-91nx.onrender.com"))
    assert response.status_code == 421


async def request_from_host(hostname, origin=None):
    app = create_app()
    headers = {**HEADERS, **({"Origin": origin} if origin else {})}
    async with app.router.lifespan_context(app):
        async with httpx.AsyncClient(
            transport=httpx.ASGITransport(app),
            base_url=f"https://{hostname}",
            headers=headers,
        ) as http:
            return await http.post(
                "/mcp", json={"jsonrpc": "2.0", "id": 1, "method": "tools/list"}
            )


async def rpc(http, method, params=None, key=None):
    response = await http.post(
        "/mcp",
        headers={"X-Luma-API-Key": key} if key else {},
        json={"jsonrpc": "2.0", "id": 1, "method": method, "params": params or {}},
    )
    assert response.status_code == 200, response.text
    return response.json()


def test_http_initialize_and_discovery():
    asyncio.run(discover())


async def discover():
    app = create_app()
    async with app.router.lifespan_context(app):
        async with httpx.AsyncClient(
            transport=httpx.ASGITransport(app),
            base_url="http://localhost:8000",
            headers=HEADERS,
        ) as http:
            initialized = await rpc(
                http,
                "initialize",
                {
                    "protocolVersion": "2025-03-26",
                    "capabilities": {},
                    "clientInfo": {"name": "tests", "version": "1"},
                },
            )
            assert initialized["result"]["serverInfo"]["name"] == "Luma"
            tools = (await rpc(http, "tools/list"))["result"]["tools"]
    assert len(tools) == 74
    assert len({tool["name"] for tool in tools}) == len(tools)
    assert all("api_key" not in json.dumps(tool["inputSchema"]) for tool in tools)
    cancel = next(tool for tool in tools if tool["name"] == "cancel_event")
    assert cancel["annotations"]["destructiveHint"] is True
    membership = next(tool for tool in tools if tool["name"] == "update_member_status")
    assert membership["annotations"]["destructiveHint"] is True
    assert membership["annotations"]["idempotentHint"] is False


def test_http_tools_keep_concurrent_callers_separate(monkeypatch):
    seen = []

    def respond(request):
        seen.append(request.headers["x-luma-api-key"])
        return httpx.Response(200, json={"id": "evt-new"})

    monkeypatch.setattr(
        context,
        "http_client",
        lambda: httpx.AsyncClient(transport=httpx.MockTransport(respond)),
    )
    asyncio.run(call_concurrently())
    assert sorted(seen) == ["caller-a", "caller-b"]


async def call_concurrently():
    app = create_app()
    params = {
        "name": "create_event",
        "arguments": {
            "request": {
                "name": "Meetup",
                "start_at": "2026-11-12T00:00:00Z",
                "timezone": "America/Chicago",
            }
        },
    }
    async with app.router.lifespan_context(app):
        async with httpx.AsyncClient(
            transport=httpx.ASGITransport(app),
            base_url="http://localhost:8000",
            headers=HEADERS,
        ) as http:
            results = await asyncio.gather(
                *(
                    rpc(http, "tools/call", params, key)
                    for key in ["caller-a", "caller-b"]
                )
            )
            assert all(not result["result"].get("isError") for result in results)
            missing = await rpc(http, "tools/call", params)
            assert missing["result"]["isError"] is True


@pytest.mark.parametrize("domain,name", EMPTY_REQUEST_TOOLS)
@pytest.mark.parametrize(
    "arguments", [None, {"request": {}}], ids=["omitted", "explicit-empty"]
)
def test_empty_request_tools_execute_without_form_fields(
    monkeypatch, domain, name, arguments
):
    cases = json.loads(
        (Path(__file__).parent / "fixtures" / f"{domain}.json").read_text()
    )
    case = next(case for case in cases if case["operation"] == name)
    seen = []

    def respond(request):
        seen.append(request)
        return httpx.Response(200, json=case["response"])

    monkeypatch.setattr(
        context,
        "http_client",
        lambda: httpx.AsyncClient(transport=httpx.MockTransport(respond)),
    )
    result = asyncio.run(call_empty_request_tool(name, arguments))
    assert not result.get("isError"), result
    assert result["structuredContent"] == case["response"]
    assert len(seen) == 1 and seen[0].url.path == case["path"]
    assert not seen[0].url.params and not seen[0].content
    assert seen[0].headers["x-luma-api-key"] == "synthetic-key"


async def call_empty_request_tool(name, arguments):
    app = create_app()
    async with app.router.lifespan_context(app):
        async with httpx.AsyncClient(
            transport=httpx.ASGITransport(app),
            base_url="http://localhost:8000",
            headers=HEADERS,
        ) as http:
            tools = (await rpc(http, "tools/list"))["result"]["tools"]
            schema = next(tool["inputSchema"] for tool in tools if tool["name"] == name)
            assert "request" not in schema.get("required", [])
            Draft202012Validator(schema).validate({})
            params = {
                "name": name,
                **({"arguments": arguments} if arguments is not None else {}),
            }
            return (await rpc(http, "tools/call", params, key="synthetic-key"))[
                "result"
            ]
