"""The eight core tools: their protocol definitions and the data-layer call behind each.

Definitions (names, descriptions, annotations, input and output schemas) are served
verbatim from ``protocol_tools.json``, a vendored copy of the protocol's
``bundled/tools.json`` (capinaut-protocol 0.1.0). Refresh it from the protocol
repository rather than editing it here. Only the core tools are listed: this provider
declares no optional capabilities (no prices, estimates or events).
"""

from __future__ import annotations

import json
from collections.abc import Callable
from dataclasses import dataclass
from pathlib import Path
from typing import Any

from jsonschema import Draft202012Validator

from .provider import EdgarProvider

TOOLS_FILE = Path(__file__).with_name("protocol_tools.json")

Handler = Callable[[EdgarProvider, dict[str, Any]], dict[str, Any]]


@dataclass(frozen=True)
class ToolSpec:
    name: str
    definition: dict[str, Any]
    validator: Draft202012Validator
    handler: Handler


HANDLERS: dict[str, Handler] = {
    "describe_provider": lambda p, a: p.describe_provider(),
    "resolve": lambda p, a: p.issuers.resolve(
        query=a.get("query"),
        lei=a.get("lei"),
        isin=a.get("isin"),
        mic=a.get("mic"),
        ticker=a.get("ticker"),
        limit=a.get("limit"),
    ),
    "get_issuer": lambda p, a: p.issuers.get_issuer(a["issuer_id"]),
    "list_filings": lambda p, a: p.filings.list_filings(
        issuer_id=a["issuer_id"],
        date_from=a.get("from"),
        date_to=a.get("to"),
        types=a.get("types"),
        language=a.get("language"),
        cursor=a.get("cursor"),
        limit=a.get("limit"),
    ),
    "search_documents": lambda p, a: p.documents.search_documents(
        query=a["query"],
        issuer_id=a.get("issuer_id"),
        document_ids=a.get("document_ids"),
        date_from=a.get("from"),
        date_to=a.get("to"),
        language=a.get("language"),
        cursor=a.get("cursor"),
        limit=a.get("limit"),
    ),
    "read_document": lambda p, a: p.documents.read_document(
        document_id=a["document_id"],
        locator=a.get("locator"),
        cursor=a.get("cursor"),
        max_chars=a.get("max_chars"),
    ),
    "list_concepts": lambda p, a: p.facts.list_concepts(
        issuer_id=a["issuer_id"],
        query=a.get("query"),
        period_from=a.get("period_from"),
        period_to=a.get("period_to"),
        cursor=a.get("cursor"),
        limit=a.get("limit"),
    ),
    "get_facts": lambda p, a: p.facts.get_facts(
        issuer_id=a["issuer_id"],
        concepts=a["concepts"],
        period_from=a.get("period_from"),
        period_to=a.get("period_to"),
        consolidated=a.get("consolidated"),
        cursor=a.get("cursor"),
        limit=a.get("limit"),
    ),
}


def load_definitions() -> list[dict[str, Any]]:
    """The protocol's definitions of the tools this server offers (the core tools)."""
    definitions = json.loads(TOOLS_FILE.read_text(encoding="utf-8"))
    return [d for d in definitions if d["name"] in HANDLERS]


def load_tools() -> dict[str, ToolSpec]:
    tools = {}
    for definition in load_definitions():
        name = definition["name"]
        tools[name] = ToolSpec(
            name=name,
            definition=definition,
            validator=Draft202012Validator(
                definition["inputSchema"], format_checker=Draft202012Validator.FORMAT_CHECKER
            ),
            handler=HANDLERS[name],
        )
    missing = set(HANDLERS) - set(tools)
    if missing:
        raise RuntimeError(f"protocol_tools.json lacks definitions for {sorted(missing)}")
    return tools
