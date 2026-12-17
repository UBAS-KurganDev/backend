"""Shared, price-ordered departures for each city and remaining flight count."""

import asyncio
from collections import defaultdict
from dataclasses import dataclass
from datetime import UTC, datetime
from decimal import Decimal
from heapq import merge

from ubas_backend.routing.candidates import (
    CandidateBuilder,
    CandidateRejection,
    local_date,
)
from ubas_backend.routing.diagnostics import SearchDiagnostics
from ubas_backend.routing.schemas import RouteRequest, TicketOffer

type Entry = tuple[Decimal, int]  # Lower bound including this ticket, occurrence.

_BATCH = 2048
_EARLIEST = datetime.min.replace(tzinfo=UTC)


@dataclass(slots=True)
class Departures:
    entries: list[Entry]
    _latest: list[datetime]

    @classmethod
    async def create(
        cls, entries: list[Entry], offers: tuple[TicketOffer, ...]
    ) -> Departures:
        # Keep even a large origin bucket interruptible during sorting.
        if len(entries) <= _BATCH:
            entries.sort()
        else:
            chunks = []
            for start in range(0, len(entries), _BATCH):
                chunks.append(sorted(entries[start : start + _BATCH]))
                await asyncio.sleep(0)
            for i, entry in enumerate(merge(*chunks)):
                entries[i] = entry
                if i % _BATCH == 0:
                    await asyncio.sleep(0)
            del chunks

        size = 1 << (len(entries) - 1).bit_length()
        latest = [_EARLIEST] * (2 * size)
        for i, (_, index) in enumerate(entries):
            latest[size + i] = offers[index].segments[0].departure_at.astimezone(UTC)
            if i % _BATCH == _BATCH - 1:
                await asyncio.sleep(0)
        for node in range(size - 1, 0, -1):
            latest[node] = max(latest[2 * node], latest[2 * node + 1])
            if node % _BATCH == 0:
                await asyncio.sleep(0)
        return cls(entries, latest)

    def next_after(self, start: int, arrival: datetime | None) -> int | None:
        """First position >= start departing strictly after arrival, in O(log N)."""
        if start >= len(self.entries):
            return None
        if arrival is None:
            return start
        size = len(self._latest) // 2
        node = size + start
        # Ascend past exhausted right subtrees, then inspect the next sibling.
        while self._latest[node] <= arrival:
            while node > 1 and node % 2:
                node //= 2
            if node == 1:
                return None
            node += 1
        # This subtree has a suitable flight. Prefer the cheaper left half.
        while node < size:
            node *= 2
            if self._latest[node] <= arrival:
                node += 1
        return node - size


def ticket_rejection(
    ticket: TicketOffer, request: RouteRequest, builder: CandidateBuilder, now: datetime
) -> CandidateRejection | None:
    first, last = ticket.segments[0], ticket.segments[-1]
    if first.origin.city_code == request.origin:
        if first.departure_at.astimezone(UTC) <= now:
            return CandidateRejection.PAST
        if not request.date_from <= local_date(first).date() <= request.date_to:
            return CandidateRejection.DATES
    if last.destination.city_code == request.destination and not (
        request.date_from <= local_date(last, arrival=True).date() <= request.date_to
    ):
        return CandidateRejection.DATES
    for left, right in zip(ticket.segments, ticket.segments[1:], strict=False):
        rejection = builder.connection_rejection(left, right)
        if rejection is not None:
            return rejection
    return None


@dataclass(slots=True)
class DepartureIndex:
    offers: tuple[TicketOffer, ...]
    prices: list[Decimal]
    groups: dict[tuple[str, int], Departures]


async def build_index(
    offers: tuple[TicketOffer, ...],
    request: RouteRequest,
    builder: CandidateBuilder,
    diagnostics: SearchDiagnostics,
    now: datetime,
) -> DepartureIndex:
    depth = builder.config.max_segments_for(request)
    prices: list[Decimal] = []
    outgoing: dict[str, list[int]] = defaultdict(list)
    edges: dict[str, set[tuple[str, int]]] = defaultdict(set)
    for i, ticket in enumerate(offers):
        if i % _BATCH == 0:
            await asyncio.sleep(0)
        prices.append(builder.costs.ticket_amount(ticket))
        rejection = ticket_rejection(ticket, request, builder, now)
        if rejection is not None:
            diagnostics.rejected[rejection.value] += 1
            continue
        origin = ticket.segments[0].origin.city_code
        target = ticket.segments[-1].destination.city_code
        outgoing[origin].append(i)
        edges[origin].add((target, len(ticket.segments)))

    # Only materialize buckets reachable by a prefix, ignoring its schedule.
    needed: list[set[str]] = [set() for _ in range(depth + 1)]
    needed[depth].add(request.origin)
    for remaining in range(depth, 1, -1):
        for city in needed[remaining]:
            for target, size in edges[city]:
                if size < remaining and target != request.destination:
                    needed[remaining - size].add(target)

    # The first entry in a smaller bucket is D[r][city]. Its minimum
    # ignores the time of the incoming flight and all visa costs.
    groups: dict[tuple[str, int], Departures] = {}
    processed = 0
    for remaining in range(1, depth + 1):
        for city in needed[remaining]:
            entries: list[Entry] = []
            for i in outgoing[city]:
                processed += 1
                if processed % _BATCH == 0:
                    await asyncio.sleep(0)
                ticket = offers[i]
                left = remaining - len(ticket.segments)
                if left < 0:
                    continue
                target = ticket.segments[-1].destination.city_code
                bound = prices[i]
                if target != request.destination:
                    tail = groups.get((target, left))
                    if tail is None:
                        diagnostics.rejected["unreachable_destination"] += 1
                        continue
                    bound += tail.entries[0][0]
                entries.append((bound, i))
            if entries:
                groups[city, remaining] = await Departures.create(entries, offers)
    return DepartureIndex(offers, prices, groups)
