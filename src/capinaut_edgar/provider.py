"""describe_provider, and the service object that wires the data layer together."""

from __future__ import annotations

from typing import Any

from . import __version__
from .documents import Documents
from .facts import Facts
from .filings import Filings
from .identifiers import EXCHANGE_MICS
from .issuers import Issuers
from .paging import MAX_PAGE_SIZE, MAX_READ_CHARS
from .provenance import PROVIDER_ID, PROVIDER_NAME
from .sec import SecClient

PROTOCOL_VERSION = "0.1.0"
REGION_ID = "us"


def describe_provider() -> dict[str, Any]:
    return {
        "protocol_version": PROTOCOL_VERSION,
        "provider": {
            "id": PROVIDER_ID,
            "name": PROVIDER_NAME,
            "url": "https://github.com/capinaut/provider-edgar",
            "contact": "hello@capinaut.com",
            "version": __version__,
        },
        "regions": [
            {
                "id": REGION_ID,
                "name": "United States (SEC EDGAR)",
                "exchanges": sorted(set(EXCHANGE_MICS.values())),
                "entitled": True,
            }
        ],
        "capabilities": [],
        "authentication": {"type": "none", "docs_url": "https://github.com/capinaut/provider-edgar#readme"},
        "licence": {
            "summary": "Filings, filing text and XBRL facts from SEC EDGAR: public information that may be copied "
            "and redistributed; cite the SEC as the source. This software is Apache-2.0.",
            "url": "https://www.sec.gov/about/privacy-information#dissemination",
        },
        "privacy": {
            "baseline_accepted": True,
            "logging": "Runs on your own machine. Queries go only to sec.gov (with the identity you configure as "
            "User-Agent, as SEC requires); nothing is sent anywhere else. Nothing is logged beyond this process's "
            "local stderr. Responses from sec.gov are cached in memory and in your local cache directory.",
            "retention_days": 0,
            "url": "https://github.com/capinaut/provider-edgar/blob/main/SECURITY.md",
        },
        "limits": {"max_page_size": MAX_PAGE_SIZE, "max_read_chars": MAX_READ_CHARS},
    }


class EdgarProvider:
    """The eight core tools over one SecClient."""

    def __init__(self, sec: SecClient) -> None:
        self.sec = sec
        self.issuers = Issuers(sec)
        self.filings = Filings(sec, self.issuers)
        self.documents = Documents(sec, self.filings)
        self.facts = Facts(sec, self.issuers, self.filings)

    def describe_provider(self) -> dict[str, Any]:
        return describe_provider()
