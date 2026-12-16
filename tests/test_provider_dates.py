"""Single-date queries preserve coverage, budgets and complete results."""

import unittest
from datetime import timedelta
from pathlib import Path

from planner_fixtures import (
    NOW,
    REQUEST,
    START,
    Cities,
    Geography,
    NoVisas,
    Provider,
    Topology,
    airport,
    offer,
    segment,
)
from test_planner_search import exhaustive

from ubas_backend.routing.config import PlannerConfig
from ubas_backend.routing.diagnostics import SearchDiagnostics
from ubas_backend.routing.offers import (
    TicketSearch,
    build_queries,
)
from ubas_backend.routing.planner import IncompleteSearchError, RoutePlanner
from ubas_backend.routing.ports import FlightProviderError
from ubas_backend.routing.schemas import FlightQuery, FlightSearchResult, RouteRequest


def query(offset=0):
    return FlightQuery(
        origin="AAA",
        destination="ZZZ",
        passengers=1,
        limit=10,
        departure_date=START.date() + timedelta(days=offset),
    )


class SingleDayProvider:
    def __init__(self):
        self.queries = []

    async def search(self, query):
        self.queries.append(query)
        return FlightSearchResult()


class ProviderDatesTests(unittest.IsolatedAsyncioTestCase):
    def test_first_stage_pairs_and_segment_limits(self):
        queries = tuple(
            build_queries(REQUEST, ("AAA", "ZZZ", "BBB", "CCC"), PlannerConfig())
        )
        self.assertEqual(
            {(q.origin, q.destination) for q in queries},
            {
                ("AAA", "ZZZ"),
                ("AAA", "BBB"),
                ("BBB", "ZZZ"),
                ("AAA", "CCC"),
                ("CCC", "ZZZ"),
            },
        )
        for query in queries:
            self.assertEqual(
                query.max_segments,
                3 if (query.origin, query.destination) == ("AAA", "ZZZ") else 2,
            )

    def test_generated_dates_cover_padded_window_once_per_pair(self):
        for days in range(1, 31):
            request = REQUEST.model_copy(
                update={"date_to": START.date() + timedelta(days=days - 1)}
            )
            queries = tuple(build_queries(request, ("AAA", "ZZZ"), PlannerConfig()))
            actual = [q.departure_date for q in queries if q.origin == "AAA"]
            self.assertEqual(
                actual, [START.date() + timedelta(days=i) for i in range(days)]
            )
            self.assertEqual(len(queries), len(set(queries)))

    def test_airport_filters_apply_only_to_route_endpoints(self):
        request = RouteRequest(
            origin="AAA",
            destination="ZZZ",
            date_from=START.date(),
            date_to=START.date(),
            city_search=False,
            origin_airports=("AAB",),
            destination_airports=("ZZY",),
        )
        queries = tuple(build_queries(request, ("AAA", "ZZZ", "BBB"), PlannerConfig()))
        by_pair = {(item.origin, item.destination): item for item in queries}
        self.assertEqual(by_pair["AAA", "ZZZ"].origin_airports, ("AAB",))
        self.assertEqual(by_pair["AAA", "ZZZ"].destination_airports, ("ZZY",))
        self.assertEqual(by_pair["AAA", "BBB"].origin_airports, ("AAB",))
        self.assertEqual(by_pair["AAA", "BBB"].destination_airports, ())
        self.assertEqual(by_pair["BBB", "ZZZ"].origin_airports, ())
        self.assertEqual(by_pair["BBB", "ZZZ"].destination_airports, ("ZZY",))

    async def test_exact_budget_completes_but_unsearched_day_does_not(self):
        for budget, complete in ((2, False), (3, True)):
            provider = SingleDayProvider()
            diagnostics = SearchDiagnostics()
            await TicketSearch(
                provider, PlannerConfig(max_provider_queries=budget)
            ).collect(
                (query(0), query(1), query(2), query(0)), REQUEST, diagnostics, now=NOW
            )
            self.assertEqual(len(provider.queries), budget)
            self.assertEqual(diagnostics.complete, complete)
            self.assertEqual(
                "provider_query_limit" in diagnostics.warnings, not complete
            )

    async def test_thirty_hubs_budget_is_spent_on_supported_queries(self):
        provider = SingleDayProvider()
        config = PlannerConfig()
        request = REQUEST.model_copy(
            update={"date_to": REQUEST.date_from + timedelta(days=3)}
        )
        cities = ("AAA", "ZZZ") + tuple(
            f"B{chr(65 + i // 26)}{chr(65 + i % 26)}" for i in range(30)
        )
        roots = build_queries(request, cities, config)
        diagnostics = SearchDiagnostics()
        await TicketSearch(provider, config).collect(
            roots, request, diagnostics, now=NOW
        )
        self.assertEqual(len(provider.queries), 364)
        self.assertEqual(diagnostics.warnings, [])
        self.assertTrue(diagnostics.complete)

    async def test_root_offer_budget_is_shared_by_all_date_partitions(self):
        class Offers(SingleDayProvider):
            async def search(self, query):
                offset = (query.departure_date - START.date()).days * 24
                item = offer(str(offset), [segment("AAA", "ZZZ", offset)])
                return FlightSearchResult(offers=(item,))

        diagnostics = SearchDiagnostics()
        found = await TicketSearch(
            Offers(), PlannerConfig(max_offers_per_search=2, max_concurrent_queries=1)
        ).collect((query(i) for i in range(10)), REQUEST, diagnostics, now=NOW)
        self.assertEqual(len(found), 2)
        self.assertEqual(diagnostics.queries_started, 3)
        self.assertEqual(diagnostics.budget_failure, "offers_per_search_limit")

    async def test_dense_onward_pair_fits_all_padded_dates(self):
        class DensePair:
            async def search(self, query):
                offset = (query.departure_date - START.date()).days * 24
                item = offer(offset, [segment("BBB", "ZZZ", offset)])
                return FlightSearchResult(offers=(item,) * query.limit)

        path = Path(__file__).resolve().parents[1] / "config" / "planner.json"
        config = PlannerConfig.model_validate_json(path.read_text(encoding="utf-8"))
        for days, transfers in ((15, 2), (25, 1), (30, None)):
            with self.subTest(days=days):
                request = REQUEST.model_copy(
                    update={
                        "date_to": REQUEST.date_from + timedelta(days=days - 1),
                        "max_transfers": transfers,
                    }
                )
                queries = build_queries(request, ("AAA", "ZZZ", "BBB"), config)
                diagnostics = SearchDiagnostics()
                found = await TicketSearch(DensePair(), config).collect(
                    (q for q in queries if q.origin == "BBB"),
                    request,
                    diagnostics,
                    now=NOW,
                )
                self.assertTrue(diagnostics.complete)
                self.assertEqual(len(found), (days + 4) * 300)

    async def test_planner_matches_exhaustive_routes_with_daily_provider(self):
        offers = [offer(i, [segment("AAA", "ZZZ", i * 24)], 100 - i) for i in range(6)]

        offers.append(offers[0])  # Real source duplicates must survive partitioning.
        provider = Provider(offers)
        result = await RoutePlanner(
            provider,
            Topology(offers),
            Cities([]),
            geography=Geography(),
            visa_costs=NoVisas(),
        ).plan(REQUEST, now=NOW)
        self.assertEqual(
            [r.route.total_cost.amount for r in result.routes], exhaustive(offers, [])
        )
        self.assertTrue(all(hasattr(q, "departure_date") for q in provider.queries))

    async def test_middle_queries_use_utc_bounds_and_match_full_inventory(self):
        # The connecting airport departs on the previous local day even though
        # the airport where the passenger arrived in the same city uses UTC.
        west = airport("BBB", "BBX", "Etc/GMT+12")
        offers = [
            offer("first", [segment("AAA", "BBB", 0)], 2),
            offer("middle", [segment(west, "CCC", 5)], 7),
            offer("last", [segment("CCC", "ZZZ", 9)], 3),
            offer("too-late", [segment(west, "CCC", 96)], 1),
            offer("reversed", [segment("CCC", "BBB", 4)], 1),
        ]
        offers.append(offers[1])

        class WithAirportZones(Provider):
            def departure_timezones(self, city):
                return ("UTC", west.timezone) if city == "BBB" else ("UTC",)

        for source, expected_offsets in (
            (Provider, {-1, 0, 1}),
            (WithAirportZones, {-1, 0}),
        ):
            provider = source(offers)
            result = await RoutePlanner(
                provider, Topology(offers), Cities(), visa_costs=NoVisas()
            ).plan(REQUEST, now=NOW)
            prices = [item.route.total_cost.amount for item in result.routes]
            self.assertEqual(prices, exhaustive(offers, []))
            self.assertEqual(prices, [12, 12])
            middle = [
                q
                for q in provider.queries
                if q.origin in ("BBB", "CCC") and q.destination in ("BBB", "CCC")
            ]
            self.assertEqual(
                {(q.origin, q.destination, q.max_segments) for q in middle},
                {("BBB", "CCC", 1)},
            )
            self.assertEqual(
                {(q.departure_date - START.date()).days for q in middle},
                expected_offsets,
            )
            self.assertEqual(len(provider.queries), len(set(provider.queries)))

    async def test_source_gaps_preserve_direct_and_two_stop_routes(self):
        offers = [
            offer("direct", [segment("AAA", "ZZZ", 1)], 20),
            offer("first", [segment("AAA", "BBB", 0)], 2),
            offer("middle", [segment("BBB", "CCC", 5)], 7),
            offer("last", [segment("CCC", "ZZZ", 9)], 3),
        ]

        class PatchyProvider(Provider):
            async def search(self, query):
                if (query.origin, query.destination) == ("AAA", "CCC"):
                    raise FlightProviderError("offline")
                response = await super().search(query)
                if query.destination == "BBB" and response.offers:
                    return response.model_copy(update={"complete": False})
                return response

        result = await RoutePlanner(
            PatchyProvider(offers), Topology(offers), Cities(), visa_costs=NoVisas()
        ).plan(REQUEST, now=NOW)
        self.assertFalse(result.complete)
        self.assertIn("provider_unavailable:AAA:CCC", result.warnings)
        self.assertIn("incomplete_provider:AAA:BBB", result.warnings)
        self.assertEqual(
            [r.route.total_cost.amount for r in result.routes], exhaustive(offers, [])
        )
        self.assertEqual(len(result.routes), 2)

    async def test_middle_pair_requires_ordered_outer_flights(self):
        offers = [
            offer("first", [segment("AAA", "BBB", 7)]),
            offer("last", [segment("CCC", "ZZZ", 9)]),
        ]
        graph = Topology(offers)
        graph.links.add(("BBB", "CCC"))
        provider = Provider(offers)
        result = await RoutePlanner(provider, graph, Cities()).plan(REQUEST, now=NOW)
        self.assertTrue(result.complete)
        self.assertEqual(result.routes, ())
        self.assertFalse(
            any(q.origin == "BBB" and q.destination == "CCC" for q in provider.queries)
        )

    async def test_middle_pair_requires_direct_topology_edge(self):
        outer = [
            offer("first-b", [segment("AAA", "BBB", 0)]),
            offer("last-b", [segment("BBB", "ZZZ", 9)]),
            offer("first-c", [segment("AAA", "CCC", 0)]),
            offer("last-c", [segment("CCC", "ZZZ", 9)]),
        ]
        provider = Provider(
            [*outer, offer("unlisted-middle", [segment("BBB", "CCC", 4)])]
        )
        result = await RoutePlanner(
            provider, Topology(outer), Cities(), visa_costs=NoVisas()
        ).plan(REQUEST, now=NOW)
        self.assertTrue(result.complete)
        self.assertFalse(
            any(q.origin == "BBB" and q.destination == "CCC" for q in provider.queries)
        )

    async def test_middle_stage_shares_budgets_and_requires_complete_source(self):
        request = REQUEST.model_copy(update={"date_to": REQUEST.date_from})
        offers = [
            offer("first", [segment("AAA", "BBB", 0)]),
            offer("middle", [segment("BBB", "CCC", 4)]),
            offer("last", [segment("CCC", "ZZZ", 8)]),
        ]

        class IncompleteMiddle(Provider):
            async def search(self, query):
                if (query.origin, query.destination) == ("BBB", "CCC"):
                    return FlightSearchResult(complete=False)
                return await super().search(query)

        for source, cfg, reason in (
            (
                Provider(offers),
                PlannerConfig(max_provider_queries=13),
                "provider_query_limit",
            ),
            (Provider(offers), PlannerConfig(max_total_offers=2), "total_offer_limit"),
            (IncompleteMiddle(offers), PlannerConfig(), "incomplete_provider:BBB:CCC"),
        ):
            with (
                self.subTest(reason=reason),
                self.assertRaisesRegex(IncompleteSearchError, reason),
            ):
                await RoutePlanner(source, Topology(offers), Cities(), config=cfg).plan(
                    request, now=NOW
                )

    async def test_incomplete_day_is_not_split_or_retried(self):
        class Incomplete(SingleDayProvider):
            async def search(self, query):
                self.queries.append(query)
                return FlightSearchResult(complete=False)

        provider = Incomplete()
        diagnostics = SearchDiagnostics()
        await TicketSearch(provider, PlannerConfig()).collect(
            (query(),), REQUEST, diagnostics, now=NOW
        )
        self.assertEqual(len(provider.queries), 1)
        self.assertFalse(diagnostics.complete)
        self.assertIn("incomplete_provider:AAA:ZZZ", diagnostics.warnings)

    def test_old_range_contract_is_rejected(self):
        from pydantic import ValidationError

        with self.assertRaises(ValidationError):
            FlightQuery.model_validate(
                {
                    "origin": "AAA",
                    "destination": "ZZZ",
                    "departure_from": "2027-05-04",
                    "departure_to": "2027-05-05",
                    "passengers": 1,
                    "limit": 10,
                }
            )
