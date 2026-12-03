"""Every request to sec.gov goes through here.

- One shared rate limiter for everything: requests go through EdgarTools' HTTP client
  (``edgar.httprequests``), which throttles all of them, ours and EdgarTools' own,
  under one per-second budget (``CAPINAUT_EDGAR_MAX_RPS``, default 8, never above
  SEC's 10), sends the user's declared identity as User-Agent, retries transient
  failures, and keeps an on-disk HTTP cache (immutable archive files forever,
  submissions and XBRL APIs briefly).
- On top, an in-memory TTL cache of parsed JSON and archive bytes, so a burst of tool
  calls about one company costs one request per resource.
- ``ReplayFetcher`` answers from recorded responses (tests, CI conformance), and
  ``RecordingFetcher`` records live responses as fixtures.
"""

from __future__ import annotations

import gzip
import hashlib
import json
import threading
import time
from collections import OrderedDict
from collections.abc import Callable
from pathlib import Path
from typing import Any, Protocol
from urllib.parse import urlencode

SEC_WWW = "https://www.sec.gov"
SEC_DATA = "https://data.sec.gov"
SEC_EFTS = "https://efts.sec.gov/LATEST/search-index"

TICKERS_URL = f"{SEC_WWW}/files/company_tickers_exchange.json"

# Seconds an in-memory copy is served before asking again (EdgarTools' disk cache may
# still answer the re-request without a round trip).
TTL_TICKERS = 24 * 3600
TTL_SUBMISSIONS = 10 * 60
TTL_SUBMISSIONS_PAGE = 24 * 3600
TTL_FACTS = 60 * 60
TTL_SEARCH = 10 * 60
ARCHIVE_CACHE_BYTES = 96 * 1024 * 1024


class SecError(Exception):
    pass


class SecNotFound(SecError):
    pass


class SecRateLimited(SecError):
    def __init__(self, message: str, retry_after: int | None = None) -> None:
        super().__init__(message)
        self.retry_after = retry_after


class SecUnavailable(SecError):
    pass


class Fetcher(Protocol):
    def get(self, url: str) -> bytes: ...


class EdgarFetcher:
    """Live requests through EdgarTools' throttled, identity-carrying, caching client."""

    def get(self, url: str) -> bytes:
        from edgar.httprequests import TooManyRequestsError, get_with_retry

        try:
            response = get_with_retry(url)
        except TooManyRequestsError as exc:
            raise SecRateLimited("sec.gov is rate limiting this client.", getattr(exc, "retry_after", None)) from exc
        except Exception as exc:  # transport errors after EdgarTools' retries
            raise SecUnavailable(f"sec.gov did not answer: {type(exc).__name__}") from exc
        if response.status_code == 404:
            raise SecNotFound(url)
        if response.status_code == 429:
            raise SecRateLimited("sec.gov is rate limiting this client.")
        if response.status_code == 403:
            raise SecUnavailable(
                "sec.gov refused the request (403). Check that CAPINAUT_EDGAR_IDENTITY names you and a real email."
            )
        if response.status_code >= 400:
            raise SecUnavailable(f"sec.gov answered HTTP {response.status_code}.")
        return response.content


def _fixture_name(url: str) -> str:
    return hashlib.sha256(url.encode()).hexdigest()[:20] + ".gz"


class ReplayFetcher:
    """Answers from a directory of recorded responses; never touches the network."""

    def __init__(self, directory: Path) -> None:
        self.directory = Path(directory)
        manifest = self.directory / "manifest.json"
        self.manifest: dict[str, Any] = json.loads(manifest.read_text()) if manifest.exists() else {}

    def get(self, url: str) -> bytes:
        entry = self.manifest.get(url)
        if entry is None:
            raise SecUnavailable(f"no recorded response for {url} (replay mode)")
        if entry.get("status") == 404:
            raise SecNotFound(url)
        return gzip.decompress((self.directory / entry["file"]).read_bytes())


class RecordingFetcher:
    """Fetches live and writes each response (optionally trimmed) into a replay directory."""

    def __init__(self, inner: Fetcher, directory: Path, trim: Callable[[str, bytes], bytes] | None = None) -> None:
        self.inner = inner
        self.directory = Path(directory)
        self.directory.mkdir(parents=True, exist_ok=True)
        self.trim = trim or (lambda url, body: body)
        manifest = self.directory / "manifest.json"
        self.manifest: dict[str, Any] = json.loads(manifest.read_text()) if manifest.exists() else {}

    def get(self, url: str) -> bytes:
        try:
            body = self.trim(url, self.inner.get(url))
        except SecNotFound:
            self.manifest[url] = {"status": 404}
            self._save()
            raise
        name = _fixture_name(url)
        (self.directory / name).write_bytes(gzip.compress(body, mtime=0))
        self.manifest[url] = {"file": name}
        self._save()
        return body

    def _save(self) -> None:
        text = json.dumps(dict(sorted(self.manifest.items())), indent=1)
        (self.directory / "manifest.json").write_text(text + "\n")


class _TTLCache:
    def __init__(self, max_entries: int = 256) -> None:
        self.max_entries = max_entries
        self.items: OrderedDict[str, tuple[float, Any]] = OrderedDict()
        self.lock = threading.Lock()

    def get(self, key: str) -> Any | None:
        with self.lock:
            hit = self.items.get(key)
            if hit is None:
                return None
            expires, value = hit
            if expires < time.monotonic():
                del self.items[key]
                return None
            self.items.move_to_end(key)
            return value

    def put(self, key: str, value: Any, ttl: float) -> None:
        with self.lock:
            self.items[key] = (time.monotonic() + ttl, value)
            self.items.move_to_end(key)
            while len(self.items) > self.max_entries:
                self.items.popitem(last=False)


class _ByteLRU:
    def __init__(self, budget: int) -> None:
        self.budget = budget
        self.size = 0
        self.items: OrderedDict[str, bytes] = OrderedDict()
        self.lock = threading.Lock()

    def get(self, key: str) -> bytes | None:
        with self.lock:
            value = self.items.get(key)
            if value is not None:
                self.items.move_to_end(key)
            return value

    def put(self, key: str, value: bytes) -> None:
        with self.lock:
            if key in self.items:
                return
            self.items[key] = value
            self.size += len(value)
            while self.size > self.budget and len(self.items) > 1:
                _, dropped = self.items.popitem(last=False)
                self.size -= len(dropped)


def cik10(cik: int | str) -> str:
    return f"{int(cik):010d}"


def archive_url(cik: int | str, accession: str, filename: str | None = None) -> str:
    base = f"{SEC_WWW}/Archives/edgar/data/{int(cik)}/{accession.replace('-', '')}"
    return f"{base}/{filename}" if filename else f"{base}/{accession}-index.htm"


class SecClient:
    def __init__(self, fetcher: Fetcher) -> None:
        self.fetcher = fetcher
        self.json_cache = _TTLCache()
        self.archive_cache = _ByteLRU(ARCHIVE_CACHE_BYTES)

    def get_json(self, url: str, ttl: float) -> Any:
        cached = self.json_cache.get(url)
        if cached is not None:
            return cached
        body = self.fetcher.get(url)
        try:
            value = json.loads(body)
        except ValueError as exc:
            raise SecUnavailable(f"sec.gov returned something other than JSON for {url}") from exc
        self.json_cache.put(url, value, ttl)
        return value

    def tickers(self) -> dict[str, Any]:
        return self.get_json(TICKERS_URL, TTL_TICKERS)

    def submissions(self, cik: int | str) -> dict[str, Any]:
        return self.get_json(f"{SEC_DATA}/submissions/CIK{cik10(cik)}.json", TTL_SUBMISSIONS)

    def submissions_page(self, name: str) -> dict[str, Any]:
        return self.get_json(f"{SEC_DATA}/submissions/{name}", TTL_SUBMISSIONS_PAGE)

    def company_facts(self, cik: int | str) -> dict[str, Any]:
        return self.get_json(f"{SEC_DATA}/api/xbrl/companyfacts/CIK{cik10(cik)}.json", TTL_FACTS)

    def filing_index(self, cik: int | str, accession: str) -> dict[str, Any]:
        url = f"{SEC_WWW}/Archives/edgar/data/{int(cik)}/{accession.replace('-', '')}/index.json"
        return self.get_json(url, TTL_SUBMISSIONS_PAGE)

    def full_text_search(self, params: dict[str, str]) -> dict[str, Any]:
        return self.get_json(f"{SEC_EFTS}?{urlencode(params)}", TTL_SEARCH)

    def archive(self, cik: int | str, accession: str, filename: str) -> bytes:
        url = archive_url(cik, accession, filename)
        cached = self.archive_cache.get(url)
        if cached is not None:
            return cached
        body = self.fetcher.get(url)
        self.archive_cache.put(url, body)
        return body
