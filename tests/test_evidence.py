from __future__ import annotations

import _isolate  # noqa: F401
import unittest
from unittest.mock import patch

from viajante import evidence, mcp_handlers
from viajante.control import SearchCancelled

URL = "https://www.google.com/travel/flights?hl=en&curr=USD&booking_token=abc"
FLIGHTS = {
    "currency": "USD",
    "queries": [
        {
            "status": "ok",
            "query": {"origin": "JFK", "destination": "LHR", "departure_date": "2026-10-27"},
            "offers": [
                {"airline": "Icelandair", "price": 291.0, "google_flights_url": URL},
                {"airline": "British Airways", "price": 295.0},
            ],
        },
        {"status": "error", "query": {"origin": "JFK"}, "error": {"code": "blocked"}},
    ],
}


class VerifyAnswerTests(unittest.TestCase):
    def setUp(self) -> None:
        evidence.clear()

    def test_nothing_is_owned_before_a_search(self) -> None:
        result = evidence.verify_answer("JFK-LHR is 291 USD")
        self.assertFalse(result["ok"])
        self.assertEqual(result["searches"], 0)

    def test_dollar_and_yen_glyphs_name_their_currencies(self) -> None:
        evidence.record(FLIGHTS)
        yen = evidence.verify_answer("¥295")
        self.assertFalse(yen["ok"])
        self.assertIn({"kind": "amount", "text": "¥295"}, yen["unowned"])
        evidence.clear()
        evidence.record({"currency": "JPY", "queries": [{"offers": [{"price": 295.0}]}]})
        self.assertTrue(evidence.verify_answer("¥295")["ok"])
        dollars = evidence.verify_answer("$295")
        self.assertFalse(dollars["ok"])
        self.assertIn({"kind": "amount", "text": "$295"}, dollars["unowned"])
        self.assertIn({"kind": "currency", "text": "$295"}, dollars["unowned"])

    def test_owned_claims_pass_and_rounding_is_tolerated(self) -> None:
        evidence.record(FLIGHTS)
        result = evidence.verify_answer(
            f"JFK to LHR on 2026-10-27: USD 291 on Icelandair, or ~$295. Book: {URL}."
        )
        self.assertEqual(result["unowned"], [])
        self.assertTrue(result["ok"])

    def test_invented_amount_currency_airport_date_and_link_are_flagged(self) -> None:
        evidence.record(FLIGHTS)
        result = evidence.verify_answer(
            "LGW on 2026-11-02 is 120 GBP, total 586 USD: https://example.com/deal"
        )
        kinds = {(row["kind"], row["text"]) for row in result["unowned"]}
        self.assertEqual(
            kinds,
            {
                ("url", "https://example.com/deal"),
                ("date", "2026-11-02"),
                ("amount", "120 GBP"),
                ("currency", "120 GBP"),
                ("amount", "586 USD"),
                ("airport", "LGW"),
            },
        )
        self.assertFalse(result["ok"])

    def test_a_zero_amount_owns_only_zero(self) -> None:
        offer = {"airline": "Icelandair", "price": 291.0, "baggage_buffer": 0}
        evidence.record({**FLIGHTS, "queries": [{"status": "ok", "offers": [offer]}]})
        self.assertEqual(
            evidence.verify_answer("from 1 USD")["unowned"],
            [{"kind": "amount", "text": "1 USD"}],
        )
        self.assertTrue(evidence.verify_answer("bag buffer 0 USD")["ok"])

    def test_a_price_per_km_owns_only_its_own_amount(self) -> None:
        evidence.record({"currency": "USD", "queries": [{"offers": [{"price_per_km": 0.0486}]}]})
        self.assertTrue(evidence.owns_amounts([0.05], "USD"))
        self.assertFalse(evidence.owns_amounts([0.9], "USD"))

    def test_recommendation_scores_are_not_amounts(self) -> None:
        pick = {
            "score": 88.6,
            "breakdown": {"price": 0.227, "duration": 0.0, "stops": 0.0},
            "offer": {"price": 291.0},
        }
        recommendation = {"weights": {"price": 0.5}, "shortlist": [pick]}
        evidence.record({**FLIGHTS, "queries": [{"recommendation": recommendation}]})
        self.assertEqual(
            evidence.verify_answer("1 USD, then 291 USD")["unowned"],
            [{"kind": "amount", "text": "1 USD"}],
        )


class SnapshotTests(unittest.TestCase):
    def setUp(self) -> None:
        evidence.clear()
        mcp_handlers._CACHE.clear()
        self.addCleanup(evidence.clear)
        self.addCleanup(mcp_handlers._CACHE.clear)

    def test_replays_share_indexes_but_never_caller_mutations(self) -> None:
        @mcp_handlers._cached
        def search():
            offer = {"price": 291, "evidence": {"evidence_id": "id", "currency": "USD"}}
            return mcp_handlers._owned({"currency": "USD", "offers": [offer]})

        original = search()
        original["offers"][0]["price"] = 901
        self.assertTrue(evidence.verify_answer("USD 291")["ok"])
        self.assertIsNotNone(evidence.find_offer("id", 291, "USD"))
        with patch.object(evidence, "_Owned", side_effect=AssertionError("rescanned")):
            replay = search()
            self.assertEqual(replay["offers"][0]["price"], 291)
            replay["offers"][0]["evidence"]["currency"] = "EUR"
            found = evidence.find_offer("id", 291, "USD")
            found["evidence"]["currency"] = "GBP"
            self.assertEqual(search()["offers"][0]["evidence"]["currency"], "USD")
            self.assertIsNone(evidence.find_offer("id", 291, "EUR"))
            self.assertIsNone(evidence.find_offer("id", 901, "USD"))
            self.assertIsNotNone(evidence.find_offer("id", 291, "USD"))
            self.assertFalse(evidence.verify_answer("USD 901")["ok"])
            self.assertEqual(evidence.verify_answer("USD 291")["searches"], 3)
        for _ in range(evidence.LEDGER_SIZE):
            evidence.record({"currency": "EUR", "price": 900})
        self.assertIsNone(evidence.find_offer("id", 291, "USD"))
        self.assertFalse(evidence.verify_answer("USD 291")["ok"])
        self.assertTrue(search()["cached"])
        self.assertTrue(evidence.verify_answer("USD 291")["ok"])

    def test_cancelled_replay_at_capacity_preserves_every_original_slot(self) -> None:
        evidence.record({"currency": "USD", "price": 291})
        same = evidence.Snapshot(
            {"price": 410, "currency": "EUR"}, {"sel_one": ("hotel", "original", 0, 0)}
        )
        for _ in range(evidence.LEDGER_SIZE - 1):
            evidence.record_snapshot(same)

        def stop():
            raise SearchCancelled()

        with self.assertRaises(SearchCancelled):
            evidence.record_snapshot(same, cancelled=stop)
        checked = evidence.verify_answer("USD 291 and EUR 410")
        self.assertTrue(checked["ok"])
        self.assertEqual(checked["searches"], evidence.LEDGER_SIZE)
        self.assertEqual(evidence.selected_reference("sel_one", "hotel"), ("original", 0, 0))

    def test_offer_index_checks_each_currency_and_keeps_first_match(self) -> None:
        proof = {"evidence_id": "id", "currency": "EUR"}
        rows = [
            {"price": 70, "evidence": proof, "currency": currency, "row": i}
            for i, currency in enumerate(("USD", "eur", "EUR"))
        ]
        evidence.record({"offers": rows})
        self.assertEqual(evidence.find_offer("id", 70, "EUR")["row"], 1)
        self.assertEqual(evidence.find_offer("id", 70, "USD")["row"], 0)
        self.assertIsNone(evidence.find_offer("id", 71, "EUR"))


if __name__ == "__main__":
    unittest.main()
