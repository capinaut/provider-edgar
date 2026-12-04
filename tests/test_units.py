"""Pure functions: periods, values, ids, cursors, query handling, section placement, config."""

from __future__ import annotations

import pytest

from capinaut_sec.config import ConfigError, load_settings, validate_identity
from capinaut_sec.documents import efts_query, find_passages, query_patterns, section_spans
from capinaut_sec.errors import ProviderError
from capinaut_sec.facts import decimal_string, dedupe, make_period, make_value
from capinaut_sec.identifiers import mic_for_exchange, parse_document_id, require_issuer
from capinaut_sec.paging import decode_cursor, encode_cursor, fingerprint

APPLE_FYE = (9, 26)


@pytest.mark.parametrize(
    ("start", "end", "fye", "label", "cumulative"),
    [
        ("2025-09-28", "2026-09-26", APPLE_FYE, "FY2026", False),
        ("2025-09-28", "2025-12-27", APPLE_FYE, "Q1 2026", False),
        ("2025-09-28", "2026-03-28", APPLE_FYE, "H1 2026", True),
        ("2025-09-28", "2026-06-27", APPLE_FYE, "9M 2026", True),
        ("2026-03-29", "2026-06-27", APPLE_FYE, "Q3 2026", False),
        ("2026-01-01", "2026-09-30", (12, 31), "9M 2026", True),
        ("2026-07-01", "2026-09-30", (12, 31), "Q3 2026", False),
        ("2025-02-01", "2026-01-31", (1, 31), "FY2026", False),  # retail year ending in January
        ("2026-01-01", "2026-09-30", None, "9M 2026", True),  # no fiscal year end known: calendar
        ("2026-01-15", "2026-02-20", (12, 31), "2026-01-15 to 2026-02-20", False),
    ],
)
def test_period_labels(start, end, fye, label, cumulative):
    period = make_period(start, end, fye)
    assert period["label"] == label
    assert period["cumulative"] is cumulative
    assert "instant" not in period


def test_instant_period():
    assert make_period(None, "2026-09-26", APPLE_FYE) == {
        "start": "2026-09-26",
        "end": "2026-09-26",
        "label": "2026-09-26",
        "cumulative": False,
        "instant": True,
    }


@pytest.mark.parametrize(
    ("raw", "text"),
    [
        (394328000000, "394328000000"),
        (6.11, "6.11"),
        (-0.5, "-0.5"),
        (1e-7, "0.0000001"),
        (2.50, "2.5"),
        (0, "0"),
        ("12", "12"),
        (True, None),
        (None, None),
        ("abc", None),
    ],
)
def test_decimal_strings(raw, text):
    assert decimal_string(raw) == text


def test_values_by_unit():
    assert make_value(5, "USD") == {"value": "5", "scale": 0, "unit": "currency", "currency": "USD"}
    assert make_value(6.11, "USD/shares") == {"value": "6.11", "scale": 0, "unit": "per_share", "currency": "USD"}
    assert make_value(100, "shares")["unit"] == "shares"
    assert make_value(0.21, "pure")["unit"] == "pure"
    assert make_value(3, "Year") == {"value": "3", "scale": 0, "unit": "other", "unit_label": "Year"}
    assert make_value(10, "TWD")["currency"] == "TWD"


def test_dedupe_keeps_earliest_filing_and_separates_restatements():
    rows = [
        {"start": "2025-01-01", "end": "2025-12-31", "val": 100, "accn": "B", "filed": "2027-02-01", "form": "10-K"},
        {"start": "2025-01-01", "end": "2025-12-31", "val": 100, "accn": "A", "filed": "2026-02-01", "form": "10-K"},
        {"start": "2025-01-01", "end": "2025-12-31", "val": 98, "accn": "C", "filed": "2027-02-01", "form": "10-K"},
        {"start": "2024-01-01", "end": "2024-12-31", "val": 90, "accn": "A", "filed": "2026-02-01", "form": "10-K"},
    ]
    facts = dedupe("us-gaap:X", "X", {"USD": rows})
    by_period = {}
    for fact in facts:
        by_period.setdefault(fact.raw["end"], []).append(fact)
    fy25 = by_period["2025-12-31"]
    assert [(f.raw["accn"], f.raw["val"], f.variant) for f in fy25] == [("A", 100, 0), ("C", 98, 1)]
    assert [(f.raw["accn"], f.variant) for f in by_period["2024-12-31"]] == [("A", None)]


def test_document_ids():
    ref = parse_document_id("0000320193/0000320193-26-000026/aapl-20260926.htm")
    assert (ref.cik, ref.accession, ref.filename) == (320193, "0000320193-26-000026", "aapl-20260926.htm")
    assert parse_document_id("320193/000032019326000026").filename is None
    nested = parse_document_id("0000320193/0001140361-26-046128/xslF345X06/form4.xml")
    assert nested.filename == "xslF345X06/form4.xml"
    bare = parse_document_id("0000320193-26-000026:aapl-20260926.htm")
    assert (bare.cik, bare.filename) == (320193, "aapl-20260926.htm")
    for bad in ("nonsense", "0000320193/../etc", "0000320193/0000320193-26-000026/../../x", "0000000000-26-000001"):
        with pytest.raises(ProviderError) as info:
            parse_document_id(bad)
        assert info.value.code == "not_found"


def test_issuer_ids():
    assert require_issuer("0000320193") == 320193
    assert require_issuer("320193") == 320193
    assert require_issuer("CIK0000320193") == 320193
    with pytest.raises(ProviderError) as info:
        require_issuer("capinaut-conformance-does-not-exist")
    assert info.value.code == "not_found"


def test_exchange_mics():
    assert mic_for_exchange("Nasdaq") == "XNAS"
    assert mic_for_exchange("NYSE") == "XNYS"
    assert mic_for_exchange("CBOE") == "BATS"
    assert mic_for_exchange("OTC") == "OTCM"
    assert mic_for_exchange(None) is None
    assert mic_for_exchange("Moon Exchange") is None


def test_cursors_are_bound_to_their_query():
    fp = fingerprint(a=1)
    assert decode_cursor(encode_cursor(40, fp), fp)["o"] == 40
    assert decode_cursor(None, fp) == {"o": 0}
    for bad in ("not-base64!", encode_cursor(40, fingerprint(a=2))):
        with pytest.raises(ProviderError) as info:
            decode_cursor(bad, fp)
        assert info.value.code == "invalid_argument"


def test_efts_query_drops_bare_ampersands():
    assert efts_query("JPMORGAN CHASE & CO") == "JPMORGAN CHASE CO"
    assert efts_query('AT&T "A & B"') == 'AT&T "A & B"'


def test_passages_prefer_the_phrase_and_report_exact_spans():
    text = "Revenue grew. " * 40 + "Services revenue rose 14% on App Store growth. " + "Filler. " * 80
    spans = find_passages(text, "services revenue")
    assert spans
    start, end = spans[0]
    assert "Services revenue rose" in text[start:end]
    assert len(query_patterns('"net sales" iPhone')) == 2


def test_section_spans_skip_the_table_of_contents():
    text = (
        "Table of Contents\nItem 1. Business 1\nItem 1A. Risk Factors 5\n\n"
        "Item 1. Business\n\nThe Company designs products.\n\n"
        "Item 1A. Risk Factors\n\nThe business is risky.\n"
    )
    spans = section_spans(
        text,
        [
            ("part_i_item_1", "Item 1", "Item 1. Business", "Item 1.\xa0\xa0Business\n\nThe Company designs products."),
            ("part_i_item_1a", "Item 1A", "Item 1A. Risk Factors", "Item 1A. Risk Factors\n\nThe business is risky."),
        ],
    )
    assert [s.label for s in spans] == ["Item 1", "Item 1A"]
    assert text[spans[0].start :].startswith("Item 1. Business\n\nThe Company")
    assert text[spans[1].start : spans[1].end].strip() == "Item 1A. Risk Factors\n\nThe business is risky."


def test_identity_is_required():
    with pytest.raises(ConfigError, match="CAPINAUT_SEC_IDENTITY"):
        load_settings({})
    with pytest.raises(ConfigError, match="does not look like"):
        validate_identity("just-a-name")
    assert validate_identity("  Jane   Analyst jane@example.com ") == "Jane Analyst jane@example.com"
    settings = load_settings({"CAPINAUT_SEC_IDENTITY": "Jane Analyst jane@example.com", "CAPINAUT_SEC_MAX_RPS": "5"})
    assert settings.max_rps == 5
    with pytest.raises(ConfigError, match="between 1 and 10"):
        load_settings({"CAPINAUT_SEC_IDENTITY": "Jane Analyst jane@example.com", "CAPINAUT_SEC_MAX_RPS": "11"})


def test_replay_needs_no_identity(tmp_path):
    (tmp_path / "manifest.json").write_text("{}")
    assert load_settings({"CAPINAUT_SEC_REPLAY": str(tmp_path)}).replay_dir == tmp_path
    with pytest.raises(ConfigError, match="no manifest.json"):
        load_settings({"CAPINAUT_SEC_REPLAY": str(tmp_path / "typo")})


def test_identity_must_be_ascii():
    with pytest.raises(ConfigError, match="plain ASCII"):
        validate_identity("José Núñez jose@example.com")


def test_three_letter_units_that_are_not_currencies():
    assert make_value(5, "BOE")["unit"] == "other"
    assert make_value(5, "USD")["unit"] == "currency"
    assert make_value(5, "USD/shares")["unit"] == "per_share"
    assert make_value(5, "USD/shares/x")["unit"] == "other"


def test_tampered_cursors_are_refused():
    fp = fingerprint(q="x")
    good = encode_cursor(3, fp)
    for bad in (good + "!!!", "@@@" + good, encode_cursor(True, fp)):
        with pytest.raises(ProviderError):
            decode_cursor(bad, fp)


def test_rate_limit_without_retry_after_waits_out_the_sec_block():
    from capinaut_sec.app import as_provider_error
    from capinaut_sec.sec import SecRateLimited

    assert as_provider_error(SecRateLimited("x")).extra["retry_after_seconds"] == 600
    assert as_provider_error(SecRateLimited("x", -5)).extra["retry_after_seconds"] == 0


def test_period_windows_select_by_period_end():
    from capinaut_sec.facts import _within

    assert _within("2025-09-28", "2026-09-26", "2026-01-01", "2026-12-31")  # Apple's FY2026
    assert not _within("2024-09-29", "2025-09-27", "2026-01-01", "2026-12-31")


class _Response:
    def __init__(self, status: int, text: str = "") -> None:
        self.status_code = status
        self.text = text
        self.content = text.encode()


def test_a_403_rate_threshold_blocks_further_requests(monkeypatch):
    import edgar.httprequests

    from capinaut_sec.sec import SecFetcher, SecRateLimited

    calls = []
    monkeypatch.setattr(
        edgar.httprequests,
        "get_with_retry",
        lambda url: calls.append(url) or _Response(403, "<h1>Request Rate Threshold Exceeded</h1>"),
    )
    fetcher = SecFetcher()
    with pytest.raises(SecRateLimited) as first:
        fetcher.get("https://www.sec.gov/a")
    assert first.value.retry_after == 600
    with pytest.raises(SecRateLimited):
        fetcher.get("https://www.sec.gov/b")
    assert len(calls) == 1  # the second request never left the process


def test_oversized_archive_bodies_are_not_cached():
    from capinaut_sec.sec import MAX_DOCUMENT_BYTES, SecClient

    class Big:
        calls = 0

        def get(self, url):
            Big.calls += 1
            return b"x" * (MAX_DOCUMENT_BYTES + 1)

    client = SecClient(Big())
    client.archive(320193, "0000320193-26-000026", "full.txt")
    client.archive(320193, "0000320193-26-000026", "full.txt")
    assert Big.calls == 2 and client.archive_cache.size == 0
