"""Source blocks (SPEC §4), kept in one place.

Everything this provider returns is either filed text or an XBRL fact exactly as SEC
publishes it, so the origin is ``as_filed`` throughout; nothing is computed, extracted
by a model, or translated.
"""

from __future__ import annotations

from datetime import UTC, datetime
from typing import Any

from .identifiers import issuer_id as make_issuer_id
from .sec import TICKERS_URL, archive_url

PROVIDER_ID = "capinaut-edgar"
PROVIDER_NAME = "Capinaut EDGAR"

LICENCE: dict[str, Any] = {
    "name": "SEC EDGAR public data",
    "redistribution": "allowed",
    "url": "https://www.sec.gov/about/privacy-information#dissemination",
    "notes": "Information presented on sec.gov is public and may be copied or further distributed "
    "without the SEC's permission; please cite the SEC as the source.",
}

AS_FILED: dict[str, Any] = {"kind": "as_filed"}


def now() -> str:
    return datetime.now(UTC).isoformat(timespec="seconds").replace("+00:00", "Z")


def _clean(block: dict[str, Any]) -> dict[str, Any]:
    return {k: v for k, v in block.items() if v is not None and v != {}}


def document_source(
    *,
    document_id: str,
    cik: int,
    accession: str,
    filename: str | None,
    title: str | None = None,
    filed_at: str | None = None,
    locator: dict[str, Any] | None = None,
    period: dict[str, Any] | None = None,
    language: str | None = "en",
) -> dict[str, Any]:
    return _clean(
        {
            "provider": PROVIDER_ID,
            "document_id": document_id,
            "url": archive_url(cik, accession, filename),
            "title": title,
            "issuer_id": make_issuer_id(cik),
            "locator": locator or None,
            "filed_at": filed_at,
            "period": period,
            "as_of": now(),
            "language": language,
            "licence": LICENCE,
            "origin": AS_FILED,
        }
    )


def submissions_source(cik: int, title: str) -> dict[str, Any]:
    """Issuer master data, as filed with SEC (the submissions API)."""
    return _clean(
        {
            "provider": PROVIDER_ID,
            "url": f"https://data.sec.gov/submissions/CIK{make_issuer_id(cik)}.json",
            "dataset": "sec-submissions",
            "title": title,
            "issuer_id": make_issuer_id(cik),
            "as_of": now(),
            "licence": LICENCE,
            "origin": AS_FILED,
        }
    )


def tickers_source(cik: int, title: str) -> dict[str, Any]:
    return _clean(
        {
            "provider": PROVIDER_ID,
            "url": TICKERS_URL,
            "dataset": "sec-company-tickers-exchange",
            "title": title,
            "issuer_id": make_issuer_id(cik),
            "as_of": now(),
            "licence": LICENCE,
            "origin": AS_FILED,
        }
    )
