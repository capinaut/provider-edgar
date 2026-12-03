"""Record the SEC responses the offline tests and the CI conformance run replay.

    CAPINAUT_EDGAR_IDENTITY="Your Name you@example.com" uv run python scripts/record_fixtures.py

Fetches live from sec.gov (throttled, with your identity) and writes trimmed,
gzipped responses plus a manifest into tests/fixtures/sec/. Trimming keeps the
fixtures small: a few companies in the ticker file, a handful of filings per
company, a few XBRL concepts, the first search hits, and filed HTML without the
hidden inline-XBRL header. Re-run it to refresh the fixtures, then update any test
expectations that moved.
"""

from __future__ import annotations

import json
import re
import shutil
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "src"))

from capinaut_edgar.config import load_settings, prepare_edgartools  # noqa: E402

OUT = ROOT / "tests" / "fixtures" / "sec"

APPLE, TSMC = 320193, 1046179
KEEP_CIKS = {APPLE, TSMC}
CONCEPTS = {
    "us-gaap": {
        "RevenueFromContractWithCustomerExcludingAssessedTax",
        "NetIncomeLoss",
        "Assets",
        "EarningsPerShareDiluted",
        "AccountsPayableCurrent",
    },
    "dei": {"EntityCommonStockSharesOutstanding"},
    "ifrs-full": {"Revenue", "ProfitLoss", "Assets"},
}
FACTS_SINCE = "2023-01-01"
KEEP_FORMS = ("10-K", "10-Q", "8-K", "20-F", "6-K")
SEARCH_HITS = 8


def trim(url: str, body: bytes) -> bytes:
    if url.endswith("company_tickers_exchange.json"):
        data = json.loads(body)
        rows = [r for r in data["data"] if r[0] in KEEP_CIKS or "APPLE" in str(r[1]).upper()]
        return json.dumps({"fields": data["fields"], "data": rows}).encode()
    if "/submissions/CIK" in url:
        data = json.loads(body)
        recent = data["filings"]["recent"]
        n = len(recent["accessionNumber"])
        keep = set(range(min(3, n)))  # the newest filings (conformance reads the first)
        for form in KEEP_FORMS:
            hit = next((i for i in range(n) if recent["form"][i] == form), None)
            if hit is not None:
                keep.add(hit)
        idx = sorted(keep)
        data["filings"] = {"recent": {k: [v[i] for i in idx] for k, v in recent.items()}, "files": []}
        return json.dumps(data).encode()
    if "/api/xbrl/companyfacts/" in url:
        data = json.loads(body)
        facts = {}
        for taxonomy, concepts in data["facts"].items():
            for name, entry in concepts.items():
                if name not in CONCEPTS.get(taxonomy, set()):
                    continue
                units = {
                    u: [r for r in rows if r.get("filed", "") >= FACTS_SINCE] for u, rows in entry["units"].items()
                }
                units = {u: rows for u, rows in units.items() if rows}
                if units:
                    facts.setdefault(taxonomy, {})[name] = {**entry, "units": units}
        return json.dumps({**data, "facts": facts}).encode()
    if url.startswith("https://efts.sec.gov/"):
        data = json.loads(body)
        hits = data["hits"]["hits"][:SEARCH_HITS]
        data["hits"] = {"total": {"value": len(hits), "relation": "eq"}, "hits": hits}
        data.pop("aggregations", None)
        return json.dumps(data).encode()
    if "/Archives/" in url and re.search(r"\.x?html?$", url, re.IGNORECASE):
        # The hidden inline-XBRL header (contexts, units, hidden facts) is most of the bytes
        # and none of the text.
        return re.sub(rb"(?is)<ix:header>.*?</ix:header>", b"", body)
    return body


def main() -> None:
    settings = load_settings()
    prepare_edgartools(settings)
    from capinaut_edgar.provider import EdgarProvider
    from capinaut_edgar.sec import EdgarFetcher, RecordingFetcher, SecClient

    if OUT.exists():
        shutil.rmtree(OUT)
    p = EdgarProvider(SecClient(RecordingFetcher(EdgarFetcher(), OUT, trim)))

    # The conformance suite's calls, for Apple (fixtures: AAPL on XNAS, "services revenue").
    aapl = "0000320193"
    p.issuers.resolve(ticker="AAPL", mic="XNAS")
    p.issuers.get_issuer(aapl)
    first = p.filings.list_filings(issuer_id=aapl, limit=3)["filings"][0]
    p.documents.read_document(document_id=first["document_id"], max_chars=4000)
    search = p.documents.search_documents(query="services revenue", issuer_id=aapl, limit=3)
    for passage in search["passages"]:
        p.documents.read_document(document_id=passage["document_id"], locator=passage["source"]["locator"])
    p.facts.list_concepts(issuer_id=aapl, limit=20)
    # Unit tests: the 10-K by section, and the XBRL facts.
    ten_k = p.filings.list_filings(issuer_id=aapl, types=["10-K"], limit=1)["filings"][0]
    p.documents.read_document(document_id=ten_k["document_id"], locator={"section": "Item 7"})
    p.facts.get_facts(issuer_id=aapl, concepts=["us-gaap:RevenueFromContractWithCustomerExcludingAssessedTax"])

    # A 20-F filer reporting under IFRS (TSMC on NYSE).
    tsm = "0001046179"
    p.issuers.resolve(ticker="TSM", mic="XNYS")
    p.issuers.get_issuer(tsm)
    p.filings.list_filings(issuer_id=tsm, limit=3)
    p.facts.get_facts(issuer_id=tsm, concepts=["ifrs-full:Revenue"])

    # A CIK SEC does not know (recorded as a 404).
    try:
        p.issuers.get_issuer("0000000001")
    except Exception:
        pass

    total = sum(f.stat().st_size for f in OUT.iterdir())
    print(f"recorded {len(list(OUT.iterdir())) - 1} responses, {total / 1024:.0f} KiB, into {OUT}")


if __name__ == "__main__":
    main()
