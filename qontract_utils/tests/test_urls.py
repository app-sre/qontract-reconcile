"""Tests for URL comparison helpers."""

from urllib.parse import urlparse

import pytest
from qontract_utils.urls import effective_port, same_origin


@pytest.mark.parametrize(
    ("first", "second"),
    [
        ("https://gitlab.example.com", "https://gitlab.example.com:443"),
        ("http://localhost", "http://localhost:80"),
        ("https://gitlab.example.com", "https://GITLAB.EXAMPLE.COM"),
        ("HTTPS://gitlab.example.com", "https://gitlab.example.com"),
    ],
)
def test_same_origin_accepts_equivalent_urls(first: str, second: str) -> None:
    assert same_origin(urlparse(first), urlparse(second))


@pytest.mark.parametrize(
    ("first", "second"),
    [
        ("https://gitlab.example.com", "https://gitlab.example.com:8443"),
        ("https://gitlab.example.com", "https://gitlab.other.example"),
        ("http://localhost", "https://localhost"),
    ],
)
def test_same_origin_rejects_different_urls(first: str, second: str) -> None:
    assert not same_origin(urlparse(first), urlparse(second))


def test_effective_port_uses_scheme_default() -> None:
    assert effective_port(urlparse("https://gitlab.example.com")) == 443
    assert effective_port(urlparse("http://localhost")) == 80


def test_effective_port_rejects_invalid_port() -> None:
    with pytest.raises(ValueError, match="Port could not be cast"):
        effective_port(urlparse("https://gitlab.example.com:bad"))
