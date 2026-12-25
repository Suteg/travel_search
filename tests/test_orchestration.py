from __future__ import annotations

import _isolate  # noqa: F401
import unittest
from random import Random

from viajante.control import SearchCancelled, SearchDeadline
from viajante.models import SearchError, SearchErrorCode
from viajante.orchestration import (
    BACKOFF_BASE_SECONDS,
    BACKOFF_JITTER_SECONDS,
    BROWSER_UNAVAILABLE_MARKERS,
    MAX_ATTEMPTS,
    NON_RETRIABLE_CODES,
    REQUEST_DELAY_SECONDS,
    REQUEST_JITTER_SECONDS,
    SWEEP_DELAY_SECONDS,
    SWEEP_JITTER_SECONDS,
    classify_failure,
    inter_query_delay_seconds,
    retry_backoff_seconds,
    run_attempts,
    sweep_inter_query_delay_seconds,
)
from viajante.runtime import package_version


class ClassifyFailureTests(unittest.TestCase):
    def test_browser_unavailable_markers(self) -> None:
        for marker in BROWSER_UNAVAILABLE_MARKERS:
            with self.subTest(marker=marker):
                error = classify_failure(RuntimeError(marker))
                self.assertEqual(error.code, SearchErrorCode.BROWSER_UNAVAILABLE)
                self.assertIn(
                    "uvx --from 'viajante[mcp,browser]=="
                    f"{package_version()}' playwright install chromium",
                    error.message,
                )
                self.assertNotIn("<version>", error.message)
                self.assertIn("viajante[browser]", error.message)
                self.assertNotIn("Sweep does not need a browser", error.message)

    def test_hotels_do_not_treat_empty_pages_as_no_results_by_default(self) -> None:
        error = classify_failure(
            RuntimeError("Booking results page has no recognized result state"),
        )
        self.assertEqual(error.code, SearchErrorCode.FETCH_FAILED)
        self.assertIn("RuntimeError", error.message)
        self.assertIn("no recognized result state", error.message)

    def test_fetch_failed_keeps_exception_type_and_message(self) -> None:
        error = classify_failure(
            RuntimeError("temporary upstream failure"),
        )
        self.assertEqual(error.code, SearchErrorCode.FETCH_FAILED)
        self.assertEqual(error.message, "RuntimeError: temporary upstream failure")

    def test_fetch_failed_message_is_capped(self) -> None:
        blob = "x" * 20_000
        error = classify_failure(RuntimeError(blob))
        self.assertEqual(error.code, SearchErrorCode.FETCH_FAILED)
        self.assertLessEqual(len(error.message), 500)
        self.assertTrue(error.message.endswith("..."))
        self.assertTrue(error.message.startswith("RuntimeError: "))

    def test_non_retriable_codes_cover_terminal_failures(self) -> None:
        self.assertEqual(
            NON_RETRIABLE_CODES,
            frozenset(
                {
                    SearchErrorCode.NO_RESULTS,
                    SearchErrorCode.REJECTED,
                    SearchErrorCode.BLOCKED,
                    SearchErrorCode.MARKUP_DRIFT,
                    SearchErrorCode.BROWSER_UNAVAILABLE,
                    SearchErrorCode.SESSION_EXPIRED,
                    SearchErrorCode.DEADLINE,
                }
            ),
        )


class PacingHelperTests(unittest.TestCase):
    def test_retry_backoff_matches_existing_formula(self) -> None:
        self.assertEqual(MAX_ATTEMPTS, 3)
        expected = [
            BACKOFF_BASE_SECONDS * (2**attempt) + Random(7).uniform(0, BACKOFF_JITTER_SECONDS)
            for attempt in range(MAX_ATTEMPTS - 1)
        ]
        actual = [retry_backoff_seconds(attempt, Random(7)) for attempt in range(MAX_ATTEMPTS - 1)]
        self.assertEqual(actual, expected)

    def test_inter_query_delay_matches_existing_formula(self) -> None:
        expected = REQUEST_DELAY_SECONDS + Random(11).uniform(0, REQUEST_JITTER_SECONDS)
        self.assertEqual(inter_query_delay_seconds(Random(11)), expected)

    def test_sweep_delay_is_zero(self) -> None:
        self.assertEqual(SWEEP_DELAY_SECONDS, 0.0)
        self.assertEqual(SWEEP_JITTER_SECONDS, 0.0)
        self.assertEqual(sweep_inter_query_delay_seconds(Random(11)), 0.0)


class RunAttemptsTests(unittest.TestCase):
    def test_deadline_is_not_retried_and_cancellation_passes_through(self) -> None:
        calls = 0

        def attempt():
            nonlocal calls
            calls += 1
            raise SearchDeadline("cut")

        def classify(_exc):
            return SearchError(code=SearchErrorCode.FETCH_FAILED, message="cut")

        value, failure = run_attempts(
            attempt,
            classify=classify,
            give_up=lambda _exc, _failure: False,
            backoff=lambda _index: 0,
            sleep=lambda _delay: None,
        )
        self.assertIsNone(value)
        self.assertEqual(calls, 1)
        self.assertIsNotNone(failure)
        assert failure is not None
        self.assertEqual(failure.code, SearchErrorCode.FETCH_FAILED)

        def cancel():
            raise SearchCancelled()

        with self.assertRaises(SearchCancelled):
            run_attempts(
                cancel,
                classify=classify,
                give_up=lambda _exc, _failure: False,
                backoff=lambda _index: 0,
                sleep=lambda _delay: None,
            )


if __name__ == "__main__":
    unittest.main()
