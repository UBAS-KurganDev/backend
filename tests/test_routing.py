"""MVP acceptance boundaries and failure/cancellation semantics."""

import asyncio
import unittest
from datetime import timedelta
from decimal import Decimal

from planner_fixtures import (
    NOW,
    REQUEST,
    START,
    Cities,
    NoVisas,
    Provider,
    Topology,
    airport,
    offer,
    plan,
    profile,
    segment,
)

from ubas_backend.routing.config import PlannerConfig
from ubas_backend.routing.diagnostics import SearchDiagnostics
from ubas_backend.routing.offers import TicketSearch
from ubas_backend.routing.planner import IncompleteSearchError, RoutePlanner
from ubas_backend.routing.policy import InvalidRouteRequest, RequestPolicy
from ubas_backend.routing.ports import CitySourceError, FlightProviderError
from ubas_backend.routing.schemas import FlightQuery, FlightSearchResult, VisaExpense


class RoutingTests(unittest.IsolatedAsyncioTestCase):
    async def test_one_stop_and_mixed_ticket_packages(self):
        parts = [segment("AAA", "BBB", 0), segment("BBB", "ZZZ", 3)]
        for boundary in (1, 2):
            tickets = [offer("first", parts[:boundary], 20)]
            if boundary < 2:
                tickets.append(offer("second", parts[boundary:], 30))
            result = await plan(tickets, visas=NoVisas())
            self.assertEqual(len(result.routes), 1)
            self.assertEqual(len(result.routes[0].route.stopovers), 1)
            self.assertEqual(
                result.routes[0].route.total_cost.amount, 20 if boundary == 2 else 50
            )

    async def test_two_stops_all_ticket_partitions_compete_by_atomic_price(self):
        parts = [
            segment("AAA", "BBB", 0),
            segment("BBB", "CCC", 3),
            segment("CCC", "ZZZ", 6),
        ]
        tickets = [
            offer("all", parts, 11),
            offer("first-two", parts[:2], 12),
            offer("last-two", parts[1:], 13),
            *(offer(i, [part], i + 1) for i, part in enumerate(parts)),
        ]
        profiles = [profile("BBB", fee=5), profile("CCC", fee=5)]
        result = await plan(tickets, profiles=profiles)
        self.assertEqual(
            [r.route.ticket_cost.amount for r in result.routes], [6, 11, 14, 15]
        )
        for ranked in result.routes:
            self.assertEqual(len(ranked.route.stopovers), 2)
            self.assertEqual(ranked.route.visa_cost.amount, 5)
            self.assertFalse(ranked.route.full_cost_known)
        legacy = await plan(tickets, config=PlannerConfig(max_route_segments=2))
        self.assertEqual(legacy.routes, ())

    async def test_requested_mode_controls_both_separate_and_through_tickets(self):
        parts = [
            segment("AAA", "BBB", 0),
            segment("BBB", "CCC", 3),
            segment("CCC", "ZZZ", 6),
        ]
        tickets = [
            offer("direct", [segment("AAA", "ZZZ")]),
            offer("one", [segment("AAA", "BBB"), segment("BBB", "ZZZ", 3)]),
            offer("two", parts),
            *(offer(i, [part]) for i, part in enumerate(parts)),
        ]
        request = REQUEST.model_copy(
            update={"date_to": START.date() + timedelta(days=4)}
        )
        one = await plan(
            tickets, request=request.model_copy(update={"max_transfers": 1})
        )
        self.assertEqual({len(r.route.stopovers) for r in one.routes}, {0, 1})
        self.assertEqual(one.search_scope.max_route_segments, 2)
        two = await plan(
            tickets,
            request=request.model_copy(update={"max_transfers": 2}),
            config=PlannerConfig(max_route_segments=2),
        )
        self.assertEqual({len(r.route.stopovers) for r in two.routes}, {0, 1, 2})
        self.assertEqual(two.search_scope.max_route_segments, 3)

    async def test_three_stops_are_excluded(self):
        cities = ("AAA", "BBB", "CCC", "DDD", "ZZZ")
        tickets = [
            offer(i, [segment(a, b, i * 3)])
            for i, (a, b) in enumerate(zip(cities, cities[1:], strict=False))
        ]
        self.assertEqual((await plan(tickets, visas=NoVisas())).routes, ())

    async def test_tourism_boundary_and_missing_scores(self):
        for duration, score, expected in (
            (12 - 1 / 60, 0, 1),
            (12, 59, 0),
            (12, 60, 1),
            (12, 61, 1),
            (80, 60, 1),
            (12, None, 0),
            (1, None, 1),
            (0.0001, 0, 1),
        ):
            with self.subTest(duration=duration, score=score):
                item = offer(
                    "t", [segment("AAA", "BBB"), segment("BBB", "ZZZ", 2 + duration)]
                )
                profiles = [profile("BBB", score)] if score is not None else []
                result = await plan([item], profiles=profiles, visas=NoVisas())
                self.assertEqual(len(result.routes), expected)

    async def test_each_long_stop_is_checked(self):
        item = offer(
            "t",
            [
                segment("AAA", "BBB"),
                segment("BBB", "CCC", 14),
                segment("CCC", "ZZZ", 28),
            ],
        )
        result = await plan(
            [item], profiles=[profile("BBB", 90), profile("CCC", 59)], visas=NoVisas()
        )
        self.assertEqual(result.routes, ())

    async def test_airport_change_requires_two_hours(self):
        first = offer("first", [segment("AAA", airport("BBB", "BBX"))])
        too_short = offer(
            "short", [segment(airport("BBB", "BBY"), "ZZZ", 4 - 1 / 3600)]
        )
        rejected = await plan([first, too_short], visas=NoVisas())
        self.assertEqual(rejected.routes, ())
        self.assertGreater(rejected.rejected["airport_change_too_short"], 0)

        through = offer("through", [first.segments[0], too_short.segments[0]])
        self.assertEqual((await plan([through], visas=NoVisas())).routes, ())

        enough = offer("enough", [segment(airport("BBB", "BBY"), "ZZZ", 4)])
        accepted = await plan([first, enough], visas=NoVisas())
        stop = accepted.routes[0].route.stopovers[0]
        self.assertTrue(stop.airport_change)
        self.assertEqual(stop.duration_hours, 2)
        self.assertIn("airport_change:0", accepted.routes[0].route.warnings)

    async def test_same_airport_still_accepts_any_positive_connection(self):
        airport_b = airport("BBB", "BBX")
        first = offer("first", [segment("AAA", airport_b)])
        second = offer("second", [segment(airport_b, "ZZZ", 2 + 1 / 3600)])
        result = await plan([first, second], visas=NoVisas())
        self.assertAlmostEqual(
            result.routes[0].route.stopovers[0].duration_hours * 3600, 1
        )

    async def test_zero_and_negative_connections_are_excluded(self):
        for departure in (1, 2):
            result = await plan(
                [
                    offer("a", [segment("AAA", "BBB")]),
                    offer("b", [segment("BBB", "ZZZ", departure)]),
                ],
                visas=NoVisas(),
            )
            self.assertEqual(result.routes, ())

    async def test_all_airports_of_city_are_considered(self):
        result = await plan(
            [
                offer(
                    "a", [segment(airport("AAA", "AAX"), airport("ZZZ", "ZZX"))], 100
                ),
                offer("b", [segment(airport("AAA", "AAY"), airport("ZZZ", "ZZY"))], 50),
            ]
        )
        self.assertEqual([r.route.total_cost.amount for r in result.routes], [50, 100])

    async def test_visa_cost_not_permission_and_no_hotel_cost(self):
        city = profile("BBB", 80, fee=3000)
        # unavailable, expired, 999-day processing, 1-hour stay: none are filters.
        result = await plan(
            [offer("t", [segment("AAA", "BBB"), segment("BBB", "ZZZ", 90)], 20000)],
            profiles=[city],
        )
        route = result.routes[0].route
        self.assertEqual(route.total_cost.amount, 23000)
        self.assertEqual(route.ticket_cost.amount, 20000)
        self.assertEqual(route.visa_cost.amount, 3000)

    async def test_russian_citizen_has_no_visa_cost_for_russian_stopover(self):
        russian_city = profile("BBB", 80, fee=None, country="RU")
        result = await plan(
            [offer("t", [segment("AAA", "BBB"), segment("BBB", "ZZZ", 4)], 20000)],
            profiles=[russian_city],
        )
        route = result.routes[0].route
        self.assertEqual(route.total_cost.amount, 20000)
        self.assertEqual(route.visa_cost.amount, 0)
        self.assertTrue(route.full_cost_known)
        self.assertFalse(any(item.kind == "visa" for item in route.costs))

    async def test_unknown_cost_is_flagged_and_sorted_without_penalty(self):
        result = await plan(
            [
                offer(
                    "unknown", [segment("AAA", "BBB"), segment("BBB", "ZZZ", 4)], 20000
                ),
                offer("known", [segment("AAA", "ZZZ")], 21000),
            ]
        )
        first = result.routes[0].route
        self.assertEqual(first.total_cost.amount, 20000)
        self.assertFalse(first.full_cost_known)
        self.assertTrue(first.unknown_costs)
        self.assertIn("full_cost_unknown", first.warnings)
        self.assertTrue(result.routes[1].route.full_cost_known)

    async def test_currency_conversion_and_missing_rate(self):
        result = await plan(
            [offer("usd", [segment("AAA", "ZZZ")], 100, "USD")],
            config=PlannerConfig(rub_rates={"RUB": Decimal(1), "USD": Decimal(90)}),
        )
        self.assertEqual(result.routes[0].route.total_cost.amount, 9000)
        missing = await plan([offer("usd", [segment("AAA", "ZZZ")], 100, "USD")])
        self.assertEqual(missing.routes[0].route.total_cost.amount, 0)
        self.assertFalse(missing.routes[0].route.full_cost_known)

    async def test_missing_ticket_price_preserves_card_and_original_fetch_time(self):
        item = offer("unknown", [segment("AAA", "ZZZ")], None)
        result = await plan([item])
        self.assertFalse(result.routes[0].route.full_cost_known)
        self.assertEqual(result.routes[0].route.tickets[0].fetched_at, NOW)
        self.assertEqual(result.routes[0].route.total_cost.amount, 0)

    async def test_source_expiry_does_not_invent_an_unagreed_cache_age_policy(self):
        item = offer("cache", [segment("AAA", "ZZZ")])
        item = item.model_copy(
            update={
                "fetched_at": NOW - timedelta(days=2),
                "expires_at": NOW - timedelta(days=1),
            }
        )
        result = await plan([item])
        self.assertEqual(len(result.routes), 1)
        self.assertEqual(result.routes[0].route.tickets[0].fetched_at, item.fetched_at)

    async def test_route_aware_visa_resolver_counts_whole_route_expense_once(self):
        class Visas:
            def expenses(self, segments, profiles):
                return (
                    VisaExpense(
                        key="one-multi-entry",
                        amount=profile("BBB", fee=3000).visas[0].fee_per_person,
                    ),
                )

        result = await plan(
            [
                offer(
                    "t",
                    [
                        segment("AAA", "BBB"),
                        segment("BBB", "ZZZ", 8),
                    ],
                    20000,
                )
            ],
            visas=Visas(),
        )
        self.assertEqual(result.routes[0].route.total_cost.amount, 23000)

    async def test_tourism_source_failure_uses_zero_for_short_and_long_stops(self):
        class Unavailable:
            async def get_many(self, codes):
                raise CitySourceError("offline")

        for stop, expected in ((1, 1), (12, 0)):
            item = offer("t", [segment("AAA", "BBB"), segment("BBB", "ZZZ", 2 + stop)])
            result = await RoutePlanner(
                Provider([item]),
                Topology([item]),
                Unavailable(),
                visa_costs=NoVisas(),
            ).plan(REQUEST, now=NOW)
            self.assertEqual(len(result.routes), expected)
            self.assertTrue(result.complete)

    async def test_empty_success_and_provider_failure_are_different(self):
        self.assertEqual((await plan([])).routes, ())

        class Broken:
            async def search(self, query):
                raise FlightProviderError("offline")

        with self.assertRaises(IncompleteSearchError):
            await RoutePlanner(Broken(), Topology(), Cities()).plan(REQUEST, now=NOW)

    def test_request_window_fixed_profile_and_local_today(self):
        policy = RequestPolicy(PlannerConfig())
        policy.validate(REQUEST, now=NOW)
        with self.assertRaises(InvalidRouteRequest):
            policy.validate(
                REQUEST.model_copy(
                    update={"date_to": START.date() + timedelta(days=30)}
                ),
                now=NOW,
            )
        for update in (
            {"passengers": 2},
            {"currency": "USD"},
            {"limit": 5},
            {"budget": Decimal(100)},
        ):
            with self.assertRaises(InvalidRouteRequest):
                policy.validate(REQUEST.model_copy(update=update), now=NOW)
        at = NOW.replace(hour=0)
        local_yesterday = at.date() - timedelta(days=1)
        request = REQUEST.model_copy(
            update={"date_from": local_yesterday, "date_to": local_yesterday}
        )
        policy.validate(request, now=at, origin_timezone="America/Los_Angeles")
        with self.assertRaises(InvalidRouteRequest):
            policy.validate(request, now=at, origin_timezone="Asia/Tokyo")

    async def test_single_date_search_preserves_real_duplicates(self):
        item = offer("same", [segment("AAA", "ZZZ")])
        duplicate = item.model_copy(deep=True)

        class Provider:
            async def search(self, query):
                return FlightSearchResult(
                    offers=(item, duplicate)
                    if query.departure_date == START.date()
                    else ()
                )

        query = FlightQuery(
            origin="AAA",
            destination="ZZZ",
            departure_date=START.date(),
            passengers=1,
            limit=10,
        )
        diagnostics = SearchDiagnostics()
        result = await TicketSearch(Provider(), PlannerConfig()).collect(
            (query,),
            REQUEST,
            diagnostics,
            now=NOW,
        )
        self.assertEqual(result, (item, duplicate))
        self.assertIs(result[0].segments[0], result[1].segments[0])
        self.assertTrue(diagnostics.complete)

    async def test_cancellation_reaches_all_running_provider_calls(self):
        started = asyncio.Event()
        running = 0
        cancelled = 0

        class Blocking:
            async def search(self, query):
                nonlocal running, cancelled
                running += 1
                if running == 2:
                    started.set()
                try:
                    await asyncio.Event().wait()
                finally:
                    cancelled += 1

        task = asyncio.create_task(
            RoutePlanner(
                Blocking(),
                Topology(),
                Cities(),
                config=PlannerConfig(max_concurrent_queries=2),
            ).plan(REQUEST, now=NOW)
        )
        await asyncio.wait_for(started.wait(), 1)
        task.cancel()
        with self.assertRaises(asyncio.CancelledError):
            await task
        self.assertEqual(cancelled, 2)
