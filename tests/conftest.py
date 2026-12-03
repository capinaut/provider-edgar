"""Shared fixtures: a provider answering from recorded SEC responses, and schema checks."""

from __future__ import annotations

import os
from pathlib import Path

import pytest
from jsonschema import Draft202012Validator

FIXTURES = Path(__file__).parent / "fixtures" / "sec"

# EdgarTools reads these at import; keep tests away from the user's cache and stdin prompt.
os.environ.setdefault("EDGAR_IDENTITY", "Capinaut EDGAR tests tests@invalid.example")
os.environ.setdefault("EDGAR_LOCAL_DATA_DIR", str(Path(__file__).parent / ".edgar-cache"))

from capinaut_edgar.provider import EdgarProvider  # noqa: E402
from capinaut_edgar.sec import ReplayFetcher, SecClient  # noqa: E402
from capinaut_edgar.tools import load_definitions  # noqa: E402

AAPL = "0000320193"
TSMC = "0001046179"
AAPL_10K = "0000320193/0000320193-26-000026/aapl-20260926.htm"

_OUTPUT = {
    d["name"]: Draft202012Validator(d["outputSchema"], format_checker=Draft202012Validator.FORMAT_CHECKER)
    for d in load_definitions()
}


def assert_valid(tool: str, data: dict) -> dict:
    errors = sorted(_OUTPUT[tool].iter_errors(data), key=lambda e: list(e.absolute_path))
    assert not errors, f"{tool} output invalid: " + "; ".join(
        f"/{'/'.join(map(str, e.absolute_path))}: {e.message}" for e in errors[:5]
    )
    return data


@pytest.fixture
def provider() -> EdgarProvider:
    return EdgarProvider(SecClient(ReplayFetcher(FIXTURES)))
