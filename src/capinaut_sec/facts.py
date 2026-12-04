"""list_concepts and get_facts: XBRL facts as SEC publishes them (the companyfacts API).

- Values are exactly as filed: a decimal string in the filed unit, ``scale`` 0 (SEC's
  JSON gives whole values, not "in millions"), never converted or restated.
- The same fact repeated in later filings (as a comparative) is reported once, with
  the source of the *earliest* filing that reported it. A later filing that reports a
  *different* value for the same concept, unit and period (a restatement, or a rounded
  figure in another form such as a proxy statement) is a separate fact. When a period has
  more than one value, each carries ``variant`` 0, 1, … in the order first filed.
- companyfacts holds only entity-wide, undimensioned facts, so every fact is
  ``consolidated`` and has no ``dimensions``; ``consolidated: false`` matches nothing.
- Period labels follow the issuer's fiscal year (from its submissions):
  ``FY2026``, ``Q1 2026``, ``H1 2026``, ``9M 2026`` (the year in which the fiscal year
  ends); balances are labelled with their date.
"""

from __future__ import annotations

import calendar
import re
from dataclasses import dataclass
from datetime import date, timedelta
from decimal import Decimal, InvalidOperation
from typing import Any

from .errors import invalid_argument, not_found
from .filings import Filings
from .identifiers import document_id, require_issuer
from .issuers import Issuers
from .paging import decode_cursor, encode_cursor, fingerprint, page_size
from .provenance import document_source
from .sec import SecClient, SecNotFound

TAXONOMY_ORDER = {"us-gaap": 0, "ifrs-full": 1, "dei": 2, "srt": 3}
MAX_PERIOD_LABELS = 40
# ISO 4217 codes: XBRL also uses three-letter units that are not currencies (BOE, MCF, MWH, BBL, SQF).
_CURRENCIES = frozenset(
    """
AED AFN ALL AMD ANG AOA ARS AUD AWG AZN BAM BBD BDT BGN BHD BIF BMD BND BOB BRL BSD BTN BWP BYN BZD CAD CDF CHF
CLF CLP CNY COP CRC CUC CUP CVE CZK DJF DKK DOP DZD EGP ERN ETB EUR FJD FKP GBP GEL GHS GIP GMD GNF GTQ GYD HKD HNL HRK
HTG HUF IDR ILS INR IQD IRR ISK JMD JOD JPY KES KGS KHR KMF KPW KRW KWD KYD KZT LAK LBP LKR LRD LSL LYD MAD MDL MGA MKD
MMK MNT MOP MRU MUR MVR MWK MXN MYR MZN NAD NGN NIO NOK NPR NZD OMR PAB PEN PGK PHP PKR PLN PYG QAR RON RSD RUB RWF SAR
SBD SCR SDG SEK SGD SHP SLE SLL SOS SRD SSP STN SVC SYP SZL THB TJS TMT TND TOP TRY TTD TWD TZS UAH UGX USD UYU UZS VED
VES VND VUV WST XAF XCD XCG XOF XPF YER ZAR ZMW ZWG ZWL
""".split()
)


# -- periods ---------------------------------------------------------------------------


def _anniversary(year: int, month: int, day: int) -> date:
    return date(year, month, min(day, calendar.monthrange(year, month)[1]))


def fiscal_year_end_of(end: date, fye: tuple[int, int]) -> date:
    """The fiscal year end on or just after ``end`` (52/53-week years drift a few days)."""
    candidates = [_anniversary(y, *fye) for y in (end.year - 1, end.year, end.year + 1)]
    return min(c for c in candidates if c >= end - timedelta(days=7))


def make_period(start: str | None, end: str, fye: tuple[int, int] | None) -> dict[str, Any]:
    end_d = date.fromisoformat(end)
    if not start:
        return {"start": end, "end": end, "label": end, "cumulative": False, "instant": True}
    start_d = date.fromisoformat(start)
    days = (end_d - start_d).days + 1
    fy_end = fiscal_year_end_of(end_d, fye or (12, 31))
    year = fy_end.year
    months_left = round((fy_end - end_d).days / 30.44)
    period = {"start": start, "end": end, "cumulative": False}
    if 350 <= days <= 380:
        label = f"FY{year}"
    elif 80 <= days <= 100:
        quarter = 4 - round(months_left / 3)
        label = f"Q{quarter} {year}" if 1 <= quarter <= 4 else f"{start} to {end}"
    elif 170 <= days <= 195 and round(months_left / 3) == 2:
        label, period["cumulative"] = f"H1 {year}", True
    elif 170 <= days <= 195 and round(months_left / 3) == 0:
        label = f"H2 {year}"
    elif 260 <= days <= 285 and round(months_left / 3) == 1:
        label, period["cumulative"] = f"9M {year}", True
    else:
        label = f"{start} to {end}"
    period["label"] = label
    return period


# -- values ----------------------------------------------------------------------------


def decimal_string(raw: Any) -> str | None:
    if isinstance(raw, bool) or raw is None:
        return None
    try:
        number = Decimal(str(raw))
    except InvalidOperation:
        return None
    if not number.is_finite():
        return None
    text = format(number, "f")
    if "." in text:
        text = text.rstrip("0").rstrip(".")
    if text in {"-0", ""}:
        text = "0"
    return text


def make_value(raw: Any, unit: str) -> dict[str, Any] | None:
    number = decimal_string(raw)
    if number is None:
        return None
    value: dict[str, Any] = {"value": number, "scale": 0}
    upper = unit.upper()
    numerator, slash, denominator = unit.partition("/")
    if unit in _CURRENCIES:
        value.update(unit="currency", currency=unit)
    elif slash and numerator in _CURRENCIES and denominator.lower() == "shares":
        value.update(unit="per_share", currency=numerator)
    elif upper == "SHARES":
        value["unit"] = "shares"
    elif upper == "PURE":
        value["unit"] = "pure"
    else:
        value.update(unit="other", unit_label=unit)
    return value


# -- facts -----------------------------------------------------------------------------


@dataclass
class Fact:
    concept: str
    label: str
    unit: str
    raw: dict[str, Any]
    variant: int | None = None


def _concept_entries(payload: dict[str, Any]):
    for taxonomy, concepts in (payload.get("facts") or {}).items():
        for name, body in (concepts or {}).items():
            yield taxonomy, name, body


def _sort_key(taxonomy: str, name: str) -> tuple:
    return (TAXONOMY_ORDER.get(taxonomy, 9), taxonomy, name.lower())


def dedupe(concept: str, label: str, units: dict[str, list[dict[str, Any]]]) -> list[Fact]:
    """One fact per (unit, period, value), from the earliest filing; restatements kept apart."""
    out: list[Fact] = []
    for unit, rows in units.items():
        groups: dict[tuple, dict[str, dict[str, Any]]] = {}
        for row in rows:
            if not row.get("end"):
                continue
            value = decimal_string(row.get("val"))
            if value is None:
                continue
            period_key = (row.get("start"), row["end"])
            first = groups.setdefault(period_key, {})
            kept = first.get(value)
            if kept is None or (row.get("filed") or "9999") < (kept.get("filed") or "9999"):
                first[value] = row
        for values in groups.values():
            ordered = sorted(values.values(), key=lambda r: (r.get("filed") or "", r.get("accn") or ""))
            for variant, row in enumerate(ordered):
                out.append(Fact(concept, label, unit, row, variant if len(ordered) > 1 else None))
    return out


class Facts:
    def __init__(self, sec: SecClient, issuers: Issuers, filings: Filings) -> None:
        self.sec = sec
        self.issuers = issuers
        self.filings = filings

    def _load(self, cik: int) -> dict[str, Any]:
        try:
            return self.sec.company_facts(cik)
        except SecNotFound:
            # Registrants that never filed XBRL have no companyfacts; tell them apart from bad ids.
            self.issuers.submissions(cik)
            return {"facts": {}}

    def _fye(self, cik: int) -> tuple[int, int] | None:
        fye = self.issuers.submissions(cik).get("fiscalYearEnd")
        if isinstance(fye, str) and re.fullmatch(r"\d{4}", fye):
            month, day = int(fye[:2]), int(fye[2:])
            if 1 <= month <= 12 and 1 <= day <= 31:
                return month, day
        return None

    def list_concepts(
        self,
        *,
        issuer_id: str,
        query: str | None = None,
        period_from: str | None = None,
        period_to: str | None = None,
        cursor: str | None = None,
        limit: int | None = None,
    ) -> dict[str, Any]:
        cik = require_issuer(issuer_id)
        lo, hi = _bounds(period_from, period_to)
        limit = page_size(limit, default=50)
        query_fp = fingerprint(cik=cik, q=query, lo=lo, hi=hi)
        offset = decode_cursor(cursor, query_fp)["o"]
        payload = self._load(cik)
        fye = self._fye(cik)
        needle = (query or "").strip().lower()
        entries = []
        for taxonomy, name, body in sorted(_concept_entries(payload), key=lambda e: _sort_key(e[0], e[1])):
            concept = f"{taxonomy}:{name}"
            label = (body.get("label") or name).strip() or name
            if needle and needle not in concept.lower() and needle not in label.lower():
                continue
            periods: dict[str, str] = {}
            for rows in (body.get("units") or {}).values():
                for row in rows:
                    end = row.get("end")
                    if not end or not _within(row.get("start"), end, lo, hi):
                        continue
                    label_text = make_period(row.get("start"), end, fye)["label"]
                    periods.setdefault(label_text, end)
            if not periods:
                continue
            entries.append((concept, label, taxonomy, body, periods))
        page = entries[offset : offset + limit]
        concepts = []
        for concept, label, taxonomy, body, periods in page:
            ordered = sorted(periods, key=lambda p: (periods[p], p), reverse=True)[:MAX_PERIOD_LABELS]
            concepts.append(
                {
                    "concept": concept,
                    "label": label,
                    "taxonomy": taxonomy,
                    "unit": ", ".join(sorted(body.get("units") or {})),
                    "periods": ordered,
                }
            )
        has_more = offset + limit < len(entries)
        return {"concepts": concepts, "next_cursor": encode_cursor(offset + limit, query_fp) if has_more else None}

    def get_facts(
        self,
        *,
        issuer_id: str,
        concepts: list[str],
        period_from: str | None = None,
        period_to: str | None = None,
        consolidated: bool | None = None,
        cursor: str | None = None,
        limit: int | None = None,
    ) -> dict[str, Any]:
        cik = require_issuer(issuer_id)
        if not concepts:
            raise invalid_argument("concepts must name at least one concept, e.g. us-gaap:Revenues.")
        lo, hi = _bounds(period_from, period_to)
        limit = page_size(limit, default=50)
        query_fp = fingerprint(cik=cik, c=concepts, lo=lo, hi=hi, cons=consolidated)
        offset = decode_cursor(cursor, query_fp)["o"]
        payload = self._load(cik)
        table = payload.get("facts") or {}

        selected: list[tuple[str, str, dict[str, Any]]] = []
        for wanted in concepts:
            taxonomy, _, name = wanted.strip().rpartition(":")
            for tax in [taxonomy] if taxonomy else sorted(table, key=lambda t: TAXONOMY_ORDER.get(t, 9)):
                body = (table.get(tax) or {}).get(name)
                if body and (tax, name) not in {(t, n) for t, n, _ in selected}:
                    selected.append((tax, name, body))
        if not selected:
            raise not_found(
                f"{issuer_id} reports none of {', '.join(concepts)} in XBRL. Use list_concepts to see what it reports."
            )
        if consolidated is False:
            return {"facts": [], "next_cursor": None}

        facts: list[Fact] = []
        for tax, name, body in selected:
            concept = f"{tax}:{name}"
            found = [
                f
                for f in dedupe(concept, (body.get("label") or name).strip() or name, body.get("units") or {})
                if _within(f.raw.get("start"), f.raw["end"], lo, hi)
            ]
            found.sort(key=lambda f: f.raw.get("filed") or "")
            found.sort(key=lambda f: (f.raw["end"], f.raw.get("start") or f.raw["end"]), reverse=True)
            facts.extend(found)

        page = facts[offset : offset + limit]
        fye = self._fye(cik)
        primary = self._primary_documents(cik)
        out = [self._to_protocol(cik, fact, fye, primary) for fact in page]
        has_more = offset + limit < len(facts)
        return {"facts": out, "next_cursor": encode_cursor(offset + limit, query_fp) if has_more else None}

    def _primary_documents(self, cik: int) -> dict[str, str]:
        """accession -> primary document, from the submissions already fetched (recent filings)."""
        return {
            row.accession: row.primary_document
            for row in self.filings.iter_rows(cik, older=False)
            if row.primary_document
        }

    def _to_protocol(self, cik: int, fact: Fact, fye, primary: dict[str, str]) -> dict[str, Any]:
        raw = fact.raw
        period = make_period(raw.get("start"), raw["end"], fye)
        accession = raw.get("accn") or ""
        filename = primary.get(accession)
        doc_id = document_id(cik, accession, filename)
        form = raw.get("form") or "filing"
        fiscal = " ".join(str(x) for x in (raw.get("fy"), raw.get("fp")) if x)
        column = raw["end"] if not raw.get("start") else f"{raw['start']}/{raw['end']}"
        locator = {
            "table": f"XBRL financial data, {form}" + (f" (fiscal {fiscal})" if fiscal else ""),
            "row": fact.concept,
            "column": column,
        }
        if raw.get("frame"):
            locator["cell"] = f"frame {raw['frame']}"
        out: dict[str, Any] = {
            "concept": fact.concept,
            "label": fact.label,
            "value": make_value(raw.get("val"), fact.unit),
            "period": period,
            "consolidated": True,
            "source": document_source(
                document_id=doc_id,
                cik=cik,
                accession=accession,
                filename=filename,
                title=f"{form} filed {raw.get('filed')}" if raw.get("filed") else form,
                filed_at=raw.get("filed"),
                locator=locator,
                period=period,
            ),
        }
        out["source"]["dataset"] = "sec-xbrl-companyfacts"
        if fact.variant is not None:
            out["variant"] = fact.variant
        return out


def _bounds(period_from: str | None, period_to: str | None) -> tuple[str | None, str | None]:
    for name, value in (("period_from", period_from), ("period_to", period_to)):
        if value:
            try:
                date.fromisoformat(value)
            except ValueError:
                raise invalid_argument(f"{name} must be a date like 2025-12-31.") from None
    if period_from and period_to and period_from > period_to:
        raise invalid_argument("period_from is after period_to.")
    return period_from or None, period_to or None


def _within(start: str | None, end: str, lo: str | None, hi: str | None) -> bool:
    """A period is within [lo, hi] when it ends in that range, so a fiscal year ending in
    September 2026 belongs to a 2026 window even though it started in 2025."""
    if lo and end < lo:
        return False
    if hi and end > hi:
        return False
    return True
