"""Cancellation-safe collection of planner-generated single-date queries."""

import asyncio
from collections.abc import Collection, Iterable, Iterator
from datetime import UTC, datetime, timedelta

from ubas_backend.routing.config import PlannerConfig
from ubas_backend.routing.diagnostics import SearchDiagnostics
from ubas_backend.routing.middle import middle_queries
from ubas_backend.routing.ports import (
    DepartureTimezones,
    FlightProvider,
    FlightProviderError,
)
from ubas_backend.routing.schemas import (
    FlightQuery,
    FlightSearchResult,
    FlightSegment,
    RouteRequest,
    TicketOffer,
)
from ubas_backend.routing.validation import OfferRejection, offer_rejection


def build_queries(
    request: RouteRequest,
    city_codes: tuple[str, ...],
    config: PlannerConfig,
) -> Iterator[FlightQuery]:
    depth = config.max_segments_for(request)
    pairs = [(request.origin, request.destination, depth)]
    for hub in city_codes:
        if hub not in (request.origin, request.destination):
            pairs.extend(
                (
                    (request.origin, hub, depth - 1),
                    (hub, request.destination, depth - 1),
                )
            )
    for origin, destination, max_segments in pairs:
        # Only intermediate departures need conservative timezone padding.
        padding = 0 if origin == request.origin else 2
        first = request.date_from - timedelta(days=padding)
        days = (request.date_to - request.date_from).days + 1 + 2 * padding
        for offset in range(days):
            yield FlightQuery(
                origin=origin,
                destination=destination,
                departure_date=first + timedelta(days=offset),
                passengers=1,
                currency="RUB",
                limit=config.max_offers_per_query,
                max_segments=max_segments,
                city_search=request.city_search,
                origin_airports=(
                    request.origin_airports if origin == request.origin else ()
                ),
                destination_airports=(
                    request.destination_airports
                    if destination == request.destination
                    else ()
                ),
            )


def unique_queries(queries: Iterable[FlightQuery]) -> Iterator[FlightQuery]:
    seen: set[FlightQuery] = set()
    for query in queries:
        if query not in seen:
            seen.add(query)
            yield query


def _share_segment(
    segment: FlightSegment, segments: dict[FlightSegment, FlightSegment]
) -> FlightSegment:
    shared = segments.setdefault(segment, segment)
    # Equal instants can have different local representations in provider output.
    if shared is segment or (
        shared.departure_at.tzinfo == segment.departure_at.tzinfo
        and shared.arrival_at.tzinfo == segment.arrival_at.tzinfo
        and shared.departure_at.fold == segment.departure_at.fold
        and shared.arrival_at.fold == segment.arrival_at.fold
    ):
        return shared
    return segment


class TicketSearch:
    def __init__(self, provider: FlightProvider, config: PlannerConfig) -> None:
        self.provider = provider
        self.config = config
        self._semaphore = asyncio.Semaphore(config.max_concurrent_queries)

    async def _search(
        self, query: FlightQuery, diagnostics: SearchDiagnostics
    ) -> FlightSearchResult | None:
        async with self._semaphore:
            diagnostics.queries_started += 1
            try:
                async with asyncio.timeout(self.config.query_timeout_seconds):
                    response = await self.provider.search(query)
                diagnostics.queries_finished += 1
                diagnostics.offers_received += len(response.offers)
                if not response.complete or len(response.offers) > query.limit:
                    diagnostics.queries_incomplete += 1
                return response
            except FlightProviderError, TimeoutError:
                diagnostics.queries_finished += 1
                diagnostics.queries_failed += 1
                return None
            except asyncio.CancelledError:
                diagnostics.queries_cancelled += 1
                raise
            except Exception:
                diagnostics.queries_finished += 1
                diagnostics.queries_failed += 1
                raise

    async def collect(
        self,
        queries: Iterable[FlightQuery],
        request: RouteRequest,
        diagnostics: SearchDiagnostics,
        *,
        now: datetime | None = None,
        selected_hubs: tuple[str, ...] = (),
        middle_pairs: Collection[tuple[str, str]] | None = None,
    ) -> tuple[TicketOffer, ...]:
        # The per-search offer budget remains shared by all dates of a city pair.
        counts: dict[tuple[str, str], int] = {}
        offers: list[TicketOffer] = []
        segments: dict[FlightSegment, FlightSegment] = {}
        calls = 0
        stopped = False

        async def consume(batch: Iterator[FlightQuery]) -> None:
            nonlocal calls, stopped
            while not stopped:
                # No await between claiming a query and reserving its budget.
                query = next(batch, None)
                if query is None:
                    return
                if calls >= self.config.max_provider_queries:
                    diagnostics.partial("provider_query_limit")
                    stopped = True
                    return
                calls += 1
                response = await self._search(query, diagnostics)
                root = (query.origin, query.destination)
                if response is None:
                    diagnostics.source_gap(
                        f"provider_unavailable:{query.origin}:{query.destination}"
                    )
                    continue
                diagnostics.warnings.extend(response.warnings)
                incomplete = not response.complete or len(response.offers) > query.limit
                if incomplete:
                    diagnostics.source_gap(
                        f"incomplete_provider:{query.origin}:{query.destination}"
                    )
                current = now or datetime.now(UTC)
                for offer in response.offers[: query.limit]:
                    rejection = offer_rejection(offer, query, request, current)
                    if rejection is not None:
                        diagnostics.rejected[rejection.value] += 1
                        if rejection is OfferRejection.CONTRACT:
                            diagnostics.source_gap("provider_contract_mismatch")
                        continue
                    if counts.get(root, 0) >= self.config.max_offers_per_search:
                        diagnostics.partial("offers_per_search_limit")
                        break
                    if len(offers) >= self.config.max_total_offers:
                        diagnostics.partial("total_offer_limit")
                        stopped = True
                        return
                    # Keep all distinct response occurrences, even identical offers.
                    shared = tuple(
                        _share_segment(segment, segments) for segment in offer.segments
                    )
                    if any(
                        old is not new
                        for old, new in zip(offer.segments, shared, strict=True)
                    ):
                        offer = offer.model_copy(update={"segments": shared})
                    offers.append(offer)
                    diagnostics.offers_accepted += 1
                    counts[root] = counts.get(root, 0) + 1
                await asyncio.sleep(0)

        async def collect_batch(batch: Iterator[FlightQuery]) -> None:
            async with asyncio.TaskGroup() as group:
                for _ in range(self.config.max_concurrent_queries):
                    group.create_task(consume(batch))

        await collect_batch(unique_queries(queries))
        if (
            diagnostics.within_budget
            and self.config.max_segments_for(request) == 3
            and len(selected_hubs) >= 2
        ):
            await collect_batch(
                middle_queries(
                    request,
                    selected_hubs,
                    offers,
                    self.config,
                    diagnostics,
                    self.provider
                    if isinstance(self.provider, DepartureTimezones)
                    else None,
                    middle_pairs,
                )
            )
        return tuple(offers)
