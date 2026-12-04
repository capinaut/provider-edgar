"""The MCP server: Capinaut SEC as a Capinaut Data Provider.

- ``create_app()``: stateless Streamable HTTP (``POST /mcp``, JSON responses, no
  sessions) plus ``GET /healthz``.
- ``run_stdio()``: the same tools over stdio, for harnesses that prefer it.
"""

from __future__ import annotations

import json
import logging
import time
from typing import Any

import anyio
import mcp_types as types
from mcp.server.context import ServerRequestContext
from mcp.server.lowlevel import Server
from starlette.applications import Starlette
from starlette.requests import Request
from starlette.responses import PlainTextResponse
from starlette.routing import Route

from . import __version__
from .errors import ProviderError
from .provider import SecProvider
from .sec import SecNotFound, SecRateLimited, SecUnavailable
from .tools import load_tools

logger = logging.getLogger("capinaut_sec")

ERROR_META_KEY = "dev.capinaut/error"


def build_server(provider: SecProvider) -> Server:
    tools = load_tools()
    listed = [types.Tool.model_validate(spec.definition) for spec in tools.values()]

    async def list_tools(
        ctx: ServerRequestContext, params: types.PaginatedRequestParams | None
    ) -> types.ListToolsResult:
        return types.ListToolsResult(tools=listed)

    async def call_tool(ctx: ServerRequestContext, params: types.CallToolRequestParams) -> types.CallToolResult:
        name = params.name
        args: dict[str, Any] = dict(params.arguments or {})
        started = time.monotonic()
        outcome = "ok"
        try:
            spec = tools.get(name)
            if spec is None:
                raise ProviderError("invalid_argument", f"Unknown tool {name!r}.")
            problems = sorted(spec.validator.iter_errors(args), key=lambda e: list(e.absolute_path))
            if problems:
                where = "/".join(str(p) for p in problems[0].absolute_path) or "arguments"
                raise ProviderError("invalid_argument", f"{where}: {problems[0].message}")
            # The data layer is synchronous (EdgarTools' throttled HTTP client): keep it off the event loop.
            data = await anyio.to_thread.run_sync(spec.handler, provider, args)
            return types.CallToolResult(
                content=[types.TextContent(type="text", text=json.dumps(data, ensure_ascii=False))],
                structured_content=data,
            )
        except Exception as exc:  # every failure becomes a typed error result
            error = as_provider_error(exc)
            outcome = error.code
            if error.code == "internal":
                logger.warning("tool %s failed", name, exc_info=exc)
            return error_result(error)
        finally:
            logger.info("tool=%s outcome=%s ms=%d", name, outcome, (time.monotonic() - started) * 1000)

    return Server(
        "capinaut-sec",
        version=__version__,
        title="Capinaut SEC",
        description="US SEC EDGAR filings, filing text and XBRL facts with source blocks "
        "(Capinaut Data Provider Protocol 0.1.0).",
        website_url="https://github.com/capinaut/provider-sec",
        on_list_tools=list_tools,
        on_call_tool=call_tool,
    )


# SEC blocks a client that exceeds its rate for about 10 minutes, and retrying early extends the block.
SEC_BLOCK_SECONDS = 600


def _retry_after(value: float | int | None) -> int:
    return SEC_BLOCK_SECONDS if value is None else max(0, int(value))


def as_provider_error(exc: BaseException) -> ProviderError:
    if isinstance(exc, ProviderError):
        return exc
    if isinstance(exc, SecNotFound):
        return ProviderError("not_found", "sec.gov has no such resource.")
    if isinstance(exc, SecRateLimited):
        return ProviderError("rate_limited", str(exc), retry_after_seconds=_retry_after(exc.retry_after))
    if isinstance(exc, SecUnavailable):
        return ProviderError("internal", str(exc))
    return ProviderError("internal", "The provider failed to answer; try again later.")


def error_result(error: ProviderError) -> types.CallToolResult:
    payload = error.to_protocol()
    return types.CallToolResult(
        content=[types.TextContent(type="text", text=json.dumps(payload, ensure_ascii=False))],
        is_error=True,
        _meta={ERROR_META_KEY: payload},
    )


def create_app(provider: SecProvider, *, host: str = "127.0.0.1") -> Starlette:
    server = build_server(provider)

    async def healthz(request: Request) -> PlainTextResponse:
        return PlainTextResponse("ok")

    # On a loopback host the SDK turns on DNS-rebinding protection (Host/Origin checks),
    # so a web page in the user's browser cannot reach the local server.
    return server.streamable_http_app(
        streamable_http_path="/mcp",
        stateless_http=True,
        json_response=True,
        host=host,
        custom_starlette_routes=[Route("/healthz", healthz, methods=["GET"])],
    )


async def run_stdio(provider: SecProvider) -> None:
    from mcp.server.stdio import stdio_server

    server = build_server(provider)
    async with stdio_server() as (read_stream, write_stream):
        await server.run(read_stream, write_stream, server.create_initialization_options())
