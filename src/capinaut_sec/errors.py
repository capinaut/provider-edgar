"""Typed errors matching the protocol's error codes (SPEC §6)."""

from __future__ import annotations

from typing import Any, Literal

ErrorCode = Literal[
    "not_entitled", "not_found", "unsupported_capability", "rate_limited", "invalid_argument", "internal"
]


class ProviderError(Exception):
    """An error a caller can act on. The MCP layer turns it into a typed error result."""

    def __init__(self, code: ErrorCode, message: str, **extra: Any) -> None:
        super().__init__(message)
        self.code = code
        self.message = message
        self.extra = {key: value for key, value in extra.items() if value is not None}

    def to_protocol(self) -> dict[str, Any]:
        return {"error": {"code": self.code, "message": self.message, **self.extra}}


def not_found(message: str) -> ProviderError:
    return ProviderError("not_found", message)


def invalid_argument(message: str) -> ProviderError:
    return ProviderError("invalid_argument", message)
