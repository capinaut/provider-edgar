"""Each tool against recorded SEC responses, validated against the protocol's output schemas."""

from __future__ import annotations

import pytest
from conftest import AAPL, AAPL_10K, TSMC, assert_valid

from capinaut_sec.errors import ProviderError
from capinaut_sec.provider import describe_provider

LICENCE_URL = "https://www.sec.gov/about/privacy-information#dissemination"


def assert_source(source: dict, *, document: bool = True) -> None:
    assert source["provider"] == "capinaut-sec"
    assert source["origin"] == {"kind": "as_filed"}
    assert source["licence"]["redistribution"] == "allowed"
    assert source["licence"]["url"] == LICENCE_URL
    if document:
        assert source["url"].startswith("https://www.sec.gov/Archives/edgar/data/")
        assert source["document_id"]


def error_of(call) -> dict:
    with pytest.raises(ProviderError) as info:
        call()
    return info.value.to_protocol()["error"]


def test_describe_provider():
    data = assert_valid("describe_provider", describe_provider())
    assert data["capabilities"] == []
    assert data["authentication"] == {"type": "none", "docs_url": "https://github.com/capinaut/provider-sec#readme"}
    assert data["privacy"]["baseline_accepted"] is True
    region = data["regions"][0]
    assert region["id"] == "us" and region["entitled"] is True
    assert {"XNYS", "XNAS", "XASE", "ARCX", "BATS", "OTCM"} <= set(region["exchanges"])


def test_resolve_by_ticker_and_mic(provider):
    data = assert_valid("resolve", provider.issuers.resolve(ticker="AAPL", mic="XNAS"))
    match = data["matches"][0]
    assert match["issuer"]["issuer_id"] == AAPL
    assert match["issuer"]["identifiers"]["provider_ids"] == {"cik": AAPL}
    assert match["listings"][0]["listing_id"] == "XNAS:AAPL"
    assert match["score"] == 1.0
    assert_source(match["source"], document=False)
    assert provider.issuers.resolve(ticker="AAPL", mic="XNYS")["matches"] == []


def test_resolve_by_name_and_cik(provider):
    by_name = assert_valid("resolve", provider.issuers.resolve(query="apple"))
    assert by_name["matches"][0]["issuer"]["issuer_id"] == AAPL  # exact name beats "Apple Hospitality"
    assert len(by_name["matches"]) > 1
    by_cik = provider.issuers.resolve(query="320193")
    assert [m["issuer"]["issuer_id"] for m in by_cik["matches"]] == [AAPL]
    tsm = provider.issuers.resolve(ticker="TSM", mic="XNYS")["matches"][0]
    assert tsm["issuer"]["issuer_id"] == TSMC


def test_resolve_needs_something(provider):
    assert error_of(lambda: provider.issuers.resolve())["code"] == "invalid_argument"
    assert provider.issuers.resolve(isin="US0378331005")["matches"] == []  # SEC publishes no ISINs


def test_get_issuer(provider):
    data = assert_valid("get_issuer", provider.issuers.get_issuer(AAPL))
    issuer = data["issuer"]
    assert issuer["name"] == "Apple Inc."
    assert issuer["country"] == "US"
    assert issuer["sector"].startswith("SIC 3571")
    assert issuer["fiscal_year_end"].startswith("09-")
    assert issuer["state_of_incorporation"] == "CA"
    assert any(f["name"] == "APPLE COMPUTER INC" for f in issuer["former_names"])
    assert [listing["listing_id"] for listing in issuer["listings"]] == ["XNAS:AAPL"]
    assert data["source"]["url"] == "https://data.sec.gov/submissions/CIK0000320193.json"
    assert_source(data["source"], document=False)


def test_get_issuer_foreign_filer(provider):
    issuer = assert_valid("get_issuer", provider.issuers.get_issuer(TSMC))["issuer"]
    assert issuer["country"] == "TW"
    assert {"XNYS:TSM", "OTCM:TSMWF"} <= {listing["listing_id"] for listing in issuer["listings"]}


def test_get_issuer_not_found(provider):
    assert error_of(lambda: provider.issuers.get_issuer("0000000001"))["code"] == "not_found"
    assert error_of(lambda: provider.issuers.get_issuer("not-a-cik"))["code"] == "not_found"


def test_list_filings_newest_first_with_paging(provider):
    data = assert_valid("list_filings", provider.filings.list_filings(issuer_id=AAPL, limit=50))
    dates = [f["filed_at"] for f in data["filings"]]
    assert dates == sorted(dates, reverse=True)
    assert data["next_cursor"] is None
    for filing in data["filings"]:
        assert filing["document_id"].startswith(f"{AAPL}/")
        assert filing["source"]["document_id"] == filing["document_id"]
        assert_source(filing["source"])

    page1 = provider.filings.list_filings(issuer_id=AAPL, limit=2)
    page2 = assert_valid(
        "list_filings", provider.filings.list_filings(issuer_id=AAPL, limit=2, cursor=page1["next_cursor"])
    )
    assert [f["document_id"] for f in page1["filings"] + page2["filings"]] == [
        f["document_id"] for f in data["filings"][:4]
    ]
    wrong = error_of(lambda: provider.filings.list_filings(issuer_id=AAPL, types=["10-K"], cursor=page1["next_cursor"]))
    assert wrong["code"] == "invalid_argument"


def test_list_filings_filters(provider):
    ten_k = provider.filings.list_filings(issuer_id=AAPL, types=["10-K"])["filings"]
    assert [f["type"] for f in ten_k] == ["10-K"]
    assert ten_k[0]["document_id"] == AAPL_10K
    assert ten_k[0]["title"].startswith("10-K Annual report for the period ended")
    annual = provider.filings.list_filings(issuer_id=TSMC, types=["annual_report", "6-K"])["filings"]
    assert {f["type"] for f in annual} <= {"20-F", "6-K"}
    assert provider.filings.list_filings(issuer_id=AAPL, date_from="2030-01-01")["filings"] == []
    assert provider.filings.list_filings(issuer_id=AAPL, language="de")["filings"] == []
    assert error_of(lambda: provider.filings.list_filings(issuer_id=AAPL, date_from="soon"))["code"] == (
        "invalid_argument"
    )


def test_read_document_pages_through_the_text(provider):
    first = assert_valid("read_document", provider.documents.read_document(document_id=AAPL_10K, max_chars=1000))
    assert first["text"].lstrip().startswith("UNITED STATES")
    assert first["source"]["locator"] == {"char_start": 0, "char_end": 1000}
    assert first["document"]["type"] == "10-K"
    assert first["document"]["length"] > 100_000
    second = provider.documents.read_document(document_id=AAPL_10K, max_chars=1000, cursor=first["next_cursor"])
    assert second["source"]["locator"]["char_start"] == 1000
    whole = provider.documents.read_document(document_id=AAPL_10K, locator={"char_start": 0, "char_end": 2000})
    assert whole["text"] == first["text"] + second["text"]


def test_read_document_by_section(provider):
    doc = provider.documents.read_document(document_id=AAPL_10K, max_chars=200)
    labels = [s["section"] for s in doc["document"]["sections"]]
    assert {"Item 1", "Item 1A", "Item 7", "Item 8"} <= set(labels)

    mdna = assert_valid(
        "read_document", provider.documents.read_document(document_id=AAPL_10K, locator={"section": "Item 7"})
    )
    assert mdna["text"].startswith("Item 7.")
    assert mdna["source"]["locator"]["section"] == "Item 7"
    for spelling in ("item 7", "Part II, Item 7", "part_ii_item_7", "7"):
        again = provider.documents.read_document(document_id=AAPL_10K, locator={"section": spelling}, max_chars=50)
        assert again["source"]["locator"]["char_start"] == mdna["source"]["locator"]["char_start"]
    risk = provider.documents.read_document(document_id=AAPL_10K, locator={"section": "Risk Factors"}, max_chars=50)
    assert risk["source"]["locator"]["section"] == "Item 1A"
    # A section longer than max_chars pages, staying inside the section.
    span = next(s for s in doc["document"]["sections"] if s["section"] == "Item 7")
    assert mdna["source"]["locator"]["char_end"] <= span["char_end"]
    if mdna["next_cursor"]:
        more = provider.documents.read_document(
            document_id=AAPL_10K, locator={"section": "Item 7"}, cursor=mdna["next_cursor"]
        )
        assert more["source"]["locator"]["char_start"] == mdna["source"]["locator"]["char_end"]


def test_read_document_errors(provider):
    missing = error_of(lambda: provider.documents.read_document(document_id=AAPL_10K, locator={"section": "Item 99"}))
    assert missing["code"] == "not_found" and "Item 7" in missing["message"]
    outside = error_of(lambda: provider.documents.read_document(document_id=AAPL_10K, locator={"char_start": 10**9}))
    assert outside["code"] == "invalid_argument"
    paged = error_of(lambda: provider.documents.read_document(document_id=AAPL_10K, locator={"page": 3}))
    assert paged["code"] == "invalid_argument"
    assert error_of(lambda: provider.documents.read_document(document_id="nope"))["code"] == "not_found"


def test_read_document_without_file_name_opens_the_primary_document(provider):
    data = provider.documents.read_document(document_id="0000320193/0000320193-26-000026", max_chars=100)
    assert data["document"]["document_id"] == AAPL_10K


def test_search_passages_point_back_into_read_document(provider):
    data = assert_valid(
        "search_documents", provider.documents.search_documents(query="services revenue", issuer_id=AAPL, limit=3)
    )
    assert data["passages"]
    for passage in data["passages"]:
        assert "services" in passage["text"].lower()
        source = passage["source"]
        assert_source(source)
        locator = source["locator"]
        spot = provider.documents.read_document(document_id=passage["document_id"], locator=locator)
        assert spot["text"] == passage["text"]


def test_search_paging_and_bounds(provider):
    page1 = provider.documents.search_documents(query="services revenue", issuer_id=AAPL, limit=1)
    assert len(page1["passages"]) == 1 and page1["next_cursor"]
    page2 = provider.documents.search_documents(
        query="services revenue", issuer_id=AAPL, limit=1, cursor=page1["next_cursor"]
    )
    assert page2["passages"][0]["source"]["locator"] != page1["passages"][0]["source"]["locator"]
    in_doc = provider.documents.search_documents(query="Risk Factors", document_ids=[AAPL_10K], limit=2)
    assert all(p["document_id"] == AAPL_10K for p in in_doc["passages"])
    assert provider.documents.search_documents(query="revenue", language="fr")["passages"] == []


def test_list_concepts(provider):
    data = assert_valid("list_concepts", provider.facts.list_concepts(issuer_id=AAPL))
    concepts = {c["concept"]: c for c in data["concepts"]}
    revenue = concepts["us-gaap:RevenueFromContractWithCustomerExcludingAssessedTax"]
    assert revenue["unit"] == "USD"
    assert "FY2026" in revenue["periods"]
    assert "dei:EntityCommonStockSharesOutstanding" in concepts
    only = provider.facts.list_concepts(issuer_id=AAPL, query="earningspershare")
    assert [c["concept"] for c in only["concepts"]] == ["us-gaap:EarningsPerShareDiluted"]
    paged = provider.facts.list_concepts(issuer_id=AAPL, limit=2)
    assert len(paged["concepts"]) == 2 and paged["next_cursor"]


def test_get_facts_as_reported(provider):
    data = assert_valid(
        "get_facts",
        provider.facts.get_facts(
            issuer_id=AAPL, concepts=["us-gaap:RevenueFromContractWithCustomerExcludingAssessedTax"]
        ),
    )
    facts = data["facts"]
    fy = next(f for f in facts if f["period"]["label"] == "FY2026")
    assert fy["value"]["unit"] == "currency" and fy["value"]["currency"] == "USD" and fy["value"]["scale"] == 0
    assert fy["consolidated"] is True
    source = fy["source"]
    assert_source(source)
    assert source["document_id"] == AAPL_10K  # the filing that first reported it
    assert source["locator"]["row"] == "us-gaap:RevenueFromContractWithCustomerExcludingAssessedTax"
    assert source["period"] == fy["period"]
    # Each (period, value) once: comparatives repeated in later filings are folded away.
    keys = [(f["period"]["start"], f["period"]["end"], f["value"]["value"]) for f in facts]
    assert len(keys) == len(set(keys))
    ends = [f["period"]["end"] for f in facts]
    assert ends == sorted(ends, reverse=True)


def test_get_facts_bare_names_ifrs_and_filters(provider):
    eps = provider.facts.get_facts(issuer_id=AAPL, concepts=["EarningsPerShareDiluted"], limit=1)["facts"][0]
    assert eps["concept"] == "us-gaap:EarningsPerShareDiluted"
    assert eps["value"]["unit"] == "per_share"
    tsm = assert_valid("get_facts", provider.facts.get_facts(issuer_id=TSMC, concepts=["ifrs-full:Revenue"]))
    assert {f["value"].get("currency") for f in tsm["facts"]} >= {"TWD"}
    recent = provider.facts.get_facts(issuer_id=AAPL, concepts=["Assets"], period_from="2026-01-01")["facts"]
    assert recent and all(f["period"]["end"] >= "2026-01-01" for f in recent)
    assert all(f["period"].get("instant") for f in recent)
    assert provider.facts.get_facts(issuer_id=AAPL, concepts=["Assets"], consolidated=False)["facts"] == []
    assert error_of(lambda: provider.facts.get_facts(issuer_id=AAPL, concepts=["us-gaap:NoSuchThing"]))["code"] == (
        "not_found"
    )


def test_read_document_refuses_what_it_cannot_follow(provider):
    negative = error_of(
        lambda: provider.documents.read_document(document_id=AAPL_10K, locator={"char_start": -1, "char_end": 10})
    )
    assert negative["code"] == "invalid_argument"
    cell = error_of(lambda: provider.documents.read_document(document_id=AAPL_10K, locator={"table": "x", "row": "y"}))
    assert cell["code"] == "invalid_argument" and "table" in cell["message"]


def test_read_document_cursor_works_with_another_page_size(provider):
    first = provider.documents.read_document(document_id=AAPL_10K, max_chars=1000)
    more = provider.documents.read_document(document_id=AAPL_10K, cursor=first["next_cursor"], max_chars=500)
    assert more["source"]["locator"]["char_start"] == 1000


def test_section_lookup_is_exact_for_items_and_survives_part_labels(provider):
    from capinaut_sec.documents import LoadedDocument, SectionSpan
    from capinaut_sec.identifiers import parse_document_id

    doc = LoadedDocument(
        ref=parse_document_id(AAPL_10K),
        text="x" * 300,
        title="t",
        form="10-K",
        filed_at=None,
        sections=[
            SectionSpan("Part IV Signatures", "part_iv_signatures", "Signatures", 0, 100),
            SectionSpan("Item 7A", "item_7a", "Item 7A. Market Risk", 100, 200),
            SectionSpan("Item 10", "item_10", "Item 10. Directors", 200, 300),
        ],
    )
    assert doc.find_section("Item 7") is None
    assert doc.find_section("Item 1") is None
    assert doc.find_section("Item 7A").label == "Item 7A"
    assert doc.find_section("Market Risk").label == "Item 7A"


def test_search_with_no_documents_searches_nothing(provider):
    assert provider.documents.search_documents(query="revenue", document_ids=[]) == {
        "passages": [],
        "next_cursor": None,
    }


def _hits(total, files):
    return {
        "hits": {
            "total": {"value": total},
            "hits": [
                {"_id": f"0000320193-26-000026:{f}", "_source": {"ciks": ["0000320193"], "form": "10-K"}} for f in files
            ],
        }
    }


def test_search_stops_when_the_full_text_search_runs_out_of_hits(provider, monkeypatch):
    calls = []
    monkeypatch.setattr(provider.documents, "_efts", lambda *a: calls.append(a) or _hits(5000, ["a.jpg", "b.jpg"]))
    assert provider.documents.search_documents(query="revenue")["passages"] == []
    assert len(calls) == 1


def test_search_stops_calling_sec_when_rate_limited(provider, monkeypatch):
    from capinaut_sec.sec import SecRateLimited

    loads = []

    def rate_limited(*a):
        loads.append(a)
        raise SecRateLimited("slow down")

    monkeypatch.setattr(provider.documents, "_efts", lambda *a: _hits(3, ["a.htm", "b.htm", "c.htm"]))
    monkeypatch.setattr(provider.documents, "load", rate_limited)
    with pytest.raises(SecRateLimited):
        provider.documents.search_documents(query="revenue")
    assert len(loads) == 1


def test_forged_search_cursors_are_invalid_arguments(provider):
    from capinaut_sec.paging import encode_cursor, fingerprint

    fp = fingerprint(q="services revenue", cik=320193, docs=None, start=None, end=None, language=None)
    for cursor in (encode_cursor(0, fp, p="x"), encode_cursor(0, fp, p=-2), encode_cursor(50_000, fp)):
        err = error_of(
            lambda c=cursor: provider.documents.search_documents(query="services revenue", issuer_id=AAPL, cursor=c)
        )
        assert err["code"] == "invalid_argument"


def _doc(name: str, text: str):
    from capinaut_sec.documents import LoadedDocument
    from capinaut_sec.identifiers import parse_document_id

    return LoadedDocument(
        ref=parse_document_id(f"0000320193/0000320193-26-000026/{name}"),
        text=text,
        title=name,
        form="10-K",
        filed_at=None,
    )


def test_search_crosses_document_boundaries_without_losing_or_repeating(provider, monkeypatch):
    texts = {f"d{i}.htm": " ".join(["filler"] * 200 + ["services revenue grew"] + ["filler"] * 200) for i in range(3)}
    monkeypatch.setattr(provider.documents, "_efts", lambda *a: _hits(3, list(texts)))
    monkeypatch.setattr(provider.documents, "load", lambda ref, hint=None: _doc(ref.filename, texts[ref.filename]))
    seen, cursor = [], None
    while True:
        page = provider.documents.search_documents(query="services revenue", limit=2, cursor=cursor)
        seen += [p["document_id"].rsplit("/", 1)[1] for p in page["passages"]]
        cursor = page["next_cursor"]
        if not cursor:
            break
    assert seen == ["d0.htm", "d1.htm", "d2.htm"]


def test_search_keeps_found_passages_when_a_later_document_fails(provider, monkeypatch):
    from capinaut_sec.sec import SecUnavailable

    text = " ".join(["filler"] * 50 + ["services revenue"] + ["filler"] * 50)

    def load(ref, hint=None):
        if ref.filename == "b.htm":
            raise SecUnavailable("503")
        return _doc(ref.filename, text)

    monkeypatch.setattr(provider.documents, "_efts", lambda *a: _hits(2, ["a.htm", "b.htm"]))
    monkeypatch.setattr(provider.documents, "load", load)
    page = provider.documents.search_documents(query="services revenue", limit=5)
    assert len(page["passages"]) == 1 and page["next_cursor"]


def test_search_bounds_the_pages_it_scans_for_unreadable_hits(provider, monkeypatch):
    calls = []

    def efts(query, cik, start, end, page_from):
        calls.append(page_from)
        return _hits(500, [f"x{i}.pdf" for i in range(100)])

    monkeypatch.setattr(provider.documents, "_efts", efts)
    page = provider.documents.search_documents(query="revenue")
    assert page["passages"] == [] and page["next_cursor"]
    assert len(calls) <= 2


def test_passages_never_overlap():
    from capinaut_sec.documents import find_passages

    text = " ".join(["word"] * 60 + ["revenue"] + ["word"] * 10 + ["revenue"] + ["word"] * 60)
    spans = find_passages(text, "revenue")
    assert all(a[1] <= b[0] for a, b in zip(spans, spans[1:], strict=False))


def test_a_rate_limited_filing_lookup_stops_the_read(provider, monkeypatch):
    from capinaut_sec.sec import SecRateLimited

    def find(*a):
        raise SecRateLimited("slow down")

    provider.documents._cache.clear()
    monkeypatch.setattr(provider.documents.filings, "find", find)
    with pytest.raises(SecRateLimited):
        provider.documents.read_document(document_id=AAPL_10K, locator={"section": "Item 7"})


def test_empty_section_is_refused(provider):
    assert (
        error_of(lambda: provider.documents.read_document(document_id=AAPL_10K, locator={"section": " "}))["code"]
        == "invalid_argument"
    )


def test_resolve_applies_mic_to_ciks_and_query_tickers(provider):
    assert provider.issuers.resolve(query="0000320193", mic="XNYS")["matches"] == []
    assert provider.issuers.resolve(query="0000320193", mic="XNAS")["matches"]


def _sectioned(*sections):
    from capinaut_sec.documents import LoadedDocument, SectionSpan
    from capinaut_sec.identifiers import parse_document_id

    return LoadedDocument(
        ref=parse_document_id(AAPL_10K),
        text="x" * 100 * len(sections),
        title="t",
        form="10-Q",
        filed_at=None,
        sections=[
            SectionSpan(label, key, title, i * 100, i * 100 + 100) for i, (label, key, title) in enumerate(sections)
        ],
    )


def test_ambiguous_10q_items_are_refused_and_bare_numbers_match(provider, monkeypatch):
    doc = _sectioned(
        ("Part I, Item 1", "part_i_item_1", "Financial Statements"),
        ("Part I, Item 2", "part_i_item_2", "Management's Discussion and Analysis"),
        ("Part II, Item 1", "part_ii_item_1", "Legal Proceedings"),
    )
    assert doc.find_section("Item 1") is None
    assert len(doc.find_sections("Item 1")) == 2
    assert doc.find_section("2").label == "Part I, Item 2"
    assert doc.find_section("Part II, Item 1").label == "Part II, Item 1"
    assert doc.find_section("MD&A").label == "Part I, Item 2"
    monkeypatch.setattr(provider.documents, "load", lambda ref, hint=None: doc)
    err = error_of(lambda: provider.documents.read_document(document_id=AAPL_10K, locator={"section": "Item 1"}))
    assert err["code"] == "invalid_argument" and "ambiguous" in err["message"]


def test_document_ids_cannot_be_combined_with_filters(provider):
    err = error_of(
        lambda: provider.documents.search_documents(query="revenue", document_ids=[AAPL_10K], issuer_id=AAPL)
    )
    assert err["code"] == "invalid_argument"


def test_search_before_full_text_coverage_is_empty(provider, monkeypatch):
    monkeypatch.setattr(provider.documents, "_efts", lambda *a: pytest.fail("EFTS called"))
    assert provider.documents.search_documents(query="revenue", date_to="1999-12-31")["passages"] == []


def test_search_keeps_passages_when_the_next_full_text_page_fails(provider, monkeypatch):
    from capinaut_sec.sec import SecUnavailable

    text = " ".join(["filler"] * 50 + ["services revenue"] + ["filler"] * 50)

    def efts(query, cik, start, end, page_from):
        if page_from:
            raise SecUnavailable("503")
        return _hits(500, ["a.htm"] + [f"x{i}.pdf" for i in range(99)])

    monkeypatch.setattr(provider.documents, "_efts", efts)
    monkeypatch.setattr(provider.documents, "load", lambda ref, hint=None: _doc(ref.filename, text))
    page = provider.documents.search_documents(query="services revenue", limit=5)
    assert len(page["passages"]) == 1 and page["next_cursor"]


def test_search_hits_parsed_without_their_form_are_not_cached(provider, monkeypatch):
    from capinaut_sec.filings import FilingRow
    from capinaut_sec.identifiers import parse_document_id

    provider.documents._cache.clear()
    monkeypatch.setattr(provider.documents.sec, "archive", lambda *a: b"<html><body>services revenue</body></html>")
    hint = FilingRow(320193, "0000320193-26-000026", "10-K", "2026-10-31", None, "guess.htm", None, None)
    provider.documents.load(parse_document_id("0000320193/0000320193-26-000026/other.htm"), hint)
    assert provider.documents._cache == {}
    provider.documents.load(parse_document_id("0000320193/0000320193-26-000026/guess.htm"), hint)
    assert len(provider.documents._cache) == 1


def test_heading_names_match_whole_words_and_report_ambiguity():
    doc = _sectioned(
        ("Item 7", "item_7", "Item 7. Management's Discussion and Analysis of Financial Condition"),
        ("Item 8", "item_8", "Item 8. Financial Statements and Supplementary Data"),
        ("Item 15", "item_15", "Item 15. Exhibit and Financial Statement Schedules"),
    )
    assert len(doc.find_sections("Financial")) == 3 and doc.find_section("Financial") is None
    assert doc.find_section("Financial Statements").label == "Item 8"  # not Item 15's "Statement Schedules"
    assert doc.find_section("MD&A").label == "Item 7"
    assert doc.find_sections("Item") == []
