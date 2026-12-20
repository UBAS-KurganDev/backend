import asyncio
from datetime import date

from ubas_backend.routing.config import PlannerConfig
from ubas_backend.routing.ports import FlightProvider
from ubas_backend.routing.schemas import FlightQuery, FlightSearchResult


class RawTicketSearch:
    def __init__(self, provider: FlightProvider, config: PlannerConfig) -> None:
        self.provider = provider
        self.config = config

    async def search(
        self,
        origin: str,
        destination: str,
        departure_date: date,
        *,
        max_segments: int = 1,
        limit: int | None = None,
    ) -> FlightSearchResult:
        query = FlightQuery(
            origin=origin,
            destination=destination,
            departure_date=departure_date,
            passengers=1,
            currency="RUB",
            limit=min(
                limit or self.config.max_offers_per_query,
                self.config.max_offers_per_query,
            ),
            max_segments=max_segments,
        )
        async with asyncio.timeout(self.config.query_timeout_seconds):
            return await self.provider.search(query)
