"""resolve and get_issuer: SEC's company_tickers_exchange.json and the submissions API."""

from __future__ import annotations

import re
import threading
from dataclasses import dataclass, field
from typing import Any

from .errors import invalid_argument, not_found
from .identifiers import (
    issuer_id as make_issuer_id,
)
from .identifiers import (
    listing_id,
    mic_for_exchange,
    parse_cik,
    require_issuer,
)
from .paging import page_size
from .provenance import submissions_source, tickers_source
from .sec import SecClient, SecNotFound

# Country names SEC prints for foreign addresses -> ISO 3166-1 alpha-2 (the common ones).
COUNTRIES = {
    "argentina": "AR",
    "australia": "AU",
    "austria": "AT",
    "bahamas": "BS",
    "belgium": "BE",
    "bermuda": "BM",
    "brazil": "BR",
    "british virgin islands": "VG",
    "canada": "CA",
    "cayman islands": "KY",
    "chile": "CL",
    "china": "CN",
    "colombia": "CO",
    "cyprus": "CY",
    "denmark": "DK",
    "finland": "FI",
    "france": "FR",
    "germany": "DE",
    "greece": "GR",
    "guernsey": "GG",
    "hong kong": "HK",
    "india": "IN",
    "indonesia": "ID",
    "ireland": "IE",
    "isle of man": "IM",
    "israel": "IL",
    "italy": "IT",
    "japan": "JP",
    "jersey": "JE",
    "korea, republic of": "KR",
    "south korea": "KR",
    "luxembourg": "LU",
    "malaysia": "MY",
    "marshall islands": "MH",
    "mexico": "MX",
    "monaco": "MC",
    "netherlands": "NL",
    "new zealand": "NZ",
    "norway": "NO",
    "panama": "PA",
    "peru": "PE",
    "philippines": "PH",
    "poland": "PL",
    "portugal": "PT",
    "singapore": "SG",
    "south africa": "ZA",
    "spain": "ES",
    "sweden": "SE",
    "switzerland": "CH",
    "taiwan": "TW",
    "thailand": "TH",
    "turkey": "TR",
    "united arab emirates": "AE",
    "united kingdom": "GB",
    "uruguay": "UY",
    "vietnam": "VN",
}

_WORD = re.compile(r"[a-z0-9]+")
_STOPWORDS = {"inc", "corp", "corporation", "co", "company", "ltd", "limited", "plc", "the", "llc", "sa", "ag", "nv"}


def _norm_ticker(ticker: str) -> str:
    return ticker.strip().upper().replace(".", "-").replace("/", "-")


def _tokens(text: str) -> list[str]:
    return [t for t in _WORD.findall(text.lower()) if t not in _STOPWORDS] or _WORD.findall(text.lower())


@dataclass
class _Row:
    cik: int
    name: str
    ticker: str
    exchange: str | None


@dataclass
class TickerIndex:
    by_cik: dict[int, list[_Row]] = field(default_factory=dict)
    by_ticker: dict[str, list[_Row]] = field(default_factory=dict)
    names: dict[int, str] = field(default_factory=dict)

    @classmethod
    def build(cls, payload: dict[str, Any]) -> TickerIndex:
        fields = payload.get("fields") or ["cik", "name", "ticker", "exchange"]
        pos = {name: i for i, name in enumerate(fields)}
        index = cls()
        for raw in payload.get("data") or []:
            row = _Row(int(raw[pos["cik"]]), str(raw[pos["name"]]), str(raw[pos["ticker"]]), raw[pos["exchange"]])
            index.by_cik.setdefault(row.cik, []).append(row)
            index.by_ticker.setdefault(_norm_ticker(row.ticker), []).append(row)
            index.names.setdefault(row.cik, row.name)
        return index


class Issuers:
    def __init__(self, sec: SecClient) -> None:
        self.sec = sec
        self._index: tuple[Any, TickerIndex] | None = None
        self._lock = threading.Lock()

    # -- shared helpers ------------------------------------------------------------

    def index(self) -> TickerIndex:
        payload = self.sec.tickers()
        with self._lock:
            if self._index is None or self._index[0] is not payload:  # identity, not id(): ids are reused
                self._index = (payload, TickerIndex.build(payload))
            return self._index[1]

    def submissions(self, cik: int) -> dict[str, Any]:
        try:
            return self.sec.submissions(cik)
        except SecNotFound:
            raise not_found(f"No SEC registrant with CIK {make_issuer_id(cik)}.") from None

    def listings(self, cik: int, submissions: dict[str, Any] | None = None) -> list[dict[str, Any]]:
        pairs: list[tuple[str, str | None]] = [(r.ticker, r.exchange) for r in self.index().by_cik.get(cik, [])]
        if submissions:
            pairs += list(zip(submissions.get("tickers") or [], submissions.get("exchanges") or [], strict=False))
        seen: set[str] = set()
        out = []
        for ticker, exchange in pairs:
            mic = mic_for_exchange(exchange)
            if not mic or not ticker:
                continue
            lid = listing_id(mic, ticker)
            if lid in seen:
                continue
            seen.add(lid)
            out.append(
                {
                    "listing_id": lid,
                    "issuer_id": make_issuer_id(cik),
                    "mic": mic,
                    "ticker": ticker,
                    "trading_currency": "USD",
                    "identifiers": {"mic": mic, "ticker": ticker},
                }
            )
        return out

    # -- resolve ---------------------------------------------------------------------

    def resolve(
        self,
        *,
        query: str | None = None,
        lei: str | None = None,
        isin: str | None = None,
        mic: str | None = None,
        ticker: str | None = None,
        limit: int | None = None,
    ) -> dict[str, Any]:
        if not any([query, lei, isin, ticker]):
            raise invalid_argument("Give a query, ticker, lei or isin to resolve.")
        limit = page_size(limit, default=10, maximum=50)
        index = self.index()
        scored: dict[int, float] = {}

        def add(cik: int, score: float) -> None:
            scored[cik] = max(scored.get(cik, 0.0), score)

        if ticker:
            for row in index.by_ticker.get(_norm_ticker(ticker), []):
                if mic and mic_for_exchange(row.exchange) != mic.upper():
                    continue
                add(row.cik, 1.0)
        if query:
            self._match_query(query.strip(), index, mic, add)
        # SEC publishes no ISIN map, and LEIs only per registrant (rarely filled in), so
        # lei and isin cannot be searched; they match nothing rather than guessing.

        ranked = sorted(scored.items(), key=lambda item: (-item[1], index.names.get(item[0], ""), item[0]))[:limit]
        matches = []
        for cik, score in ranked:
            name = index.names.get(cik)
            if name is None:  # a CIK with no ticker: name from submissions
                name = self.submissions(cik).get("name") or make_issuer_id(cik)
                source = submissions_source(cik, f"SEC submissions for {name}")
            else:
                source = tickers_source(cik, "SEC company tickers and exchanges")
            matches.append(
                {
                    "issuer": {
                        "issuer_id": make_issuer_id(cik),
                        "name": name,
                        "identifiers": {"provider_ids": {"cik": make_issuer_id(cik)}},
                    },
                    "listings": self.listings(cik),
                    "score": round(score, 3),
                    "source": source,
                }
            )
        return {"matches": matches}

    def _match_query(self, query: str, index: TickerIndex, mic: str | None, add) -> None:
        def mic_ok(cik: int) -> bool:
            if not mic:
                return True
            return any(mic_for_exchange(r.exchange) == mic.upper() for r in index.by_cik.get(cik, []))

        cik = parse_cik(query) if query.upper().startswith("CIK") or query.isdigit() else None
        if cik is not None:
            if mic_ok(cik) and (cik in index.by_cik or self._registrant_exists(cik)):
                add(cik, 1.0)
            return
        for row in index.by_ticker.get(_norm_ticker(query), []):
            if not mic or mic_for_exchange(row.exchange) == mic.upper():
                add(row.cik, 0.98)
        wanted = _tokens(query)
        if not wanted:
            return
        phrase = " ".join(wanted)
        for cik, name in index.names.items():
            have = _tokens(name)
            joined = " ".join(have)
            if joined == phrase:
                score = 0.95
            elif joined.startswith(phrase):
                score = 0.85
            elif all(any(h.startswith(w) for h in have) for w in wanted):
                score = 0.7
            else:
                continue
            if mic_ok(cik):
                add(cik, score)

    def _registrant_exists(self, cik: int) -> bool:
        try:
            self.sec.submissions(cik)
            return True
        except SecNotFound:
            return False

    # -- get_issuer ------------------------------------------------------------------

    def get_issuer(self, issuer_id: str) -> dict[str, Any]:
        cik = require_issuer(issuer_id)
        sub = self.submissions(cik)
        name = sub.get("name") or make_issuer_id(cik)
        issuer: dict[str, Any] = {
            "issuer_id": make_issuer_id(cik),
            "name": name,
            "legal_name": name,
            "identifiers": {"provider_ids": {"cik": make_issuer_id(cik)}},
            "listings": self.listings(cik, sub),
        }
        lei = sub.get("lei")
        if isinstance(lei, str) and re.fullmatch(r"[A-Z0-9]{18}[0-9]{2}", lei):
            issuer["lei"] = lei
            issuer["identifiers"]["lei"] = lei
        country = _country(sub)
        if country:
            issuer["country"] = country
        if sub.get("sicDescription") or sub.get("sic"):
            issuer["sector"] = (
                f"SIC {sub.get('sic')}: {sub.get('sicDescription')}"
                if sub.get("sic")
                else str(sub.get("sicDescription"))
            )
        fye = sub.get("fiscalYearEnd")
        if isinstance(fye, str) and re.fullmatch(r"\d{4}", fye):
            issuer["fiscal_year_end"] = f"{fye[:2]}-{fye[2:]}"
        website = _url(sub.get("website")) or _url(sub.get("investorWebsite"))
        if website:
            issuer["website"] = website
        # Extra EDGAR fields (the protocol allows provider-specific additions).
        extras = {
            "sic": sub.get("sic") or None,
            "entity_type": sub.get("entityType") or None,
            "filer_category": sub.get("category") or None,
            "state_of_incorporation": sub.get("stateOfIncorporation") or None,
            "former_names": [_former(f) for f in sub.get("formerNames") or [] if f.get("name")] or None,
        }
        issuer.update({k: v for k, v in extras.items() if v})
        return {"issuer": issuer, "source": submissions_source(cik, f"SEC submissions for {name}")}


US_STATES = set(
    "AL AK AZ AR CA CO CT DE DC FL GA HI ID IL IN IA KS KY LA ME MD MA MI MN MS MO MT NE NV NH NJ NM NY NC ND OH OK "
    "OR PA RI SC SD TN TX UT VT VA WA WV WI WY".split()
)


def _country(sub: dict[str, Any]) -> str | None:
    addresses = sub.get("addresses") or {}
    for address in (addresses.get("business") or {}, addresses.get("mailing") or {}):
        if address.get("isForeignLocation") != 1 and address.get("stateOrCountry") in US_STATES:
            return "US"
        name = (address.get("country") or "").strip().lower()
        if name in COUNTRIES:
            return COUNTRIES[name]
    return None


def _url(value: Any) -> str | None:
    text = str(value or "").strip()
    if not text:
        return None
    if not re.match(r"^https?://", text, re.IGNORECASE):
        text = "https://" + text
    return text if re.fullmatch(r"https?://[A-Za-z0-9.-]+\.[A-Za-z]{2,}(/\S*)?", text) else None


def _date(value: Any) -> str | None:
    text = str(value or "")
    return text[:10] if re.match(r"\d{4}-\d{2}-\d{2}", text) else None


def _former(entry: dict[str, Any]) -> dict[str, str]:
    out = {"name": entry.get("name"), "from": _date(entry.get("from")), "to": _date(entry.get("to"))}
    return {k: v for k, v in out.items() if v}
