# Security and privacy

## What the server does with your queries

Capinaut EDGAR runs on your own machine.

- **Where queries go.** Your tool calls are answered from SEC's public endpoints on `sec.gov` (`www.sec.gov`, `data.sec.gov`, `efts.sec.gov`). Nothing is sent to Capinaut or to any other third party, and the server has no telemetry.
- **What sec.gov sees.** sec.gov receives the requests needed to answer a call: the company's CIK, your full-text search terms, and the documents you open. It also receives the identity you set in `CAPINAUT_EDGAR_IDENTITY`, as the User-Agent. SEC requires that identity. See SEC's [privacy and dissemination policy](https://www.sec.gov/about/privacy-information).
- **What is logged.** Each tool call writes one line to the process's stderr: the tool name, the outcome and the duration. Arguments aren't logged. Nothing is written to a log file.
- **What is stored.** Responses from sec.gov are cached in memory and in your cache directory (`CAPINAUT_EDGAR_CACHE_DIR`). The cache holds public SEC data, not your queries, although the cached URLs reveal which companies and searches you looked at. Delete the directory to clear it.

This meets the protocol's privacy baseline: queries are used only to serve you, and are never sold, shared or used for training.

## Network exposure

- `serve --http` binds to `127.0.0.1` by default and checks the `Host` and `Origin` headers, which protects against DNS rebinding. A web page you visit therefore can't call the server through your browser.
- The server has no authentication, because it is meant for one user on one machine. If you bind it to another address with `--host`, anyone who can reach the port can use it, together with your SEC identity and your share of SEC's rate limit. Don't expose it to a network you don't trust.
- Every tool is read-only, and the server writes nothing except its cache.

## Reporting a vulnerability

Email **hello@capinaut.com** with a description and, if you can, steps to reproduce. Please don't open a public issue for a vulnerability. We will acknowledge your report within a few working days.
