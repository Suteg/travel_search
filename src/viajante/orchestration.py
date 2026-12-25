"""Shared pacing, backoff, and failure classification for both providers."""

from __future__ import annotations

from typing import Callable, Optional, Tuple, TypeVar

from viajante.control import SearchDeadline, note_cut
from viajante.models import SearchError, SearchErrorCode
from viajante.runtime import package_version

T = TypeVar("T")

REQUEST_DELAY_SECONDS = 4.5
REQUEST_JITTER_SECONDS = 1.5
# HTTP sweep is not a visible browser scrape; do not inherit the 4.5s pace.
SWEEP_DELAY_SECONDS = 0.0
SWEEP_JITTER_SECONDS = 0.0
MAX_ATTEMPTS = 3
BACKOFF_BASE_SECONDS = 8.0
BACKOFF_JITTER_SECONDS = 3.0

BROWSER_UNAVAILABLE_MARKERS = (
    "executable doesn't exist",
    "playwright install",
    "browsertype.launch",
    "no module named 'playwright'",
)

NON_RETRIABLE_CODES = frozenset(
    {
        SearchErrorCode.NO_RESULTS,
        SearchErrorCode.REJECTED,
        SearchErrorCode.BLOCKED,
        SearchErrorCode.MARKUP_DRIFT,
        SearchErrorCode.BROWSER_UNAVAILABLE,
        SearchErrorCode.SESSION_EXPIRED,
        SearchErrorCode.DEADLINE,
    }
)

ERROR_MESSAGE_MAX_CHARS = 500
BROWSER_INSTALL_HINT = (
    "Chromium is not available to Playwright. "
    f"uvx --from 'viajante[mcp,browser]=={package_version()}' playwright install chromium. "
    "Detail is optional: pip install 'viajante[browser]' && playwright install chromium."
)


def _clip_error_message(text: str) -> str:
    if len(text) <= ERROR_MESSAGE_MAX_CHARS:
        return text
    return text[: ERROR_MESSAGE_MAX_CHARS - 3] + "..."


def _is_timeout(exc: BaseException) -> bool:
    # Playwright and curl_cffi timeouts do not subclass the builtin TimeoutError.
    return (
        isinstance(exc, TimeoutError)
        or getattr(exc, "timeout", False) is True
        or "timeout" in type(exc).__name__.casefold()
    )


TIMEOUT_MESSAGE = "The request timed out. Wait a minute and retry this one search."
CONNECT_MESSAGE = "Could not reach the provider. Wait a minute and retry this one search."
_CONNECT_TOKENS = ("connecterror", "connectionerror", "connectionreset", "connecttimeout")


def _is_connect(exc: BaseException) -> bool:
    blob = f"{type(exc).__name__} {exc}".casefold()
    return any(token in blob for token in _CONNECT_TOKENS)


def classify_failure(exc: BaseException) -> SearchError:
    if isinstance(exc, SearchDeadline):
        note_cut()
        return SearchError(code=SearchErrorCode.DEADLINE, message=str(exc), timeout=True)
    text = f"{type(exc).__name__}: {exc}".strip()
    lowered = text.casefold()
    if any(marker in lowered for marker in BROWSER_UNAVAILABLE_MARKERS):
        return SearchError(
            code=SearchErrorCode.BROWSER_UNAVAILABLE,
            message=BROWSER_INSTALL_HINT,
        )
    if _is_timeout(exc):
        return SearchError(
            code=SearchErrorCode.FETCH_FAILED,
            message=TIMEOUT_MESSAGE,
            timeout=True,
        )
    if _is_connect(exc):
        return SearchError(code=SearchErrorCode.FETCH_FAILED, message=CONNECT_MESSAGE)
    return SearchError(
        code=SearchErrorCode.FETCH_FAILED,
        message=_clip_error_message(text),
        timeout=False,
    )


def should_retry(failure: SearchError, *, transport: bool = False) -> bool:
    """Whether another attempt can change the answer.

    A provider-settled code (no results, rejected, blocked, markup drift, no browser,
    deadline) is final. A transport failure that never produced an HTTP response is
    final for the sweep loops too: the caller passes ``transport`` for that case.
    """
    return failure.code not in NON_RETRIABLE_CODES and not transport


def retry_backoff_seconds(attempt: int, random_gen) -> float:
    return BACKOFF_BASE_SECONDS * (2**attempt) + random_gen.uniform(0, BACKOFF_JITTER_SECONDS)


def inter_query_delay_seconds(random_gen) -> float:
    return REQUEST_DELAY_SECONDS + random_gen.uniform(0, REQUEST_JITTER_SECONDS)


def sweep_inter_query_delay_seconds(random_gen) -> float:
    return SWEEP_DELAY_SECONDS + random_gen.uniform(0, SWEEP_JITTER_SECONDS)


def _ignore_failure(_failure: SearchError) -> None:
    return None


def run_attempts(
    attempt: Callable[[], T],
    *,
    classify: Callable[[BaseException], SearchError],
    give_up: Callable[[BaseException, SearchError], bool],
    backoff: Callable[[int], float],
    sleep: Callable[[float], None],
    on_failure: Callable[[SearchError], None] = _ignore_failure,
    start_attempt: int = 0,
) -> Tuple[Optional[T], Optional[SearchError]]:
    """Run ``attempt`` until it succeeds, a failure is final, or the attempts run out.

    Returns ``(value, None)`` on success and ``(None, failure)`` otherwise. ``on_failure`` sees
    every failure before the give-up decision, so a provider session reset happens there. A
    wait comes only between two attempts that both run.
    """
    failure: Optional[SearchError] = None
    for index in range(start_attempt, MAX_ATTEMPTS):
        try:
            return attempt(), None
        except Exception as exc:
            failure = classify(exc)
            on_failure(failure)
            if isinstance(exc, SearchDeadline) or give_up(exc, failure):
                break
            if index + 1 < MAX_ATTEMPTS:
                delay = backoff(index)
                if delay > 0:
                    sleep(delay)
    return None, failure
