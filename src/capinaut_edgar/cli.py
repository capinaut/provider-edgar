"""``capinaut-edgar serve --http [--host 127.0.0.1 --port 8765]`` or ``capinaut-edgar serve --stdio``."""

from __future__ import annotations

import argparse
import logging
import sys

from . import __version__
from .config import IDENTITY_ENV, ConfigError, load_settings, prepare_edgartools


def make_provider():
    """Build the provider from the environment. Fails with a clear message without an identity."""
    settings = load_settings()
    prepare_edgartools(settings)  # before anything imports edgar
    from .provider import EdgarProvider
    from .sec import EdgarFetcher, ReplayFetcher, SecClient

    fetcher = ReplayFetcher(settings.replay_dir) if settings.replay_dir else EdgarFetcher()
    return EdgarProvider(SecClient(fetcher)), settings


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(
        prog="capinaut-edgar",
        description="Capinaut EDGAR: US SEC EDGAR data as a Capinaut Data Provider (MCP server). "
        f'Requires {IDENTITY_ENV}="Your Name you@example.com" (SEC asks every client to identify itself).',
    )
    parser.add_argument("--version", action="version", version=f"capinaut-edgar {__version__}")
    sub = parser.add_subparsers(dest="command", required=True)
    serve = sub.add_parser("serve", help="run the MCP server")
    mode = serve.add_mutually_exclusive_group(required=True)
    mode.add_argument("--http", action="store_true", help="stateless Streamable HTTP at http://HOST:PORT/mcp")
    mode.add_argument("--stdio", action="store_true", help="MCP over stdin/stdout")
    serve.add_argument("--host", default="127.0.0.1", help="HTTP bind address (default 127.0.0.1)")
    serve.add_argument("--port", type=int, default=8765, help="HTTP port (default 8765)")
    serve.add_argument("--log-level", default="info", choices=["debug", "info", "warning", "error"])
    args = parser.parse_args(argv)

    logging.basicConfig(
        stream=sys.stderr, level=args.log_level.upper(), format="%(asctime)s %(levelname)s %(name)s %(message)s"
    )
    for noisy in ("mcp.server.streamable_http", "mcp.server.streamable_http_manager", "httpx", "httpx2", "edgar"):
        logging.getLogger(noisy).setLevel(logging.WARNING)
    try:
        provider, settings = make_provider()
    except ConfigError as exc:
        print(str(exc), file=sys.stderr)
        return 2

    log = logging.getLogger("capinaut_edgar")
    if settings.replay_dir:
        log.warning(
            "replay mode: answering from recorded responses in %s; no request goes to sec.gov", settings.replay_dir
        )
    else:
        log.info(
            "SEC identity (User-Agent): %s; at most %d requests/second; cache %s",
            settings.identity,
            settings.max_rps,
            settings.cache_dir,
        )

    if args.stdio:
        import anyio

        from .app import run_stdio

        anyio.run(run_stdio, provider)
        return 0

    import uvicorn

    from .app import create_app

    if args.host not in ("127.0.0.1", "localhost", "::1"):
        log.warning("listening on %s: anyone who can reach this port can use your SEC identity and quota", args.host)
    log.info("serving MCP at http://%s:%d/mcp", args.host, args.port)
    uvicorn.run(
        create_app(provider, host=args.host), host=args.host, port=args.port, log_level=args.log_level, access_log=False
    )
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
