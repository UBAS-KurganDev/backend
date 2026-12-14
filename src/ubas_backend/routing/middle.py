"""Schedule middle tickets only when both outer flights can connect in UTC."""

from collections.abc import Collection, Iterable, Iterator
from datetime import UTC, date, datetime, time
from zoneinfo import ZoneInfo

from ubas_backend.routing.candidates import local_date
from ubas_backend.routing.config import PlannerConfig
from ubas_backend.routing.diagnostics import SearchDiagnostics
from ubas_backend.routing.ports import DepartureTimezones
from ubas_backend.routing.schemas import FlightQuery, RouteRequest, TicketOffer


def day_overlaps(day: date, zone: ZoneInfo, after: datetime, before: datetime) -> bool:
    # Midnight or the end of day can occur twice or fall inside a clock jump.
    # Include both interpretations so the UTC envelope covers every local flight.
    start = datetime.combine(day, time.min, zone)
    end = datetime.combine(day, time.max, zone)
    return (start < before or start.replace(fold=1) < before) and (
        end > after or end.replace(fold=1) > after
    )


def middle_queries(
    request: RouteRequest,
    hubs: tuple[str, ...],
    outer_offers: Iterable[TicketOffer],
    config: PlannerConfig,
    diagnostics: SearchDiagnostics,
    geography: DepartureTimezones | None,
    allowed_pairs: Collection[tuple[str, str]] | None = None,
) -> Iterator[FlightQuery]:
    """A middle ticket fits only between two complete, single-flight outer tickets."""
    arrivals: dict[str, datetime] = {}
    departures: dict[str, datetime] = {}
    selected = set(hubs)
    for ticket in outer_offers:
        if len(ticket.segments) != 1:
            continue
        leg = ticket.segments[0]
        origin, dest = leg.origin.city_code, leg.destination.city_code
        if origin == request.origin and dest in selected:
            arrival = leg.arrival_at.astimezone(UTC)
            arrivals[dest] = min(arrivals.get(dest, arrival), arrival)
        if (
            origin in selected
            and dest == request.destination
            and request.date_from
            <= local_date(leg, arrival=True).date()
            <= request.date_to
        ):
            departure = leg.departure_at.astimezone(UTC)
            departures[origin] = max(departures.get(origin, departure), departure)

    first_day = request.date_from.toordinal() - 2
    last_day = request.date_to.toordinal() + 2
    possible = len(hubs) * (len(hubs) - 1) * (last_day - first_day + 1)
    latest_first = sorted(departures.items(), key=lambda item: item[1], reverse=True)
    for origin, after in arrivals.items():
        zones = (
            tuple(ZoneInfo(z) for z in geography.departure_timezones(origin))
            if geography
            else ()
        )
        for destination, before in latest_first:
            if before <= after:
                break
            pair = (origin, destination)
            if origin == destination or (
                allowed_pairs is not None and pair not in allowed_pairs
            ):
                continue
            # The departure airport can differ from the arrival airport in this
            # city. Every legal UTC offset is under 24h in absolute value.
            lo = max(first_day, after.date().toordinal() - 1)
            hi = min(last_day, before.date().toordinal() + 1)
            for day in range(lo, hi + 1):
                local_day = date.fromordinal(day)
                if zones and not any(
                    day_overlaps(local_day, zone, after, before) for zone in zones
                ):
                    continue
                diagnostics.middle_queries_planned += 1
                diagnostics.queries_planned += 1
                yield FlightQuery(
                    origin=origin,
                    destination=destination,
                    departure_date=local_day,
                    passengers=1,
                    currency="RUB",
                    max_segments=1,
                    limit=config.max_offers_per_query,
                    city_search=request.city_search,
                )
    diagnostics.middle_queries_skipped = possible - diagnostics.middle_queries_planned
