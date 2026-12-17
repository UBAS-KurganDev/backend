"""Lazy best-first search over shared, price-ordered ticket continuations."""

import asyncio
import heapq
from dataclasses import dataclass
from datetime import UTC, datetime
from decimal import Decimal
from time import monotonic

from ubas_backend.routing.candidates import CandidateBuilder, CandidateRejection
from ubas_backend.routing.config import PlannerConfig
from ubas_backend.routing.continuations import DepartureIndex, Departures, build_index
from ubas_backend.routing.diagnostics import SearchDiagnostics
from ubas_backend.routing.schemas import RankedRoute, RouteRequest, TicketOffer
from ubas_backend.routing.selection import CheapestResults


@dataclass(frozen=True, slots=True)
class Path:
    indices: tuple[int, ...]
    ticket_cost: Decimal
    remaining: int
    arrival: datetime | None


@dataclass(frozen=True, slots=True)
class Continuation:
    parent: Path
    departures: Departures
    position: int

    @property
    def pending(self) -> int:
        return len(self.departures.entries) - self.position


class Frontier:
    """One head per unfinished sequence of siblings, including the origin."""

    def __init__(self, config: PlannerConfig, diagnostics: SearchDiagnostics) -> None:
        self.config = config
        self.diagnostics = diagnostics
        self.heap: list[tuple[Decimal, int, int, Continuation]] = []

    def schedule(
        self,
        parent: Path,
        departures: Departures,
        start: int,
        threshold: Decimal,
    ) -> None:
        position = departures.next_after(start, parent.arrival)
        if position is None:
            return
        bound = parent.ticket_cost + departures.entries[position][0]
        cursor = Continuation(parent, departures, position)
        if bound > threshold:
            self.diagnostics.prune(cursor.pending)
            return
        if len(self.heap) >= self.config.max_frontier:
            self.diagnostics.partial("frontier_limit")
            return
        # On equal bounds visit deeper prefixes first. This does not rank results.
        self.diagnostics.frontier_pushes += 1
        heapq.heappush(
            self.heap,
            (bound, parent.remaining, self.diagnostics.frontier_pushes, cursor),
        )
        self.diagnostics.frontier_peak = max(
            self.diagnostics.frontier_peak, len(self.heap)
        )

    def pop(self, threshold: Decimal) -> tuple[Path, int] | None:
        if not self.heap:
            return None
        # A price proof takes precedence even when the last node spent the budget.
        if self.heap[0][0] > threshold:
            self.diagnostics.prune(sum(item[3].pending for item in self.heap))
            return None
        if self.diagnostics.search_nodes >= self.config.max_search_nodes:
            self.diagnostics.partial("search_node_limit")
            return None
        _, _, _, cursor = heapq.heappop(self.heap)
        self.diagnostics.frontier_pops += 1
        self.diagnostics.search_nodes += 1
        # Advance siblings even if this ticket fails the connection check.
        self.schedule(cursor.parent, cursor.departures, cursor.position + 1, threshold)
        return cursor.parent, cursor.departures.entries[cursor.position][1]


class RouteSearch:
    def __init__(self, config: PlannerConfig, builder: CandidateBuilder) -> None:
        self.config = config
        self.builder = builder

    async def run(
        self,
        offers: tuple[TicketOffer, ...],
        request: RouteRequest,
        diagnostics: SearchDiagnostics,
        now: datetime,
    ) -> tuple[RankedRoute, ...]:
        started = monotonic()
        try:
            index = await build_index(offers, request, self.builder, diagnostics, now)
        finally:
            diagnostics.index_build_seconds = monotonic() - started
        try:
            return await self._traverse(index, request, diagnostics, now, started)
        finally:
            diagnostics.route_search_seconds = (
                monotonic() - started - diagnostics.index_build_seconds
            )

    async def _traverse(
        self,
        index: DepartureIndex,
        request: RouteRequest,
        diagnostics: SearchDiagnostics,
        now: datetime,
        started: float,
    ) -> tuple[RankedRoute, ...]:
        results = CheapestResults()
        depth = self.config.max_segments_for(request)
        first = index.groups.get((request.origin, depth))
        if first is None:
            return ()
        frontier = Frontier(self.config, diagnostics)
        frontier.schedule(
            Path((), Decimal(0), depth, None), first, 0, results.threshold
        )

        while diagnostics.within_budget:
            head = frontier.pop(results.threshold)
            if head is None:
                break
            if diagnostics.search_nodes % 64 == 0:
                await asyncio.sleep(0)
            parent, i = head
            ticket = index.offers[i]
            diagnostics.continuations_checked += 1
            if parent.indices:
                last = index.offers[parent.indices[-1]].segments[-1]
                rejection = self.builder.connection_rejection(last, ticket.segments[0])
                if rejection is not None:
                    diagnostics.rejected[rejection.value] += 1
                    continue

            indices = (*parent.indices, i)
            end = ticket.segments[-1]
            target = end.destination.city_code
            if target == request.destination:
                if diagnostics.evaluated >= self.config.max_candidates:
                    diagnostics.partial("candidate_limit")
                    break
                self._evaluate(
                    index, indices, request, now, results, diagnostics, started
                )
                continue

            left = parent.remaining - len(ticket.segments)
            path = Path(
                indices,
                parent.ticket_cost + index.prices[i],
                left,
                end.arrival_at.astimezone(UTC),
            )
            diagnostics.paths_created += 1
            frontier.schedule(path, index.groups[target, left], 0, results.threshold)
        return results.routes

    def _evaluate(
        self,
        index: DepartureIndex,
        indices: tuple[int, ...],
        request: RouteRequest,
        now: datetime,
        results: CheapestResults,
        diagnostics: SearchDiagnostics,
        started: float,
    ) -> None:
        diagnostics.evaluated += 1
        candidate = self.builder.build(
            tuple(index.offers[j] for j in indices),
            request,
            now,
            indices,
            ticket_prices=tuple(index.prices[j] for j in indices),
        )
        if isinstance(candidate, CandidateRejection):
            diagnostics.rejected[candidate.value] += 1
            return
        results.add(candidate)
        diagnostics.routes_valid += 1
        if diagnostics.routes_valid == 1:
            diagnostics.time_to_first_route = monotonic() - started
        if diagnostics.routes_valid == 10:
            diagnostics.time_to_top_10 = monotonic() - started
