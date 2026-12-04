"""list_filings, and looking up one filing's metadata, from the submissions API."""

from __future__ import annotations

import re
from collections.abc import Iterator
from dataclasses import dataclass
from datetime import date
from typing import Any

from .errors import invalid_argument
from .identifiers import document_id, require_issuer
from .identifiers import issuer_id as make_issuer_id
from .issuers import Issuers
from .paging import decode_cursor, encode_cursor, fingerprint, page_size
from .provenance import document_source
from .sec import SecClient, SecNotFound, archive_url

FORM_TITLES = {
    "10-K": "Annual report",
    "10-K405": "Annual report",
    "10-KT": "Transition report",
    "10-Q": "Quarterly report",
    "8-K": "Current report",
    "20-F": "Annual report (foreign private issuer)",
    "40-F": "Annual report (Canadian issuer)",
    "6-K": "Report of foreign private issuer",
    "DEF 14A": "Definitive proxy statement",
    "DEFA14A": "Additional proxy soliciting materials",
    "S-1": "Registration statement",
    "S-3": "Registration statement",
    "S-4": "Registration statement (business combination)",
    "S-8": "Registration statement (employee plans)",
    "F-1": "Registration statement (foreign issuer)",
    "3": "Initial statement of beneficial ownership",
    "4": "Statement of changes in beneficial ownership",
    "5": "Annual statement of beneficial ownership",
    "144": "Notice of proposed sale of securities",
    "11-K": "Annual report of employee stock plan",
    "SC 13G": "Beneficial ownership report (passive)",
    "SC 13D": "Beneficial ownership report",
    "SCHEDULE 13G": "Beneficial ownership report (passive)",
    "SCHEDULE 13D": "Beneficial ownership report",
    "CORRESP": "Correspondence with SEC staff",
    "UPLOAD": "SEC staff letter",
}
PERIODIC = {"10-K", "10-K405", "10-KT", "10-Q", "20-F", "40-F", "11-K"}

# Protocol-style type labels callers may use instead of SEC form types.
TYPE_ALIASES = {
    "annual_report": {"10-K", "10-K405", "10-KT", "20-F", "40-F"},
    "interim_report": {"10-Q", "6-K"},
    "material_event": {"8-K", "6-K"},
    "proxy": {"DEF 14A", "DEFA14A"},
    "insider_transaction": {"3", "4", "5"},
}


@dataclass(frozen=True)
class FilingRow:
    cik: int
    accession: str
    form: str
    filing_date: str
    report_date: str | None
    primary_document: str | None
    description: str | None
    items: str | None

    @property
    def document_id(self) -> str:
        return document_id(self.cik, self.accession, self.primary_document)

    @property
    def title(self) -> str:
        base = FORM_TITLES.get(self.form.removesuffix("/A"))
        title = (
            f"{self.form} {base}"
            if base
            else (
                self.form
                if not self.description or self.description == self.form
                else f"{self.form} {self.description}"
            )
        )
        if self.form.endswith("/A"):
            title += " (amendment)"
        if self.report_date and self.form.removesuffix("/A") in PERIODIC:
            title += f" for the period ended {self.report_date}"
        if self.items:
            title += f" (items {self.items.replace(',', ', ')})"
        return title

    def to_protocol(self) -> dict[str, Any]:
        out: dict[str, Any] = {
            "document_id": self.document_id,
            "issuer_id": make_issuer_id(self.cik),
            "title": self.title,
            "type": self.form,
            "filed_at": self.filing_date,
            "language": "en",
            "url": archive_url(self.cik, self.accession, self.primary_document),
            "accession_number": self.accession,
            "source": document_source(
                document_id=self.document_id,
                cik=self.cik,
                accession=self.accession,
                filename=self.primary_document,
                title=self.title,
                filed_at=self.filing_date,
            ),
        }
        if self.report_date:
            out["period_end"] = self.report_date
        return out


def _rows(cik: int, columns: dict[str, list]) -> Iterator[FilingRow]:
    accessions = columns.get("accessionNumber") or []
    n = len(accessions)

    def col(name: str) -> list:
        values = columns.get(name) or []
        return values if len(values) == n else [None] * n

    for acc, form, filed, report, primary, desc, items in zip(
        accessions,
        col("form"),
        col("filingDate"),
        col("reportDate"),
        col("primaryDocument"),
        col("primaryDocDescription"),
        col("items"),
        strict=True,
    ):
        yield FilingRow(
            cik=cik,
            accession=acc,
            form=form or "",
            filing_date=filed or "",
            report_date=report or None,
            primary_document=primary or None,
            description=desc or None,
            items=items or None,
        )


def _parse_date(value: str | None, name: str) -> date | None:
    if not value:
        return None
    try:
        return date.fromisoformat(value)
    except ValueError:
        raise invalid_argument(f"{name} must be a date like 2025-12-31.") from None


def _type_matcher(types: list[str] | None):
    if not types:
        return lambda form: True
    wanted: set[str] = set()
    for t in types:
        key = t.strip()
        wanted |= TYPE_ALIASES.get(key.lower(), {key.upper()})
    return lambda form: form.upper() in wanted


class Filings:
    def __init__(self, sec: SecClient, issuers: Issuers) -> None:
        self.sec = sec
        self.issuers = issuers

    def iter_rows(self, cik: int, *, older: bool = True, date_from: date | None = None) -> Iterator[FilingRow]:
        """All filings, newest first; older pages are fetched only when iteration reaches them."""
        sub = self.issuers.submissions(cik)
        filings = sub.get("filings") or {}
        yield from _rows(cik, filings.get("recent") or {})
        if not older:
            return
        for page in filings.get("files") or []:
            if date_from and page.get("filingTo") and page["filingTo"] < date_from.isoformat():
                return
            try:
                yield from _rows(cik, self.sec.submissions_page(page["name"]))
            except SecNotFound:
                continue

    def find(self, cik: int, accession: str) -> FilingRow | None:
        for row in self.iter_rows(cik):
            if row.accession == accession:
                return row
        return None

    def list_filings(
        self,
        *,
        issuer_id: str,
        date_from: str | None = None,
        date_to: str | None = None,
        types: list[str] | None = None,
        language: str | None = None,
        cursor: str | None = None,
        limit: int | None = None,
    ) -> dict[str, Any]:
        cik = require_issuer(issuer_id)
        start, end = _parse_date(date_from, "from"), _parse_date(date_to, "to")
        if start and end and start > end:
            raise invalid_argument("from is after to.")
        limit = page_size(limit)
        query_fp = fingerprint(cik=cik, start=start, end=end, types=sorted(types or []), language=language)
        offset = decode_cursor(cursor, query_fp)["o"]
        matches = _type_matcher(types)
        if language and not re.match(r"^en\b", language, re.IGNORECASE):
            return {"filings": [], "next_cursor": None}  # EDGAR filings are in English

        page: list[FilingRow] = []
        seen = 0
        has_more = False
        for row in self.iter_rows(cik, date_from=start):
            filed = row.filing_date
            if end and filed > end.isoformat():
                continue
            if start and filed < start.isoformat():
                continue
            if not matches(row.form):
                continue
            if seen >= offset + limit:
                has_more = True
                break
            if seen >= offset:
                page.append(row)
            seen += 1
        return {
            "filings": [row.to_protocol() for row in page],
            "next_cursor": encode_cursor(offset + limit, query_fp) if has_more else None,
        }
