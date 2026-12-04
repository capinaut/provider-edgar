"""Runtime settings, read from the environment.

The SEC asks every automated client to declare who it is in the User-Agent
header (https://www.sec.gov/search-filings/edgar-search-assistance/accessing-edgar-data).
That identity is the *user's*, so the server refuses to start without it.
"""

from __future__ import annotations

import os
import re
import sys
from dataclasses import dataclass
from pathlib import Path

IDENTITY_ENV = "CAPINAUT_SEC_IDENTITY"
CACHE_DIR_ENV = "CAPINAUT_SEC_CACHE_DIR"
MAX_RPS_ENV = "CAPINAUT_SEC_MAX_RPS"
REPLAY_ENV = "CAPINAUT_SEC_REPLAY"

SEC_MAX_RPS = 10
DEFAULT_RPS = 8

IDENTITY_HELP = f"""\
capinaut-sec needs your SEC identity before it can call sec.gov.

The SEC requires every automated client to declare who is making requests, in
the User-Agent header: a name (or company) and a contact email address, for
example "Jane Analyst jane@example.com". SEC blocks clients that don't. See
https://www.sec.gov/search-filings/edgar-search-assistance/accessing-edgar-data

Set it once in your shell or MCP client configuration:

    export {IDENTITY_ENV}="Your Name you@example.com"

The identity is sent only to sec.gov, as the User-Agent of each request.
"""

_EMAIL = re.compile(r"[^@\s]+@[^@\s]+\.[^@\s]+")


class ConfigError(RuntimeError):
    pass


@dataclass(frozen=True)
class Settings:
    identity: str
    cache_dir: Path
    max_rps: int
    replay_dir: Path | None


def validate_identity(raw: str | None) -> str:
    identity = " ".join((raw or "").split())
    if not identity:
        raise ConfigError(IDENTITY_HELP)
    if not identity.isascii():
        raise ConfigError(
            f"{IDENTITY_ENV} must be plain ASCII: SEC receives it as an HTTP header, which can't carry other "
            "characters. Write accented letters without accents.\n\n" + IDENTITY_HELP
        )
    if not _EMAIL.search(identity) or len(identity.split()) < 2:
        raise ConfigError(
            f'{IDENTITY_ENV}="{identity}" does not look like "Name email@example.com".\n\n' + IDENTITY_HELP
        )
    return identity


def default_cache_dir() -> Path:
    if sys.platform == "darwin":
        base = Path.home() / "Library" / "Caches"
    elif sys.platform == "win32":
        base = Path(os.environ.get("LOCALAPPDATA") or Path.home() / "AppData" / "Local")
    else:
        base = Path(os.environ.get("XDG_CACHE_HOME") or Path.home() / ".cache")
    return base / "capinaut-sec"


def load_settings(env: dict[str, str] | None = None) -> Settings:
    env = dict(os.environ if env is None else env)
    replay = (env.get(REPLAY_ENV) or "").strip()
    replay_dir = Path(replay) if replay else None
    if replay_dir is not None and not (replay_dir / "manifest.json").is_file():
        raise ConfigError(f"{REPLAY_ENV}={replay} has no manifest.json of recorded responses.")
    # Replaying recorded responses makes no request to sec.gov, so it needs no identity.
    identity = (
        validate_identity(env.get(IDENTITY_ENV))
        if replay_dir is None
        else (env.get(IDENTITY_ENV) or "Capinaut SEC replay replay@invalid.example")
    )
    try:
        max_rps = int(env.get(MAX_RPS_ENV) or DEFAULT_RPS)
    except ValueError:
        raise ConfigError(f"{MAX_RPS_ENV} must be a whole number between 1 and {SEC_MAX_RPS}.") from None
    if not 1 <= max_rps <= SEC_MAX_RPS:
        raise ConfigError(f"{MAX_RPS_ENV} must be between 1 and {SEC_MAX_RPS} (SEC's fair-access limit).")
    cache_dir = Path(env.get(CACHE_DIR_ENV) or default_cache_dir())
    return Settings(identity=identity, cache_dir=cache_dir, max_rps=max_rps, replay_dir=replay_dir)


def prepare_edgartools(settings: Settings) -> None:
    """Configure EdgarTools through its environment variables. Must run before ``import edgar``.

    EdgarTools builds its shared HTTP client (rate limiter + on-disk cache) at import time,
    and asks for an identity on stdin when none is set; both are settled here first.
    """
    os.environ["EDGAR_IDENTITY"] = settings.identity
    os.environ["EDGAR_LOCAL_DATA_DIR"] = str(settings.cache_dir / "edgartools")
    os.environ["EDGAR_RATE_LIMIT_PER_SEC"] = str(settings.max_rps)
