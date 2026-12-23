"""Choose from the public catalogue and use only what an MCP client receives."""

import _isolate  # noqa: F401
import asyncio
import json
import re
import unittest
from datetime import date, timedelta
from unittest.mock import patch

from test_mcp_compat import NEEDS_SDK, _error_body, _session_call, _StateDir
from test_recheck import OUTBOUND, _previous
from viajante import evidence, mcp_handlers, mcp_server
from viajante.mcp_guide import GUIDE
from viajante.validate import _SUPPORTED_CONSTRAINTS


def fill(template):
    """Stand in for facts supplied by the traveller and returned by an earlier call."""
    day = date.today() + timedelta(days=40)
    slots = {
        "origin": "JFK",
        "destination": "LHR",
        "city": "London",
        "place": "London",
        "date": str(day),
        "later_date": str(day + timedelta(days=1)),
        "last_date": str(day + timedelta(days=6)),
        "month": day.strftime("%Y-%m"),
        "program": "aeroplan",
        "points": 25000,
        "taxes": 30,
        "amount": 500,
        "km": 3000,
        "feed_url": "https://example.com/deals.xml",
        "currency": "USD",
        "person": "Ana",
        "watch_name": "test",
        "property": "Fixture",
        "offer.selection_id": "sel_test",
        "offer.evidence.evidence_id": "gf_test",
        "first_result_id": "result_first",
        "second_result_id": "result_second",
        "result_id": "result_test",
        "provider_id": 1,
        "draft": "JFK to LHR",
    }
    text = json.dumps(template)
    for name, value in slots.items():
        key = "<" + name + ">"
        text = (
            text.replace(key, value)
            if isinstance(value, str)
            else text.replace(json.dumps(key), str(value))
        )
    if "<" in text:
        raise AssertionError(text)
    return json.loads(text)


@NEEDS_SDK
class ToolChoiceTests(_StateDir):
    def setUp(self):
        super().setUp()
        self.server = mcp_server.build_server()

    def test_one_primary_task_and_valid_templates_for_every_listed_tool(self):
        import jsonschema

        async def exercise(session):
            listing = await session.list_tools()
            tools = {t.name: t for t in listing.tools}
            index = (await session.call_tool("get_guide", {"topic": "choose"})).structured_content[
                "guide"
            ]
            pairs = re.findall(r"^- (\w+) — (.+)$", index, re.M)
            self.assertCountEqual([name for name, _ in pairs], tools.keys())
            self.assertEqual(len(set(intent for _, intent in pairs)), len(tools))
            self.assertLess(len(index.encode()), 2500)
            validators = {
                name: jsonschema.Draft202012Validator(t.input_schema) for name, t in tools.items()
            }
            overlaps = []
            examples = 0
            for name, intent in pairs:
                with self.subTest(tool=name):
                    tool = tools[name]
                    self.assertTrue(tool.description.startswith(intent))
                    self.assertLess(len(tool.description), 600)
                    schema = tool.input_schema
                    jsonschema.Draft202012Validator.check_schema(schema)
                    self.assertIs(schema["additionalProperties"], False)
                    page = await session.call_tool("get_guide", {"topic": name})
                    self.assertFalse(page.is_error)
                    data = page.structured_content
                    self.assertEqual(data["tool"], name)
                    self.assertEqual(data, json.loads(page.content[0].text))
                    self.assertLess(len(page.content[0].text.encode()), 2600)
                    self.assertTrue(data["guide"].startswith(intent))
                    self.assertNotIn(name, data["alternatives"])
                    for dest, description in data["alternatives"].items():
                        self.assertEqual(description, dict(pairs)[dest])
                    for template in (data["argument_template"], *data.get("variants", {}).values()):
                        args = fill(template)
                        validators[name].validate(args)
                        if args:
                            examples += 1
                            overlaps.extend(
                                (name, other)
                                for other, validator in validators.items()
                                if name != other and validator.is_valid(args)
                            )
                    if "filters" in data:
                        self.assertLessEqual(data["filters"].keys(), schema["properties"].keys())
                    if name == "search_flights":
                        self.assertIn("HH:MM", data["filters"]["depart_after"])
            self.assertGreaterEqual(examples, 38)
            # Both calls accept the same saved watch name. Their side effects
            # must be explicit, including in clients showing only input fields.
            self.assertCountEqual(
                overlaps,
                [("watch_price", "get_travel_memory"), ("get_travel_memory", "watch_price")],
            )
            for name, action in (("watch_price", "fresh search"), ("get_travel_memory", "locally")):
                self.assertIn(action, tools[name].input_schema["properties"]["name"]["description"])
            self.assertEqual(
                (await session.call_tool("get_guide", {})).structured_content["guide"], GUIDE
            )
            error = await session.call_tool("get_guide", {"topic": "search_calendar"})
            self.assertTrue(error.is_error)
            self.assertEqual(_error_body(error)["field"], "topic")

        _session_call(self.server, exercise)

    def test_templates_reach_their_handlers_through_sdk_validation(self):
        # Validate SDK types and binding without ever running a provider or writing a watch.
        from viajante.envelope import stamp_local

        async def exercise():
            calls = []

            async def accept(handler, **kwargs):
                calls.append(handler.__name__)
                return [] if handler.__name__ == "lookup_airports_tool" else stamp_local({})

            with (
                patch.object(mcp_server, "run_mcp_tool", accept),
                patch.object(mcp_server, "run_lookup_tool", accept),
            ):
                for tool in await self.server.list_tools():
                    page = (
                        await self.server.call_tool("get_guide", {"topic": tool.name})
                    ).structured_content
                    for example in (page["argument_template"], *page.get("variants", {}).values()):
                        with self.subTest(tool=tool.name, example=example):
                            result = await self.server.call_tool(tool.name, fill(example))
                            self.assertFalse(result.is_error, result.content)
                            if tool.name not in {"get_guide", "get_runtime_info"}:
                                self.assertEqual(calls.pop(), tool.name + "_tool")
            self.assertFalse(calls)

        asyncio.run(exercise())

    def test_search_templates_pass_domain_preparation_and_local_examples_execute(self):
        async def exercise():
            for name in ("search_flights", "search_hotels", "watch_price"):
                page = (
                    await self.server.call_tool("get_guide", {"topic": name})
                ).structured_content
                for template in (page["argument_template"], *page.get("variants", {}).values()):
                    args = fill(template)
                    if name == "watch_price":
                        if "params" not in args:
                            continue
                        args = args["params"]
                    # The cache wrapper consumes these before domain preparation.
                    args.pop("incremental", None)
                    args.pop("since_result", None)
                    handler = (
                        mcp_handlers.search_hotels_tool
                        if name == "search_hotels"
                        else mcp_handlers.search_flights_tool
                    )
                    mcp_handlers.check_search_params(handler, args)
            for name in (
                "lookup_airports",
                "plan_stay_blocks",
                "split_stay_costs",
                "compare_awards",
                "lookup_transfers",
                "price_history",
                "get_travel_memory",
            ):
                page = (
                    await self.server.call_tool("get_guide", {"topic": name})
                ).structured_content
                for template in (page["argument_template"], *page.get("variants", {}).values()):
                    result = await self.server.call_tool(name, fill(template))
                    self.assertFalse(result.is_error, result.content)
            with self.assertRaises(ValueError):
                mcp_handlers.check_search_params(
                    mcp_handlers.search_hotels_tool, {"location": "London"}
                )

        with patch.object(mcp_server, "run_mcp_tool", side_effect=AssertionError) as shop:
            asyncio.run(exercise())
            shop.assert_not_called()

    def test_structured_inputs_and_units_match_their_jobs(self):
        import jsonschema

        schemas = {t.name: t.input_schema for t in asyncio.run(self.server.list_tools())}
        fields = schemas["search_flights"]["properties"]
        self.assertIn("OUT:BACK", fields["routes"]["description"])
        self.assertIn("Hours", fields["max_layover"]["description"])
        self.assertIn("premium-economy", fields["cabin"]["enum"])
        self.assertIn("query_budget", fields["adaptive_days"]["description"])
        self.assertEqual(
            set(schemas["validate_itinerary"]["properties"]["constraints"]["properties"]),
            _SUPPORTED_CONSTRAINTS,
        )
        for name, args in (
            ("search_flights", {"routes": ["X"], "max_stops": 3}),
            ("search_flights", {"routes": ["X"], "query_budget": 32}),
            ("search_flex", {"route": "X", "around": "2099-01-01", "flex": 0}),
            ("search_hotels", {"near": {"lon": 3, "lat": 2}}),
            ("search_hotels", {"stays": [{"name": "stay", "total": 10}]}),
            (
                "split_stay_costs",
                {"currency": "EUR", "roster": {}, "stays": [{"location": "Rome"}]},
            ),
            (
                "search_hotel_rooms",
                {"selection_id": "x", "check_in": "2099-01-01", "check_out": "2099-01-02"},
            ),
            ("combine_flights", {"legs": [{"evidence_id": "a"}, {"evidence_id": "b"}]}),
            ("price_history", {"drop_basis": "forecast"}),
            ("price_history", {"route": "JFK-LHR:2099-01-01"}),
            ("search_split_tickets", {"route": "JFK-LHR"}),
            ("recheck_offer", {"offer": {"program": "test", "points": 1000}}),
            ("validate_itinerary", {"legs": [{"result_id": "result_123"}], "constraints": {}}),
            ("validate_itinerary", {"legs": [], "constraints": {"max_stop": 1}}),
            ("lookup_transfers", {"program": "aa", "points": 10, "balances": [{"balance": 4}]}),
        ):
            with self.subTest(name=name), self.assertRaises(jsonschema.ValidationError):
                jsonschema.validate(args, schemas[name])

    def test_wrong_tool_hints_are_precise_and_never_redispatch(self):
        examples = [
            ("search_flights", "search_dates", {"route": "A-B", "start": "X", "end": "Y"}),
            ("search_dates", "search_flex", {"route": "A-B", "around": "X", "flex": 2}),
            ("search_flex", "search_flights", {"routes": ["A-B:X"], "nearby_days": 2}),
            ("search_flights", "search_explore", {"origin": "A", "month": "X"}),
            ("search_flights", "search_trip", {"routes": ["A-B:X:Y"], "location": "B"}),
            (
                "search_trip",
                "search_hotels",
                {
                    "stays": [{"location": "B", "check_in": "X", "check_out": "Y"}],
                    "currency": "USD",
                },
            ),
            (
                "get_hotel_details",
                "search_hotel_rooms",
                {"hotel_id": 1, "check_in": "X", "check_out": "Y"},
            ),
            ("search_hotel_rooms", "get_hotel_details", {"selection_id": "sel_123"}),
            ("combine_flights", "validate_itinerary", {"legs": [], "constraints": {}}),
            ("validate_itinerary", "verify_answer", {"answer": "draft"}),
            ("watch_price", "price_history", {"min_drop_percent": 10}),
            (
                "plan_stay_blocks",
                "split_stay_costs",
                {"roster": {}, "stays": [], "currency": "USD"},
            ),
            ("compare_awards", "lookup_transfers", {"points": 100, "program": "aeroplan"}),
        ]

        async def exercise():
            for current, expected, args in examples:
                with self.subTest(current=current, expected=expected):
                    result = await self.server.call_tool(current, args)
                    self.assertTrue(result.is_error)
                    error = _error_body(result)
                    self.assertEqual(error["code"], "invalid_parameter")
                    self.assertEqual(error["suggested_tool"], expected)
                    self.assertIn(expected, error["message"])
            for name, args in (
                ("search_flights", {"route": "A-B", "start": "X", "end": "Y", "unknown_filter": 1}),
                ("search_flights", {"route": "A-B", "departure": "X"}),
                ("search_flights", {"route": "A-B", "start": "X", "around": "Y", "flex": 1}),
                ("search_flights", {"routs": []}),
                ("search_flights", {"origin": "A", "start": "X", "month": "Y"}),
                ("search_trip", {"stays": [], "location": "B"}),
                (
                    "get_hotel_details",
                    {"hotel_id": 1, "city": "B", "check_in": "X", "check_out": "Y"},
                ),
                ("get_travel_memory", {"name": "saved", "params": {}}),
            ):
                result = await self.server.call_tool(name, args)
                self.assertTrue(result.is_error)
                self.assertNotIn("suggested_tool", _error_body(result))

        with (
            patch.object(mcp_server, "run_mcp_tool", side_effect=AssertionError) as shop,
            patch.object(mcp_server, "run_lookup_tool", side_effect=AssertionError) as lookup,
        ):
            asyncio.run(exercise())
            shop.assert_not_called()
            lookup.assert_not_called()

    def test_watch_listing_and_help_are_local_while_named_runs_are_busy(self):
        async def exercise():
            with mcp_server._SEARCH_BUSY:
                for tool, args in (
                    ("get_guide", {"topic": "watch_price"}),
                    ("get_travel_memory", {}),
                    ("watch_price", {}),
                ):
                    result = await self.server.call_tool(tool, args)
                    self.assertFalse(result.is_error, result.content)
                run = await self.server.call_tool("watch_price", {"name": "saved"})
                self.assertEqual(_error_body(run)["code"], "search_in_progress")
            missing = await self.server.call_tool("watch_price", {"kind": "hotel", "params": {}})
            self.assertEqual(_error_body(missing)["field"], "name")

        asyncio.run(exercise())


class CompactSelectionTests(unittest.TestCase):
    def setUp(self):
        evidence.clear()
        self.addCleanup(evidence.clear)
        self.offer = _previous(OUTBOUND)
        self.pick = {"evidence_id": self.offer["evidence"]["evidence_id"]}
        evidence.record({"offers": [self.offer]})

    def test_full_and_compact_validation_only_differ_in_echo_and_time(self):
        row = {"status": "ok", "query": self.offer["evidence"]["query"], "offer": self.offer}
        constraints = {"max_stops": 0, "claimed_fare_total": self.offer["price"]}
        full = mcp_handlers.validate_itinerary_tool([row], constraints)
        short = mcp_handlers.validate_itinerary_tool([self.pick], constraints)
        self.assertEqual(short["legs"], [self.pick])
        for key in ("checks", "feasible", "currency", "fare_total", "violations", "unknown"):
            self.assertEqual(short[key], full[key], key)
        self.assertLess(len(json.dumps(self.pick)), len(json.dumps(row)) // 10)
        duplicate = mcp_handlers.validate_itinerary_tool([self.pick, self.pick], {})
        self.assertFalse(duplicate["feasible"])

    def test_a_selector_uses_the_latest_matching_flight_and_cannot_edit_the_ledger(self):
        newer = dict(self.offer, evidence=dict(self.offer["evidence"], retrieved_at="recent"))
        evidence.record({"offers": [newer]})
        selected = evidence.referenced_flight(self.pick, field="offer")
        self.assertEqual(selected, newer)
        selected["evidence"]["query"].clear()
        self.assertEqual(evidence.referenced_flight(self.pick, field="offer"), newer)
        evidence.clear()
        evidence.record({"offers": [dict(newer, evidence=dict(newer["evidence"], source="other"))]})
        with self.assertRaisesRegex(ValueError, "evidence_id"):
            evidence.referenced_flight(self.pick, field="offer")

    def test_changed_expired_or_mixed_references_cannot_start_a_search(self):
        with patch("viajante.recheck.search_flights", side_effect=AssertionError) as provider:
            for ref in (
                dict(self.pick, price=1),
                dict(self.pick, status="ok"),
                {"evidence_id": True},
                {"evidence_id": "sel_expired"},
            ):
                with self.assertRaisesRegex(ValueError, "evidence_id"):
                    mcp_handlers.validate_itinerary_tool([ref], {})
                with self.assertRaisesRegex(ValueError, "evidence_id"):
                    mcp_handlers.recheck_offer_tool(ref)
            with self.assertRaisesRegex(ValueError, "query"):
                mcp_handlers.recheck_offer_tool(self.pick, query=self.offer["evidence"]["query"])
            for _ in range(evidence.LEDGER_SIZE):
                evidence.record({"queries": []})
            with self.assertRaisesRegex(ValueError, "evidence_id"):
                mcp_handlers.recheck_offer_tool(self.pick)
            provider.assert_not_called()
