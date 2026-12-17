"""Measure RouteSearch in isolation. Run once per process for independent peak RSS."""

import argparse
import asyncio
import json
import resource
import sys
from datetime import UTC, datetime, timedelta
from decimal import Decimal
from time import monotonic

from ubas_backend.routing.candidates import CandidateBuilder
from ubas_backend.routing.config import PlannerConfig
from ubas_backend.routing.costs import CatalogVisaCosts, CostCalculator
from ubas_backend.routing.diagnostics import SearchDiagnostics
from ubas_backend.routing.schemas import (
    Airport,
    CityProfile,
    FlightSegment,
    Money,
    RouteRequest,
    TicketOffer,
)
from ubas_backend.routing.search import RouteSearch

START = datetime(2027, 5, 4, tzinfo=UTC)
NOW = START - timedelta(days=3)


def airport(city):
    return Airport(code=city, city_code=city, timezone="UTC")


def tickets(scenario, size):
    # Three layers with 15 independent pairs of hubs. Every middle fare
    # on a given pair costs the same, creating a large set of tied bounds.
    chains = 1 if scenario == "regression" else 15
    for i in range(chains):
        letter = chr(65 + i)
        cities = ("AAA", f"BB{letter}", f"CC{letter}", "ZZZ")
        for leg, (origin, destination) in enumerate(
            zip(cities, cities[1:], strict=False)
        ):
            group = 3 * i + leg
            count = size // 45 + int(group < size % 45)
            if scenario == "regression":
                count = (1, 301, 1000)[leg]
            for j in range(count):
                # Multiple offers may refer to a single flight.
                if j % 300 == 0:
                    departure = START + timedelta(
                        hours=4 * leg,
                        days=j // 300
                        + (2 if scenario == "regression" and leg == 2 else 0),
                    )
                    segment = FlightSegment(
                        origin=airport(origin),
                        destination=airport(destination),
                        departure_at=departure,
                        arrival_at=departure + timedelta(hours=2),
                        marketing_carrier="XX",
                        operating_carrier="XX",
                        flight_number=str(j),
                    )
                price = 100 * (leg + 1)
                if scenario != "equal" and leg != 1:
                    price += i + j
                yield TicketOffer(
                    provider="synthetic",
                    passengers=1,
                    offer_id=f"{group}-{j}",
                    segments=(segment,),
                    total_price=Money(amount=Decimal(price)),
                    fetched_at=NOW,
                )


async def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument(
        "--scenario", choices=("regression", "dense", "equal"), default="regression"
    )
    parser.add_argument("--offers", type=int, default=127077)
    args = parser.parse_args()
    config = PlannerConfig()
    if not 45 <= args.offers <= config.max_total_offers:
        parser.error(f"--offers must be between 45 and {config.max_total_offers}")
    offers = tuple(tickets(args.scenario, args.offers))
    request = RouteRequest(
        origin="AAA",
        destination="ZZZ",
        date_from=START.date(),
        date_to=START.date() + timedelta(days=29),
    )
    profiles = {
        city: CityProfile(
            city_code=city,
            name=city,
            country_code="RU",
            timezone="UTC",
            tourism_score=80,
        )
        for city in {item.segments[0].origin.city_code for item in offers}
    }
    builder = CandidateBuilder(
        config, profiles, CostCalculator(config), CatalogVisaCosts()
    )
    diag = SearchDiagnostics()
    start = monotonic()
    routes = await RouteSearch(config, builder).run(offers, request, diag, NOW)
    elapsed = monotonic() - start
    rss = resource.getrusage(resource.RUSAGE_SELF).ru_maxrss
    print(
        json.dumps(
            {
                "scenario": args.scenario,
                "offers": len(offers),
                "seconds": round(elapsed, 4),
                "peak_rss_mib": round(
                    rss / (1024**2 if sys.platform == "darwin" else 1024), 2
                ),
                "failure": diag.budget_failure,
                "search_nodes": diag.search_nodes,
                "evaluated": diag.evaluated,
                "frontier_peak": diag.frontier_peak,
                "time_to_top_10": diag.time_to_top_10,
                "top": [str(r.route.total_cost.amount) for r in routes]
                if diag.complete
                else None,
            }
        )
    )


if __name__ == "__main__":
    asyncio.run(main())
