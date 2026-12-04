# Capinaut SEC

The free reference Data Provider for US SEC EDGAR data. It is an MCP server implementing the [Capinaut Data Provider Protocol](https://github.com/capinaut/protocol) 0.1.0. It serves filings, filing text and XBRL financial facts, and every result carries a `source` block that traces it to the filing on sec.gov.

- **Free, with no account.** It uses only SEC's public endpoints. You don't need an API key, and no hosted third party is involved.
- **Runs on your machine.** Queries go to sec.gov and nowhere else.
- **Built on [EdgarTools](https://github.com/dgunning/edgartools)** (MIT), which handles HTML rendering, 10-K/10-Q/8-K item detection and the throttled HTTP client.

Capinaut SEC is an independent open-source project. It is not affiliated with, endorsed by or licensed by the U.S. Securities and Exchange Commission. EDGAR® is a registered trademark of the SEC; this project uses the name only to describe where its data comes from.

Status: 0.1.0, the first implementation. Apache-2.0.

## Install and run

Requires Python 3.11 or later and [uv](https://docs.astral.sh/uv/).

```sh
export CAPINAUT_SEC_IDENTITY="Jane Analyst jane@example.com"   # your name and email (see below)

uvx capinaut-sec serve --http            # http://127.0.0.1:8765/mcp
uvx capinaut-sec serve --stdio
```

It is on PyPI as [`capinaut-sec`](https://pypi.org/project/capinaut-sec/); `pip install capinaut-sec` works too. Pin a version with `uvx capinaut-sec@0.1.0 …`.

`serve --http` takes `--host` (default `127.0.0.1`) and `--port` (default `8765`). The endpoint is `POST /mcp`, using stateless Streamable HTTP with JSON responses, as the protocol requires. `GET /healthz` answers `ok`. `serve --stdio` serves the same tools over stdin/stdout.

### Your SEC identity (required)

The SEC [requires every automated client to identify itself](https://www.sec.gov/search-filings/edgar-search-assistance/accessing-edgar-data) with a name and contact email in the `User-Agent` header, and blocks clients that don't. The identity you give is the one sent, so set it to **your own** name and email:

```sh
export CAPINAUT_SEC_IDENTITY="Jane Analyst jane@example.com"
```

The server refuses to start without it. The identity goes only to sec.gov, as the User-Agent of each request.

| Variable | Default | Meaning |
|---|---|---|
| `CAPINAUT_SEC_IDENTITY` | none (required) | `Name email@example.com`, sent to sec.gov as User-Agent |
| `CAPINAUT_SEC_MAX_RPS` | `8` | Requests per second to sec.gov, 1–10 (SEC's fair-access limit is 10) |
| `CAPINAUT_SEC_CACHE_DIR` | user cache dir (`~/.cache/capinaut-sec` on Linux, `~/Library/Caches/capinaut-sec` on macOS, `%LOCALAPPDATA%\capinaut-sec` on Windows) | On-disk HTTP cache |
| `CAPINAUT_SEC_REPLAY` | unset | Testing only: answer from recorded responses in this directory and never contact sec.gov |

## Connect it

### Claude Code

```sh
# stdio: Claude Code starts the server
claude mcp add capinaut-sec --env CAPINAUT_SEC_IDENTITY="Jane Analyst jane@example.com" \
  -- uvx capinaut-sec serve --stdio

# HTTP: you run `capinaut-sec serve --http` yourself
claude mcp add --transport http capinaut-sec http://127.0.0.1:8765/mcp
```

### Codex

In `~/.codex/config.toml`:

```toml
# stdio
[mcp_servers.capinaut-sec]
command = "uvx"
args = ["capinaut-sec", "serve", "--stdio"]
env = { CAPINAUT_SEC_IDENTITY = "Jane Analyst jane@example.com" }

# or HTTP, with `capinaut-sec serve --http` running
# [mcp_servers.capinaut-sec]
# url = "http://127.0.0.1:8765/mcp"
```

## Tools

These are the eight core tools of the protocol. The provider declares no optional capabilities: it has no prices, estimates or events, so it doesn't list `get_prices`, `get_fx`, `get_estimates` or `list_events`.

| Tool | What it does on EDGAR |
|---|---|
| `describe_provider` | One Region, `us` ("United States (SEC EDGAR)"), with the MICs XNYS, XNAS, XASE, ARCX, BATS, OTCM and TXSE. Authentication is `none`, and the privacy declaration is below. |
| `resolve` | Matches a ticker (with optional MIC), a company name, or a CIK against SEC's [`company_tickers_exchange.json`](https://www.sec.gov/files/company_tickers_exchange.json). CIKs with no ticker are checked against the submissions API. SEC publishes no ISINs, and LEIs only per registrant, so `isin` and `lei` match nothing. |
| `get_issuer` | Reads the [submissions API](https://data.sec.gov/submissions/CIK0000320193.json): name, former names, SIC as `sector`, fiscal year end, state of incorporation, country, website (when SEC has one), LEI (when filed) and Listings. |
| `list_filings` | Lists filings from the submissions API, newest first, including the older pages when your dates or paging reach them. `types` takes SEC form types (`10-K`, `10-Q`, `8-K`, `20-F`, `6-K` …, matched exactly, so ask for `10-K/A` separately) or the labels `annual_report`, `interim_report`, `material_event`, `proxy` and `insider_transaction`. |
| `read_document` | Returns the filed document as text, using EdgarTools' rendering of the HTML (`.txt` documents are served as filed). `locator` takes `char_start`/`char_end`, or a `section` such as `Item 7`, `Item 1A`, `Part I, Item 2` or `Risk Factors`, from EdgarTools' 10-K/10-Q/8-K/20-F item detection. Character offsets count Unicode code points (not UTF-16 units). Other locator keys are refused: a fact's `table`/`row`/`column` locator names XBRL data, not a spot in the text. Long text pages through `next_cursor`, and `max_chars` is capped at 50,000. The `document` block lists the detected sections with their character spans. |
| `search_documents` | Runs [EDGAR full-text search](https://efts.sec.gov/LATEST/search-index) on the query, optionally scoped to the issuer's CIK and `from`/`to` dates. It then fetches the matching documents and returns passages around the matches, each with its exact character span. Results come in relevance order. Each call is bounded to at most 3 documents and 3 passages per document, and further results are reached with `next_cursor`. `document_ids` searches inside the documents you give instead (and can't be combined with `issuer_id`, `from` or `to`); if one of them can't be read, the call fails rather than silently skipping a document you named. |
| `list_concepts` | Lists the concepts in the issuer's [companyfacts](https://data.sec.gov/api/xbrl/companyfacts/CIK0000320193.json) (`us-gaap`, `ifrs-full`, `dei`, `srt` …) with their labels, units and available period labels. |
| `get_facts` | Returns companyfacts values as filed. See "Facts" below. |

### Identifiers

- `issuer_id` is the zero-padded CIK, for example `0000320193`. `identifiers.provider_ids` is `{"cik": "0000320193"}`.
- `listing_id` is `<MIC>:<ticker>`, for example `XNAS:AAPL`. SEC's exchange names map to MICs as follows: NYSE→XNYS, Nasdaq→XNAS, NYSE American→XASE, NYSE Arca→ARCX, Cboe→BATS, OTC→OTCM, TXSE→TXSE. The trading currency is USD.
- `document_id` is `<CIK>/<accession number>/<file>`, for example `0000320193/0000320193-26-000026/aapl-20260926.htm`. It is the accession number plus the document inside the filing. The CIK is included because an accession number's prefix is the filer's CIK, which for documents filed by an agent is not the issuer's, so the accession number alone doesn't locate the file. `<CIK>/<accession>` without a file name opens the filing's primary document.

### Source blocks

| Field | Filing text (`read_document`, `search_documents`, `list_filings`) | XBRL fact (`get_facts`) |
|---|---|---|
| `document_id` | `<CIK>/<accession>/<file>` | The filing that first reported the fact, with its primary document when known |
| `url` | The sec.gov archive URL of the document | The sec.gov archive URL of that filing's primary document, or its index page |
| `locator` | `char_start`/`char_end` into the document's text, plus `section` (for example `Item 7`) when the span falls in a detected item | `row` = concept (`us-gaap:Revenues`), `column` = period (`2025-09-28/2026-09-26`, or the date for balances), `table` = the reporting form and fiscal period (`XBRL financial data, 10-K (fiscal 2026 FY)`), `cell` = SEC's `frame` when present (`frame CY2026`) |
| `filed_at` | Filing date | Filing date of the reporting filing |
| `period` | none | The fact's period |
| `dataset` | none | `sec-xbrl-companyfacts` |
| `as_of` | The time of the call | The time of the call |
| `licence` | `{name: "SEC EDGAR public data", redistribution: "allowed", url: "https://www.sec.gov/about/privacy-information#dissemination"}` | Same |
| `origin` | `as_filed` | `as_filed` |

Issuer data (`get_issuer`, `resolve`) cites the submissions API or the company tickers file by `url` and `dataset`. The provider computes, extracts or translates nothing, so every origin is `as_filed`.

### Facts

- Values are exactly as filed: a decimal string in the filed unit, with `scale` 0 (SEC's JSON gives whole values, not "in millions"). Values are never converted, annualised or restated. Units map as follows: ISO 4217 codes such as `USD` → `currency`, `USD/shares` → `per_share`, `shares`, `pure`, and anything else → `other` with `unit_label`.
- Each fact appears once. A value repeated as a comparative in later filings is reported with the source of the **earliest** filing that reported it.
- A later filing that reports a **different** value for the same concept, unit and period is a separate fact. This covers restatements, and also rounded figures in other forms such as a proxy statement. When a period has more than one value, each fact carries `variant` 0, 1, … in the order first filed.
- Period labels follow the issuer's fiscal year: `FY2026`, `Q1 2026`, `H1 2026` and `9M 2026` (cumulative), where the year is the one in which the fiscal year ends. Balances (`instant`) are labelled with their date.
- `period_from`/`period_to` select periods by their **end** date, so a fiscal year ending in September 2026 is in a 2026 window.
- companyfacts holds only entity-wide facts without dimensions, so every fact is `consolidated: true` with no `dimensions`, and `consolidated: false` matches nothing.

## Caching and rate limits

- All requests to sec.gov go through EdgarTools' shared HTTP client. Its one rate limiter covers every request (8 per second by default, never more than 10), and it sends your identity and retries transient errors.
- Its on-disk cache, in your cache directory, keeps archive documents indefinitely (they never change) and revalidates submissions and XBRL data after a short time.
- On top of that, an in-memory cache keeps parsed SEC JSON (tickers for 24 hours, submissions for 10 minutes, companyfacts for 1 hour, search results for 10 minutes), the last 96 MiB of documents, and the last 8 rendered documents. A burst of calls about one company costs about one request per resource.

## Limits

- Section detection is EdgarTools' and is best effort. When no sections are detected, read by character span.
- Full-text search covers what EDGAR full-text search covers (2001 onwards). Passages are found locally with a phrase-first match (plurals tolerated), so a search hit whose wording only EFTS's stemming matched may give no passage.
- PDFs, images and XBRL instance files can't be read as text. HTML and `.txt` documents can, including rendered XML forms such as Form 4.
- There are no prices, estimates or events.

## Development

```sh
uv sync
uv run pytest -q              # offline: replays tests/fixtures/sec
uv run ruff check . && uv run ruff format --check .

# Refresh the recorded SEC responses (live, throttled, with your identity):
CAPINAUT_SEC_IDENTITY="Your Name you@example.com" uv run python scripts/record_fixtures.py

# Conformance suite (Node 22.18+), against a running server:
git clone https://github.com/capinaut/protocol && (cd protocol/conformance && npm ci)
CAPINAUT_SEC_REPLAY=tests/fixtures/sec uv run capinaut-sec serve --http &   # or live, with your identity
node protocol/conformance/src/cli.ts conformance/replay.json
```

`src/capinaut_sec/protocol_tools.json` is a vendored copy of the protocol's `bundled/tools.json`, and CI checks that the two match. Refresh it from the protocol repository; don't edit it here.

**Releasing.** Bump `version` in `pyproject.toml` (and `uv lock`), merge, then push a matching tag (`git tag -a v0.1.1 -m v0.1.1 && git push origin v0.1.1`). The Release workflow tests, builds and publishes it to PyPI through trusted publishing; it refuses a tag that doesn't match the version.

## Licence

The code is Apache-2.0 (see [LICENSE](LICENSE)). The data is SEC EDGAR public data: the SEC states that information on sec.gov [may be copied or further distributed without its permission](https://www.sec.gov/about/privacy-information#dissemination), and asks that the SEC be cited as the source. This project isn't affiliated with or endorsed by the SEC. See [SECURITY.md](SECURITY.md) for privacy and security.
