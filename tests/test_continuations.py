"""Price-ordered departure lookup, lazy traversal and budget regressions."""

import asyncio
import random
import unittest
from datetime import timedelta
from decimal import Decimal
from unittest.mock import patch

from planner_fixtures import (
    NOW,
    REQUEST,
    START,
    NoVisas,
    airport,
    offer,
    profile,
    segment,
)
from test_planner_search import exhaustive

from ubas_backend.routing.candidates import CandidateBuilder
from ubas_backend.routing.config import PlannerConfig
from ubas_backend.routing.continuations import Departures
from ubas_backend.routing.costs import CatalogVisaCosts, CostCalculator
from ubas_backend.routing.diagnostics import SearchDiagnostics
from ubas_backend.routing.search import RouteSearch


async def search(
    offers, diag, profiles=(), *, config=None, request=REQUEST, visas=None
):
    config = config or PlannerConfig()
    builder = CandidateBuilder(
        config,
        {p.city_code: p for p in profiles},
        CostCalculator(config),
        visas or NoVisas(),
    )
    return await RouteSearch(config, builder).run(tuple(offers), request, diag, NOW)


class DepartureTests(unittest.IsolatedAsyncioTestCase):
    async def test_successor_matches_linear_scan_including_equal_instants(self):
        rng = random.Random(42)
        for size in (0, 1, 2, 3, 8, 17, 31, 32, 33, 4099):
            offers = tuple(
                offer(i, [segment("BBB", "ZZZ", rng.randrange(8))]) for i in range(size)
            )
            entries = [(Decimal(rng.randrange(5)), i) for i in range(size)]
            expected = sorted(entries)
            departures = await Departures.create(entries, offers)
            self.assertEqual(departures.entries, expected)
            positions = (
                range(size + 1) if size < 100 else (0, 1, 2047, 2048, 4095, 4098, 4099)
            )
            for start in positions:
                for hour in (-1, 0, 1, 5, 6, 7, 8):
                    arrival = START + timedelta(hours=hour)
                    match = next(
                        (
                            j
                            for j in range(start, size)
                            if offers[expected[j][1]].segments[0].departure_at > arrival
                        ),
                        None,
                    )
                    self.assertEqual(
                        departures.next_after(start, arrival),
                        match,
                        (size, start, hour),
                    )

    async def test_tied_prices_keep_all_occurrences_and_invalid_head_advances(self):
        first = offer("first", [segment("AAA", "BBB")], None)
        wrong_airport = offer("short", [segment(airport("BBB", "BBY"), "ZZZ", 3)], None)
        long = offer("long", [segment("BBB", "ZZZ", 14)], None)
        valid = offer("next", [segment("BBB", "ZZZ", 3)], None)
        diag = SearchDiagnostics()
        routes = await search([first, wrong_airport, long] + [valid] * 11, diag)
        self.assertTrue(diag.complete)
        self.assertEqual(diag.rejected["airport_change_too_short"], 1)
        self.assertEqual(diag.rejected["stopover_tourism"], 1)
        self.assertEqual(diag.evaluated, 11)
        self.assertEqual(len({r.route.id for r in routes}), 10)
        self.assertTrue(all(not r.route.full_cost_known for r in routes))
        self.assertTrue(all(r.route.total_cost.amount == 0 for r in routes))

    async def test_dense_graph_with_301000_valid_routes(self):
        offers = [
            offer("start", [segment("AAA", "BBB")], 100),
            *(
                offer(f"mid{i}", [segment("BBB", "CCC", 4 + 24 * (i // 200))], 200)
                for i in range(301)
            ),
            *(
                offer(f"end{i}", [segment("CCC", "ZZZ", 52 + 24 * (i // 250))], 300 + i)
                for i in range(1000)
            ),
        ]
        diag = SearchDiagnostics()
        routes = await search(offers, diag, [profile("BBB"), profile("CCC")])
        self.assertTrue(diag.complete)
        self.assertEqual([r.route.total_cost.amount for r in routes], [600] * 10)
        self.assertLess(diag.frontier_peak, 30)
        self.assertEqual(diag.evaluated, 301)
        self.assertEqual(diag.continuations_pruned, 301 * 999)
        self.assertEqual(diag.paths_created, 302)
        self.assertIsNotNone(diag.time_to_top_10)
        self.assertLessEqual(diag.time_to_first_route, diag.time_to_top_10)

    async def test_priority_includes_remaining_price_and_uses_actual_visa_cost(self):
        offers = [
            offer("low", [segment("AAA", "BBB")], 1),
            offer("high", [segment("BBB", "ZZZ", 4)], 100),
            offer("visa", [segment("AAA", "CCC")], 2),
            offer("cheap", [segment("CCC", "ZZZ", 4)], 1),
            *[offer(i, [segment("AAA", "ZZZ")], 10 + i) for i in range(10)],
        ]
        config = PlannerConfig(max_search_nodes=12)
        diag = SearchDiagnostics()
        routes = await search(
            offers,
            diag,
            [profile("CCC", fee=1000)],
            config=config,
            visas=CatalogVisaCosts(),
        )
        self.assertTrue(diag.complete)
        self.assertEqual(
            [r.route.total_cost.amount for r in routes], list(range(10, 20))
        )
        self.assertEqual(diag.evaluated, 11)
        self.assertEqual(diag.search_nodes, 12)

    async def test_prices_are_converted_once_and_unknown_rates_stay_unknown(self):
        offers = [
            offer("foreign", [segment("AAA", "BBB")], "1.005", "USD"),
            offer("unknown", [segment("BBB", "ZZZ", 4)], 10, "EUR"),
        ]
        config = PlannerConfig(rub_rates={"RUB": Decimal(1), "USD": Decimal(1)})
        with patch.object(
            CostCalculator,
            "_convert",
            autospec=True,
            side_effect=CostCalculator._convert,
        ) as convert:
            routes = await search(offers, SearchDiagnostics(), config=config)
        self.assertEqual(convert.call_count, 1)
        self.assertEqual(routes[0].route.total_cost.amount, Decimal("1.01"))
        self.assertFalse(routes[0].route.full_cost_known)
        self.assertEqual(
            routes[0].route.costs[1].unknown_reason, "exchange_rate_unknown:EUR"
        )

    async def test_index_and_traversal_are_cancellable(self):
        ticket = offer("many", [segment("AAA", "ZZZ")])
        for stage in ("index", "routes"):
            diag = SearchDiagnostics()
            task = asyncio.create_task(search([ticket] * 10000, diag))
            await asyncio.sleep(0)
            if stage == "routes":
                while not diag.frontier_pops and not task.done():
                    await asyncio.sleep(0)
                self.assertGreater(diag.frontier_pops, 0)
            task.cancel()
            with self.assertRaises(asyncio.CancelledError):
                await task
            self.assertGreater(diag.index_build_seconds, 0)
            if stage == "index":
                self.assertEqual(diag.frontier_pushes, 0)
            else:
                self.assertGreater(diag.route_search_seconds, 0)

    async def test_thousand_random_inputs_against_exhaustive_enumeration(self):
        # Exercise the route stage directly, independently of topology and provider.
        pairs = (
            ("AAA", "BBB"),
            ("AAA", "CCC"),
            ("BBB", "CCC"),
            ("CCC", "BBB"),
            ("BBB", "ZZZ"),
            ("CCC", "ZZZ"),
            ("AAA", "ZZZ"),
        )
        for seed in range(1000):
            rng = random.Random(seed)
            depth = rng.choice((2, 3))
            request = REQUEST.model_copy(
                update={
                    "max_transfers": depth - 1,
                    "date_to": START.date() + timedelta(days=1),
                }
            )
            profiles = [
                profile(
                    city,
                    rng.choice((0, 59, 60, 95)),
                    fee=rng.randrange(6),
                    country=country,
                )
                for city, country in (("BBB", "KZ"), ("CCC", "CN"))
            ]
            offers = []
            for i in range(10):
                a, b = rng.choice(pairs)
                leg = segment(a, b, rng.randrange(48), rng.randrange(1, 5))
                offers.append(offer(i, [leg], rng.choice((None, 0, 1, 2, 3, 7))))
            offers.extend(
                [
                    offer(
                        "through", [segment("AAA", "BBB"), segment("BBB", "CCC", 5)], 2
                    ),
                    offer("last", [segment("CCC", "ZZZ", 10)], 1),
                    rng.choice(offers),
                ]
            )
            diag = SearchDiagnostics()
            routes = await search(
                offers, diag, profiles, request=request, visas=CatalogVisaCosts()
            )
            # Each intermediate city in this graph has a different visa country.
            fees = {p.city_code: p.visas[0].fee_per_person.amount for p in profiles}
            valid = []
            expected = exhaustive(
                offers,
                profiles,
                max_segments=depth,
                request=request,
                visa_fees=fees,
                valid_tickets=valid,
            )
            for ranked in routes:
                route = ranked.route
                self.assertIn(route.tickets, valid, seed)
                valid.remove(route.tickets)
                stops = {s.city_code for s in route.stopovers}
                self.assertEqual(
                    route.visa_cost.amount, sum(fees[c] for c in stops), seed
                )
            self.assertTrue(diag.complete, seed)
            self.assertEqual(
                [r.route.total_cost.amount for r in routes], expected, seed
            )
            self.assertEqual(len({r.route.id for r in routes}), len(routes), seed)
