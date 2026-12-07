"""URL comparison helpers."""

from __future__ import annotations

from typing import TYPE_CHECKING

if TYPE_CHECKING:
    from urllib.parse import ParseResult

_DEFAULT_PORTS = {"http": 80, "https": 443}


def effective_port(parsed: ParseResult) -> int | None:
    """Return the explicit port or the scheme default port."""
    if parsed.port is not None:
        return parsed.port
    return _DEFAULT_PORTS.get(parsed.scheme.lower())


def same_origin(first: ParseResult, second: ParseResult) -> bool:
    """Compare scheme, host, and effective port for two parsed URLs."""
    first_host = first.hostname.lower() if first.hostname else None
    second_host = second.hostname.lower() if second.hostname else None
    return (
        first.scheme.lower(),
        first_host,
        effective_port(first),
    ) == (
        second.scheme.lower(),
        second_host,
        effective_port(second),
    )
