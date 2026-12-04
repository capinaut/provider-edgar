"""Identifiers: issuer ids (CIKs), listing ids (MIC:ticker), document ids, exchange MICs.

- ``issuer_id``: the zero-padded 10-digit CIK, e.g. ``0000320193``.
- ``listing_id``: ``<MIC>:<ticker>``, e.g. ``XNAS:AAPL``.
- ``document_id``: ``<CIK>/<accession number>/<file name>``, e.g.
  ``0000320193/0000320193-26-000026/aapl-20260926.htm``: the filing's accession number
  plus the document inside it. The CIK is part of the id because EDGAR files a filing
  under each party's CIK, and the accession number's prefix is the *filer's* CIK, which
  for agent-filed documents is not the issuer's, so an accession number alone does not
  locate the file. ``<CIK>/<accession>`` (no file name) names the filing's primary
  document.
"""

from __future__ import annotations

import re
from dataclasses import dataclass

from .errors import not_found

# SEC's company_tickers_exchange.json and submissions use these exchange names.
# ISO 10383 MICs (operating MICs). OTC securities: OTC Markets Group's OTCM.
EXCHANGE_MICS: dict[str, str] = {
    "NYSE": "XNYS",
    "NASDAQ": "XNAS",
    "NYSE AMERICAN": "XASE",
    "NYSE MKT": "XASE",
    "NYSE ARCA": "ARCX",
    "CBOE": "BATS",
    "CBOE BZX": "BATS",
    "BATS": "BATS",
    "OTC": "OTCM",
    "TXSE": "TXSE",
}

ACCESSION = re.compile(r"^\d{10}-\d{2}-\d{6}$")
_ACCESSION_LOOSE = re.compile(r"^(\d{10})-?(\d{2})-?(\d{6})$")
_CIK = re.compile(r"^(?:CIK)?0*(\d{1,10})$", re.IGNORECASE)
_FILENAME = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._/-]{0,200}$")


def mic_for_exchange(exchange: str | None) -> str | None:
    if not exchange:
        return None
    return EXCHANGE_MICS.get(exchange.strip().upper())


def parse_cik(value: str | int | None) -> int | None:
    if value is None:
        return None
    match = _CIK.match(str(value).strip())
    if not match:
        return None
    cik = int(match.group(1))
    return cik if cik > 0 else None


def issuer_id(cik: int | str) -> str:
    return f"{int(cik):010d}"


def require_issuer(value: str) -> int:
    cik = parse_cik(value)
    if cik is None:
        raise not_found(f"No issuer with id {value!r}. Issuer ids are 10-digit SEC CIKs, e.g. 0000320193.")
    return cik


def listing_id(mic: str, ticker: str) -> str:
    return f"{mic}:{ticker}"


def normalize_accession(value: str) -> str | None:
    match = _ACCESSION_LOOSE.match(value.strip())
    return "-".join(match.groups()) if match else None


@dataclass(frozen=True)
class DocumentRef:
    cik: int
    accession: str
    filename: str | None = None

    @property
    def document_id(self) -> str:
        base = f"{issuer_id(self.cik)}/{self.accession}"
        return f"{base}/{self.filename}" if self.filename else base


def document_id(cik: int | str, accession: str, filename: str | None) -> str:
    return DocumentRef(int(cik), accession, filename or None).document_id


def parse_document_id(value: str) -> DocumentRef:
    """Parse ``CIK/accession[/file]``; also accepts a bare accession number or ``accession:file``
    (the accession's filer-CIK prefix is then assumed to be the issuer's)."""
    raw = value.strip()
    problem = not_found(
        f"No document with id {value!r}. Document ids look like "
        "0000320193/0000320193-26-000026/aapl-20260926.htm (CIK/accession number/file)."
    )
    parts = raw.split("/", 2)
    if len(parts) >= 2:
        cik = parse_cik(parts[0])
        accession = normalize_accession(parts[1])
        filename = parts[2] if len(parts) == 3 else None
    else:
        head, _, filename = raw.partition(":")
        accession = normalize_accession(head)
        cik = (int(accession[:10]) or None) if accession else None
        filename = filename or None
    if cik is None or accession is None:
        raise problem
    if filename is not None and (not _FILENAME.match(filename) or ".." in filename):
        raise problem
    return DocumentRef(cik, accession, filename)
