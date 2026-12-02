"""Tests for the default retry predicate used by API clients.

A dead third-party credential (401) must not be retried: the retry budget is
wasted on an error that cannot succeed, and in qontract-api that budget is the
difference between one failed request and an unresponsive service.
"""

from dataclasses import dataclass
from typing import Any

import pytest

# ruff: file-ignore[unused-function-argument]
from qontract_utils.hooks import (
    DEFAULT_RETRY_CONFIG,
    Hooks,
    http_status_code,
    invoke_with_hooks,
    is_retryable_error,
)


@dataclass
class _Response:
    status_code: int


class _ResponseStatusError(Exception):
    """Mimics httpx/httpx2/clientele/pagerduty errors: status on .response."""

    def __init__(self, status_code: int) -> None:
        super().__init__(f"HTTP {status_code}")
        self.response = _Response(status_code)


class _ExceptionStatusError(Exception):
    """Mimics clients that expose the status code directly."""

    def __init__(self, status_code: int) -> None:
        super().__init__(f"HTTP {status_code}")
        self.status_code = status_code


def test_http_status_code_from_response() -> None:
    assert http_status_code(_ResponseStatusError(401)) == 401


def test_http_status_code_from_exception_attribute() -> None:
    assert http_status_code(_ExceptionStatusError(503)) == 503


def test_http_status_code_none_without_http_status() -> None:
    assert http_status_code(ConnectionError("boom")) is None


@pytest.mark.parametrize(
    ("status_code", "expected"),
    [
        # Permanent: a valid-looking retry will not fix a bad credential or a
        # missing resource.
        (400, False),
        (401, False),
        (403, False),
        (404, False),
        (409, False),
        # Explicitly transient.
        (408, True),
        (429, True),
        # Server side.
        (500, True),
        (502, True),
        (503, True),
    ],
)
def test_is_retryable_error_by_status_code(status_code: int, *, expected: bool) -> None:
    assert is_retryable_error(_ResponseStatusError(status_code)) is expected


def test_is_retryable_error_for_non_http_errors() -> None:
    """Connection errors and timeouts keep their previous retry behaviour."""
    assert is_retryable_error(ConnectionError("connection reset")) is True
    assert is_retryable_error(TimeoutError()) is True


def test_default_retry_config_uses_the_predicate() -> None:
    assert DEFAULT_RETRY_CONFIG.on is is_retryable_error


def test_default_retry_config_does_not_retry_unauthorized(
    enable_retry: None,
) -> None:
    """A 401 must fail on the first attempt, not burn the retry budget."""
    calls = {"count": 0}

    class TestApi:
        def __init__(self) -> None:
            self._hooks = Hooks(retry_config=DEFAULT_RETRY_CONFIG)

        @invoke_with_hooks()
        def do_work(self) -> Any:
            calls["count"] += 1
            raise _ResponseStatusError(401)

    with pytest.raises(_ResponseStatusError):
        TestApi().do_work()

    assert calls["count"] == 1


def test_default_retry_config_retries_server_errors(enable_retry: None) -> None:
    """5xx errors are still retried."""
    calls = {"count": 0}

    class TestApi:
        def __init__(self) -> None:
            self._hooks = Hooks(retry_config=DEFAULT_RETRY_CONFIG)

        @invoke_with_hooks()
        def do_work(self) -> str:
            calls["count"] += 1
            if calls["count"] < 2:
                raise _ResponseStatusError(503)
            return "ok"

    assert TestApi().do_work() == "ok"
    assert calls["count"] == 2
