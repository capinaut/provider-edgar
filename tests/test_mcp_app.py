"""The MCP server in process over Streamable HTTP: tool list, results, typed errors, transport."""

from __future__ import annotations

from contextlib import asynccontextmanager
from itertools import count

import httpx
import pytest
from conftest import AAPL, AAPL_10K, assert_valid

from capinaut_edgar.app import create_app
from capinaut_edgar.tools import load_definitions

CORE = {
    "describe_provider",
    "resolve",
    "get_issuer",
    "list_filings",
    "search_documents",
    "read_document",
    "list_concepts",
    "get_facts",
}
HEADERS = {"Accept": "application/json, text/event-stream", "Content-Type": "application/json"}


class Client:
    def __init__(self, http: httpx.AsyncClient) -> None:
        self.http = http
        self.ids = count(1)

    async def rpc(self, method: str, params: dict | None = None, headers: dict | None = None) -> httpx.Response:
        body = {"jsonrpc": "2.0", "id": next(self.ids), "method": method}
        if params is not None:
            body["params"] = params
        return await self.http.post("/mcp", json=body, headers={**HEADERS, **(headers or {})})

    async def call(self, name: str, arguments: dict) -> dict:
        response = await self.rpc("tools/call", {"name": name, "arguments": arguments})
        assert response.status_code == 200, response.text
        return response.json()["result"]


@asynccontextmanager
async def serve(provider):
    app = create_app(provider)
    transport = httpx.ASGITransport(app=app)
    async with (
        app.router.lifespan_context(app),
        httpx.AsyncClient(transport=transport, base_url="http://127.0.0.1:8765") as http,
    ):
        yield Client(http)


async def test_tools_list_serves_the_protocol_definitions(provider):
    async with serve(provider) as client:
        response = await client.rpc("tools/list")
    assert response.status_code == 200
    tools = {t["name"]: t for t in response.json()["result"]["tools"]}
    assert set(tools) == CORE  # no capabilities declared, so no get_prices / get_fx / …
    bundled = {d["name"]: d for d in load_definitions()}
    for name, tool in tools.items():
        assert tool["annotations"]["readOnlyHint"] is True
        assert tool["annotations"]["idempotentHint"] is True
        assert tool["inputSchema"] == bundled[name]["inputSchema"]
        assert tool["outputSchema"] == bundled[name]["outputSchema"]


async def test_results_carry_structured_content_and_text(provider):
    async with serve(provider) as client:
        result = await client.call("resolve", {"ticker": "AAPL", "mic": "XNAS"})
    assert not result.get("isError")
    assert_valid("resolve", result["structuredContent"])
    assert result["content"][0]["type"] == "text"
    assert '"issuer_id": "0000320193"' in result["content"][0]["text"]


async def test_every_core_tool_answers_over_mcp(provider):
    calls = {
        "describe_provider": {},
        "get_issuer": {"issuer_id": AAPL},
        "list_filings": {"issuer_id": AAPL, "limit": 2},
        "read_document": {"document_id": AAPL_10K, "locator": {"section": "Item 1A"}, "max_chars": 500},
        "search_documents": {"query": "services revenue", "issuer_id": AAPL, "limit": 2},
        "list_concepts": {"issuer_id": AAPL, "limit": 5},
        "get_facts": {"issuer_id": AAPL, "concepts": ["us-gaap:Assets"], "limit": 3},
    }
    async with serve(provider) as client:
        for name, arguments in calls.items():
            result = await client.call(name, arguments)
            assert not result.get("isError"), result
            assert_valid(name, result["structuredContent"])


@pytest.mark.parametrize(
    ("name", "arguments", "code"),
    [
        ("get_issuer", {"issuer_id": "capinaut-conformance-does-not-exist"}, "not_found"),
        ("get_issuer", {}, "invalid_argument"),
        ("list_filings", {"issuer_id": AAPL, "from": "yesterday"}, "invalid_argument"),
        ("get_facts", {"issuer_id": AAPL, "concepts": []}, "invalid_argument"),
        ("read_document", {"document_id": AAPL_10K, "locator": {"section": "Item 42"}}, "not_found"),
        ("get_prices", {"listing_id": "XNAS:AAPL"}, "invalid_argument"),
    ],
)
async def test_errors_are_typed_and_carry_no_structured_content(provider, name, arguments, code):
    async with serve(provider) as client:
        result = await client.call(name, arguments)
    assert result["isError"] is True
    assert "structuredContent" not in result or result["structuredContent"] is None
    error = result["_meta"]["dev.capinaut/error"]
    assert error["error"]["code"] == code
    assert error["error"]["message"]
    assert code in result["content"][0]["text"]


async def test_sec_outage_is_an_internal_error(provider):
    # Replay has no recording for this CIK's submissions: like sec.gov being unreachable.
    async with serve(provider) as client:
        result = await client.call("get_issuer", {"issuer_id": "0000000002"})
    assert result["_meta"]["dev.capinaut/error"]["error"]["code"] == "internal"


async def test_healthz(provider):
    async with serve(provider) as client:
        response = await client.http.get("/healthz")
    assert response.status_code == 200 and response.text == "ok"


async def test_foreign_host_headers_are_refused(provider):
    """DNS-rebinding protection: a web page cannot reach the local server under another name."""
    async with serve(provider) as client:
        response = await client.rpc("tools/list", headers={"Host": "evil.example"})
    assert response.status_code in (400, 403, 421)
