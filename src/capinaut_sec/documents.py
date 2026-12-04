"""read_document and search_documents: filing text from the EDGAR archives.

A document's text is EdgarTools' plain-text rendering of the filed HTML (``.txt``
documents are served as filed). Every character offset this provider hands out,
in passages' locators and in ``read_document``, is an offset into that one text, so
any locator can be opened again with ``read_document``.

Sections (``Item 1A``, ``Item 7``, ``Part I, Item 2`` …) come from EdgarTools' 10-K /
10-Q / 8-K / 20-F item detection, mapped onto character spans of the same text.
"""

from __future__ import annotations

import logging
import re
import threading
from collections import OrderedDict
from dataclasses import dataclass, field
from datetime import date
from typing import Any

from .errors import ProviderError, invalid_argument, not_found
from .filings import FilingRow, Filings
from .identifiers import DocumentRef, document_id, normalize_accession, parse_document_id, require_issuer
from .identifiers import issuer_id as make_issuer_id
from .paging import DEFAULT_READ_CHARS, MAX_READ_CHARS, decode_cursor, encode_cursor, fingerprint, page_size
from .provenance import document_source
from .sec import MAX_DOCUMENT_BYTES, SecClient, SecNotFound, SecRateLimited, SecUnavailable, archive_url, cik10

logger = logging.getLogger("capinaut_sec")

SECTION_FORMS = {"10-K", "10-K405", "10-KT", "10-Q", "8-K", "20-F"}
TEXT_EXTENSIONS = (".htm", ".html", ".xml", ".txt", ".xhtml")
MAX_DOCS_PER_SEARCH = 3
EFTS_MAX_RESULTS = 10_000  # EDGAR full-text search serves at most this many hits per query
# Locator keys read_document can follow; facts cite XBRL "table"/"row"/"column" cells, which are data, not text.
READABLE_LOCATOR_KEYS = {"char_start", "char_end", "section"}
# Section names that don't appear in the heading text, mapped to text that does.
SECTION_ALIASES = {"mda": "managementsdiscussion"}
EFTS_FIRST_YEAR = date(2001, 1, 1)  # EDGAR full-text search covers 2001 onwards
MAX_EFTS_PAGES_PER_CALL = 2  # bounds the requests one search makes when hits are not readable text
MAX_PASSAGES_PER_DOC = 3
PASSAGE_CHARS = 700
EFTS_PAGE = 100
DOC_CACHE_ENTRIES = 8


@dataclass(frozen=True)
class SectionSpan:
    label: str  # "Item 7", "Part I, Item 2"
    key: str  # EdgarTools' name, e.g. part_ii_item_7
    title: str  # first line of the section, e.g. "Item 7. Management's Discussion and Analysis …"
    start: int
    end: int

    def to_protocol(self) -> dict[str, Any]:
        return {"section": self.label, "title": self.title, "char_start": self.start, "char_end": self.end}


@dataclass
class LoadedDocument:
    ref: DocumentRef  # with filename resolved
    text: str
    title: str
    form: str | None
    filed_at: str | None
    sections: list[SectionSpan] = field(default_factory=list)

    @property
    def document_id(self) -> str:
        return self.ref.document_id

    def section_at(self, offset: int) -> SectionSpan | None:
        for section in self.sections:
            if section.start <= offset < section.end:
                return section
        return None

    def find_sections(self, wanted: str) -> list[SectionSpan]:
        """Sections matching a reference. More than one means it is ambiguous, e.g. "Item 1" on a
        10-Q, which has an Item 1 in Part I and in Part II."""
        key = _section_key(wanted)
        if not key:
            return []
        exact = []
        for section in self.sections:
            candidates = {_section_key(section.label), _section_key(section.key), _section_key(section.title)}
            _, comma, item = section.label.partition(", ")
            if section.label.startswith("Part ") and comma:
                candidates.add(_section_key(item))
            candidates |= {c.removeprefix("item") for c in candidates if c.startswith("item")}  # "7" for Item 7
            if key in candidates:
                exact.append(section)
        if exact:
            return exact
        # An item or part reference ("Item 7", "Part II") must match exactly: a substring
        # match would turn "Item 7" into Item 7A, or "Item 1" into Item 10.
        if re.fullmatch(r"(?:item|part)[0-9a-z]*|[0-9]+[a-z]?", key):
            return []
        # "Risk Factors", "MD&A"-style names: match whole words of the heading text, and
        # return every match so a name like "Financial" is reported as ambiguous.
        if key in SECTION_ALIASES:
            return [s for s in self.sections if SECTION_ALIASES[key] in _section_key(s.title)]
        phrase = _words(wanted)
        return [s for s in self.sections if phrase in _words(s.title)]

    def find_section(self, wanted: str) -> SectionSpan | None:
        found = self.find_sections(wanted)
        return found[0] if len(found) == 1 else None


def _words(text: str) -> str:
    """Lower-cased words separated (and wrapped) by single spaces, for whole-word matching."""
    return " " + " ".join(re.findall(r"[a-z0-9]+", text.lower())) + " "


def _section_key(text: str) -> str:
    return re.sub(r"[^a-z0-9]", "", text.lower().replace("_", ""))


def _normalized(text: str) -> tuple[str, list[int]]:
    """Text with whitespace runs collapsed to one space, plus a map back to original offsets."""
    out: list[str] = []
    index: list[int] = []
    previous_space = False
    for i, ch in enumerate(text):
        if ch.isspace():
            if previous_space:
                continue
            out.append(" ")
            previous_space = True
        else:
            out.append(ch)
            previous_space = False
        index.append(i)
    return "".join(out), index


def section_spans(text: str, sections: list[tuple[str, str, str, str]]) -> list[SectionSpan]:
    """Place each (key, label, title, section text) at its offset in ``text``, in document order.

    Each section is looked up by a prefix of its own text (whitespace-insensitive),
    searching forward from the previous one, so a table-of-contents line is not
    mistaken for the section. A section ends where the next one starts.
    """
    flat, index = _normalized(text)
    found: list[tuple[int, str, str, str]] = []
    position = 0
    for key, label, title, body in sections:
        probe, _ = _normalized(body.strip())
        if not probe:
            continue
        hit = -1
        for length in (300, 120, 60):
            hit = flat.find(probe[:length], position)
            if hit >= 0:
                break
        if hit < 0:
            heading = probe.split(" ", 2)
            short = " ".join(heading[:2])
            hit = flat.find(short, position) if len(short) >= 6 else -1
        if hit < 0:
            continue
        found.append((index[hit], key, label, title))
        position = hit + 1
    spans = []
    for i, (start, key, label, title) in enumerate(found):
        end = found[i + 1][0] if i + 1 < len(found) else len(text)
        spans.append(SectionSpan(label=label, key=key, title=title, start=start, end=end))
    return spans


def _section_label(form: str, part: str | None, item: str | None, key: str) -> str:
    if item:
        label = f"Item {item}"
        if part and form.removesuffix("/A") == "10-Q":
            label = f"Part {part}, {label}"
        return label
    words = key.replace("_", " ").split()
    return " ".join(w.upper() if re.fullmatch(r"[ivx]+", w, re.IGNORECASE) else w.capitalize() for w in words)


def html_to_document(html: str, form: str | None) -> tuple[str, list[tuple[str, str, str, str]]]:
    """EdgarTools' text rendering of filed HTML, and its detected sections."""
    from edgar.documents import ParserConfig, parse_html

    base_form = (form or "").removesuffix("/A")
    config = ParserConfig(form=base_form) if base_form in SECTION_FORMS else ParserConfig()
    parsed = parse_html(html, config)
    text = parsed.text() or ""
    sections: list[tuple[str, str, str, str]] = []
    if base_form in SECTION_FORMS:
        try:
            for key, section in parsed.sections.items():
                body = section.text() or ""
                first_line = " ".join(body.strip().split("\n", 1)[0].split())[:200]
                label = _section_label(base_form, section.part, section.item, key)
                sections.append((key, label, first_line or label, body))
        except Exception:  # section detection is best effort
            logger.warning("section detection failed", exc_info=True)
    return text, sections


_TAG = re.compile(r"<[^>]+>")


def _fallback_text(html: str) -> str:
    import html as htmllib

    text = re.sub(r"(?is)<(script|style)[^>]*>.*?</\1>", " ", html)
    text = re.sub(r"(?i)<br\s*/?>|</p>|</div>|</tr>|</h\d>", "\n", text)
    text = htmllib.unescape(_TAG.sub(" ", text))
    return re.sub(r"[ \t\r\f\v]+", " ", re.sub(r"\n\s*\n+", "\n\n", text)).strip()


def _decode(body: bytes) -> str:
    for encoding in ("utf-8", "cp1252", "latin-1"):
        try:
            return body.decode(encoding)
        except UnicodeDecodeError:
            continue
    return body.decode("utf-8", errors="replace")


def _parse_day(value: str | None, name: str) -> date | None:
    if not value:
        return None
    try:
        return date.fromisoformat(value)
    except ValueError:
        raise invalid_argument(f"{name} must be a date like 2025-12-31.") from None


# -- query terms -----------------------------------------------------------------------

_OPERATORS = {"AND", "OR", "NOT"}


def query_patterns(query: str) -> list[re.Pattern[str]]:
    """Regexes for a query, most specific first: quoted phrases (or the whole query as a
    phrase), then each word. Words tolerate a plural ending and any whitespace."""
    phrases = re.findall(r'"([^"]+)"', query)
    rest = re.sub(r'"[^"]*"', " ", query)
    words = [w for w in re.findall(r"[\w'&.-]+", rest) if w.upper() not in _OPERATORS and not w.startswith("-")]

    def phrase_pattern(text: str) -> re.Pattern[str] | None:
        tokens = [t.strip(".-'") for t in re.findall(r"[\w'&.-]+", text)]
        parts = [re.escape(t) + r"(?:e?s)?" for t in tokens if re.search(r"\w", t)]
        return re.compile(r"\b" + r"[\s\W]+".join(parts) + r"\b", re.IGNORECASE) if parts else None

    patterns: list[re.Pattern[str]] = []
    for phrase in phrases:
        if (p := phrase_pattern(phrase)) is not None:
            patterns.append(p)
    if not phrases and len(words) > 1 and (p := phrase_pattern(" ".join(words))) is not None:
        patterns.append(p)
    for word in words:
        if (p := phrase_pattern(word)) is not None:
            patterns.append(p)
    return patterns


def efts_query(query: str) -> str:
    """EDGAR full-text search finds nothing when a bare "&" stands between words outside quotes
    ("JPMORGAN CHASE & CO"), so drop such tokens; "AT&T" and quoted phrases are left alone."""
    pieces = re.split(r'("[^"]*")', query)
    cleaned = [p if p.startswith('"') else re.sub(r"(?:(?<=\s)|^)[&+|]+(?=\s|$)", " ", p) for p in pieces]
    return " ".join("".join(cleaned).split())


def find_passages(text: str, query: str, max_passages: int = MAX_PASSAGES_PER_DOC) -> list[tuple[int, int]]:
    """Character spans of passages around the best matches of ``query`` in ``text``."""
    spans: list[tuple[int, int]] = []
    for pattern in query_patterns(query):
        for match in pattern.finditer(text):
            window = _window(text, match.start(), match.end())
            if any(window[0] < e and s < window[1] for s, e in spans):
                continue  # overlaps a passage already taken
            spans.append(window)
            if len(spans) >= max_passages:
                return sorted(spans)
        if spans:
            return sorted(spans)
    return sorted(spans)


def _window(text: str, start: int, end: int) -> tuple[int, int]:
    pad = max(0, (PASSAGE_CHARS - (end - start)) // 2)
    a, b = max(0, start - pad), min(len(text), end + pad)
    # Snap outwards-in to whitespace so words are not cut.
    if a > 0:
        space = text.find(" ", a, start)
        newline = text.find("\n", a, start)
        cut = min(x for x in (space, newline, start) if x >= 0)
        a = cut + 1 if cut < start else a
    if b < len(text):
        space = text.rfind(" ", end, b)
        newline = text.rfind("\n", end, b)
        cut = max(space, newline)
        b = cut if cut > end else b
    while a < start and text[a].isspace():
        a += 1
    while b > end and text[b - 1].isspace():
        b -= 1
    return a, b


class Documents:
    def __init__(self, sec: SecClient, filings: Filings) -> None:
        self.sec = sec
        self.filings = filings
        self._cache: OrderedDict[str, LoadedDocument] = OrderedDict()
        self._lock = threading.Lock()

    # -- loading ---------------------------------------------------------------------

    def load(self, ref: DocumentRef, hint: FilingRow | None = None) -> LoadedDocument:
        """Fetch and render a document. ``hint`` carries filing metadata already known (from a
        search hit), saving a walk through the issuer's submissions."""
        row = hint
        if ref.filename is None:
            row = self.filings.find(ref.cik, ref.accession)
            if row is None or not row.primary_document:
                raise not_found(f"No filing {ref.accession} for CIK {cik10(ref.cik)}.")
            ref = DocumentRef(ref.cik, ref.accession, row.primary_document)
        key = ref.document_id
        with self._lock:
            hit = self._cache.get(key)
            if hit is not None:
                self._cache.move_to_end(key)
                return hit
        filename = ref.filename or ""
        if not filename.lower().endswith(TEXT_EXTENSIONS):
            raise not_found(f"{filename} is not a text document (only HTML and text documents can be read).")
        if row is None:
            row = self._row(ref)
        try:
            body = self.sec.archive(ref.cik, ref.accession, filename)
        except SecNotFound:
            raise not_found(f"No document {key} in the EDGAR archives.") from None
        if len(body) > MAX_DOCUMENT_BYTES:
            raise invalid_argument(f"{filename} is {len(body) // (1024 * 1024)} MB; documents over 50 MB are not read.")
        raw = _decode(body)
        form = row.form if row else None
        is_primary = bool(row and row.primary_document == filename)
        sections: list[SectionSpan] = []
        if filename.lower().endswith(".txt"):
            text = raw
        else:
            try:
                text, found = html_to_document(raw, form if is_primary else None)
                sections = section_spans(text, found)
            except Exception:
                logger.warning("EdgarTools could not parse %s; using a plain tag strip", key, exc_info=True)
                text = _fallback_text(raw)
            if not text.strip():
                text = _fallback_text(raw)
        title = f"{row.title}: {filename}" if row else f"{ref.accession}: {filename}"
        loaded = LoadedDocument(
            ref=ref,
            text=text,
            title=title,
            form=form,
            filed_at=row.filing_date if row else None,
            sections=sections,
        )
        if hint is not None and not is_primary:
            # A search hit's primary-document guess can be wrong; don't cache a copy parsed
            # without sections. Its body stays in the archive cache, so a re-parse is cheap.
            return loaded
        with self._lock:
            self._cache[key] = loaded
            while len(self._cache) > DOC_CACHE_ENTRIES:
                self._cache.popitem(last=False)
        return loaded

    def _row(self, ref: DocumentRef) -> FilingRow | None:
        """The filing a document belongs to. Only "no such registrant" means none; a rate limit,
        an outage or a malformed page propagates, so nothing more is sent to sec.gov and no
        document is cached without its form and sections."""
        try:
            return self.filings.find(ref.cik, ref.accession)
        except SecNotFound:
            return None  # an unknown CIK: the archive fetch decides whether the document exists
        except ProviderError as exc:
            if exc.code == "not_found":
                return None
            raise

    def _metadata(self, doc: LoadedDocument) -> dict[str, Any]:
        ref = doc.ref
        meta: dict[str, Any] = {
            "document_id": doc.document_id,
            "title": doc.title,
            "issuer_id": make_issuer_id(ref.cik),
            "language": "en",
            "url": archive_url(ref.cik, ref.accession, ref.filename),
            "accession_number": ref.accession,
            "length": len(doc.text),
        }
        if doc.filed_at:
            meta["filed_at"] = doc.filed_at
        if doc.form:
            meta["type"] = doc.form
        if doc.sections:
            meta["sections"] = [s.to_protocol() for s in doc.sections]
        return meta

    def _source(self, doc: LoadedDocument, start: int, end: int, section: SectionSpan | None = None) -> dict[str, Any]:
        section = section or doc.section_at(start)
        locator: dict[str, Any] = {"char_start": start, "char_end": end}
        if section:
            locator["section"] = section.label
        return document_source(
            document_id=doc.document_id,
            cik=doc.ref.cik,
            accession=doc.ref.accession,
            filename=doc.ref.filename,
            title=doc.title,
            filed_at=doc.filed_at,
            locator=locator,
        )

    # -- read_document ---------------------------------------------------------------

    def read_document(
        self,
        *,
        document_id: str,
        locator: dict[str, Any] | None = None,
        cursor: str | None = None,
        max_chars: int | None = None,
    ) -> dict[str, Any]:
        locator = locator or {}
        if locator.get("page") is not None:
            raise invalid_argument("EDGAR documents have no page numbers; use char_start/char_end or section.")
        unreadable = sorted(set(locator) - READABLE_LOCATOR_KEYS)
        if unreadable:
            raise invalid_argument(
                f"read_document can't follow a locator with {', '.join(unreadable)}: "
                "XBRL table cells are data, not text. Use char_start/char_end or section, or no locator."
            )
        max_chars = min(page_size(max_chars, default=DEFAULT_READ_CHARS, maximum=MAX_READ_CHARS), MAX_READ_CHARS)
        doc = self.load(parse_document_id(document_id))
        length = len(doc.text)
        section: SectionSpan | None = None
        if "char_start" in locator or "char_end" in locator:
            start = int(locator.get("char_start", 0))
            end = int(locator.get("char_end", length))
            if length == 0 and start == 0 and end == 0:
                pass  # the locator an empty document's own source block carries
            elif start < 0 or start >= length or end <= start:
                raise invalid_argument(
                    f"char_start/char_end ({start}, {end}) are outside the document, which has {length} characters."
                )
            end = min(end, length)
        elif "section" in locator:
            if not str(locator["section"]).strip():
                raise invalid_argument("section is empty.")
            matches = doc.find_sections(str(locator["section"]))
            if len(matches) > 1:
                labels = ", ".join(s.label for s in matches)
                raise invalid_argument(
                    f"{locator['section']!r} is ambiguous in {doc.document_id} ({labels}); "
                    "give the item, with its part if the form has parts."
                )
            section = matches[0] if matches else None
            if section is None:
                available = ", ".join(s.label for s in doc.sections) or "none detected in this document"
                raise not_found(f"No section {locator['section']!r} in {doc.document_id}. Sections: {available}.")
            start, end = section.start, section.end
        else:
            start, end = 0, length

        # max_chars is a page size, not part of the query: a cursor works with any page size.
        query_fp = fingerprint(doc=doc.document_id, start=start, end=end)
        offset = decode_cursor(cursor, query_fp)["o"]
        a = start + offset
        if length == 0 and offset == 0:  # e.g. an exhibit that is only an image
            return {
                "document": self._metadata(doc),
                "text": "",
                "source": self._source(doc, 0, 0, section),
                "next_cursor": None,
            }
        if a >= end:
            raise invalid_argument("cursor is past the end of the requested text.")
        b = min(end, a + max_chars)
        return {
            "document": self._metadata(doc),
            "text": doc.text[a:b],
            "source": self._source(doc, a, b, section),
            "next_cursor": encode_cursor(offset + (b - a), query_fp) if b < end else None,
        }

    # -- search_documents ------------------------------------------------------------

    def search_documents(
        self,
        *,
        query: str,
        issuer_id: str | None = None,
        document_ids: list[str] | None = None,
        date_from: str | None = None,
        date_to: str | None = None,
        language: str | None = None,
        cursor: str | None = None,
        limit: int | None = None,
    ) -> dict[str, Any]:
        query = query.strip()
        if not query or (document_ids is None and not efts_query(query)):
            raise invalid_argument("query is empty.")
        limit = page_size(limit, default=5, maximum=20)
        start, end = _parse_day(date_from, "from"), _parse_day(date_to, "to")
        if start and end and start > end:
            raise invalid_argument("from is after to.")
        if document_ids is not None and (issuer_id or start or end):
            raise invalid_argument(
                "document_ids can't be combined with issuer_id, from or to; it already names the documents."
            )
        cik = require_issuer(issuer_id) if issuer_id else None
        query_fp = fingerprint(q=query, cik=cik, docs=document_ids, start=start, end=end, language=language)
        state = decode_cursor(cursor, query_fp)
        state.setdefault("p", 0)
        if type(state["p"]) is not int or state["p"] < 0 or (document_ids is None and state["o"] >= EFTS_MAX_RESULTS):
            raise invalid_argument("cursor is not one this provider issued.")
        if language and not re.match(r"^en\b", language, re.IGNORECASE):
            return {"passages": [], "next_cursor": None}
        if document_ids is None and end and end < EFTS_FIRST_YEAR:
            return {"passages": [], "next_cursor": None}  # before full-text search coverage

        if document_ids is not None:
            candidates = [(parse_document_id(d), None, None) for d in document_ids]
            total = len(candidates)

            def candidate(i: int):
                return candidates[i] if i < total else None
        else:
            hits_cache: dict[int, dict[str, Any]] = {}

            def efts_page(page_from: int) -> dict[str, Any]:
                if page_from not in hits_cache:
                    hits_cache[page_from] = self._efts(query, cik, start, end, page_from)
                return hits_cache[page_from]

            first = efts_page((state["o"] // EFTS_PAGE) * EFTS_PAGE)
            total = min(int(((first.get("hits") or {}).get("total") or {}).get("value") or 0), 10_000)

            def candidate(i: int):
                if i >= total:
                    return None
                page = efts_page((i // EFTS_PAGE) * EFTS_PAGE)
                hits = (page.get("hits") or {}).get("hits") or []
                if i % EFTS_PAGE >= len(hits):
                    return None  # the search ran out of hits early: stop rather than page on
                return self._hit_ref(hits[i % EFTS_PAGE], cik)

        passages: list[dict[str, Any]] = []
        index, skip = state["o"], state["p"]
        fetched = 0
        next_state: dict[str, int] | None = None
        while index < total:
            if len(passages) >= limit or fetched >= MAX_DOCS_PER_SEARCH:
                next_state = {"o": index, "p": skip}
                break
            if document_ids is None and index // EFTS_PAGE - state["o"] // EFTS_PAGE >= MAX_EFTS_PAGES_PER_CALL:
                next_state = {"o": index, "p": 0}
                break
            try:
                item = candidate(index)  # may fetch the next full-text-search page
            except SecUnavailable:
                if not passages:
                    raise
                next_state = {"o": index, "p": skip}
                break
            if item is None:
                break
            ref, score, hint = item
            if ref is None:
                index, skip = index + 1, 0
                continue
            fetched += 1
            try:
                doc = self.load(ref, hint)
            except SecRateLimited:
                raise  # stop calling sec.gov at once; the client gets rate_limited
            except SecUnavailable:
                if not passages:
                    raise
                next_state = {"o": index, "p": skip}  # keep what was found; this document is retried next page
                break
            except Exception as exc:  # unreadable or vanished document: move on
                if document_ids is not None:
                    raise
                logger.info("skipping search hit %s: %s", ref.document_id, exc)
                index, skip = index + 1, 0
                continue
            spans = find_passages(doc.text, query)
            room = limit - len(passages)
            take = spans[skip : skip + room]
            for a, b in take:
                passage = {
                    "document_id": doc.document_id,
                    "text": doc.text[a:b],
                    "language": "en",
                    "source": self._source(doc, a, b),
                }
                if score is not None:
                    passage["score"] = score
                passages.append(passage)
            if skip + len(take) < len(spans):
                skip += len(take)
                next_state = {"o": index, "p": skip}
                break
            index, skip = index + 1, 0
        next_cursor = encode_cursor(next_state["o"], query_fp, p=next_state["p"]) if next_state else None
        return {"passages": passages, "next_cursor": next_cursor}

    def _efts(self, query: str, cik: int | None, start: date | None, end: date | None, page_from: int):
        params: dict[str, str] = {"q": efts_query(query)}
        if cik is not None:
            params["ciks"] = cik10(cik)
        if start or end:
            params["dateRange"] = "custom"
            params["startdt"] = (start or EFTS_FIRST_YEAR).isoformat()
            params["enddt"] = (end or max(start or date.today(), date.today())).isoformat()
        if page_from:
            params["from"] = str(page_from)
        return self.sec.full_text_search(params)

    @staticmethod
    def _hit_ref(hit: dict[str, Any], cik: int | None) -> tuple[DocumentRef | None, float | None, FilingRow | None]:
        source = hit.get("_source") or {}
        raw_id = str(hit.get("_id") or "")
        accession_part, _, filename = raw_id.partition(":")
        accession = normalize_accession(source.get("adsh") or accession_part)
        if not accession or not filename or not filename.lower().endswith(TEXT_EXTENSIONS):
            return None, None, None
        ciks = [int(c) for c in source.get("ciks") or [] if str(c).isdigit()]
        owner = cik if cik is not None and cik in ciks else (ciks[0] if ciks else None)
        if not owner:
            return None, None, None
        score = hit.get("_score")
        form = str(source.get("form") or "")
        hint = FilingRow(
            cik=owner,
            accession=accession,
            form=form,
            filing_date=str(source.get("file_date") or ""),
            report_date=source.get("period_ending") or None,
            primary_document=filename if source.get("file_type") == form else None,
            description=source.get("file_description") or None,
            items=",".join(source.get("items") or []) or None,
        )
        return DocumentRef(owner, accession, filename), (float(score) if score is not None else None), hint


__all__ = ["Documents", "document_id", "find_passages", "section_spans"]
