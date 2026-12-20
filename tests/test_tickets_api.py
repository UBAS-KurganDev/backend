"""Debug endpoint returns raw provider offers for one city pair and date."""

import asyncio
import unittest
from datetime import date

import httpx
from planner_fixtures import offer, segment

from ubas_backend.main import create_app
from ubas_backend.routing.config import PlannerConfig
from ubas_backend.routing.ports import FlightProviderError
from ubas_backend.routing.schemas import FlightQuery, FlightSearchResult
from ubas_backend.routing.tickets import RawTicketSearch

BASE_PARAMS = {
    "origin": "MOW",
    "destination": "TYO",
    "date": "2027-06-01",
}


class Provider:
    """Records queries and replays one canned result, error or delay."""

    def __init__(self) -> None:
        self.queries: list[FlightQuery] = []
        self.result = FlightSearchResult(
            offers=(offer("raw", (segment("MOW", "TYO"),)),),
            complete=False,
            warnings=("incomplete_provider",),
        )
        self.error: FlightProviderError | None = None
        self.delay = 0.0

    async def search(self, query: FlightQuery) -> FlightSearchResult:
        self.queries.append(query)
        if self.delay:
            await asyncio.sleep(self.delay)
        if self.error is not None:
            raise self.error
        return self.result


class TicketsApiTests(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self) -> None:
        self.provider = Provider()
        self.app = create_app()
        self.app.state.tickets = RawTicketSearch(
            self.provider,
            PlannerConfig(max_offers_per_query=7, query_timeout_seconds=0.05),
        )
        self.client = httpx.AsyncClient(
            transport=httpx.ASGITransport(app=self.app), base_url="http://test"
        )
        self.addAsyncCleanup(self.client.aclose)

    async def test_raw_offers_and_query_are_forwarded_unchanged(self) -> None:
        """The endpoint returns provider offers verbatim and builds one MVP query."""

        response = await self.client.get("/api/v1/tickets", params=BASE_PARAMS)

        self.assertEqual(response.status_code, 200)
        body = response.json()
        self.assertFalse(body["complete"])
        self.assertEqual(body["warnings"], ["incomplete_provider"])
        self.assertEqual(body["offers"][0]["offer_id"], "raw")
        query = self.provider.queries[0]
        self.assertEqual(query.origin, "MOW")
        self.assertEqual(query.destination, "TYO")
        self.assertEqual(query.departure_date, date(2027, 6, 1))
        self.assertEqual(query.passengers, 1)
        self.assertEqual(query.currency, "RUB")
        self.assertEqual(query.limit, 7)
        self.assertEqual(query.max_segments, 1)

    async def test_max_segments_and_limit_are_forwarded(self) -> None:
        """A caller can ask for connecting tickets and cap the offer count."""

        response = await self.client.get(
            "/api/v1/tickets",
            params=BASE_PARAMS | {"max_segments": "2", "limit": "3"},
        )

        self.assertEqual(response.status_code, 200)
        query = self.provider.queries[0]
        self.assertEqual(query.max_segments, 2)
        self.assertEqual(query.limit, 3)

        capped = await self.client.get(
            "/api/v1/tickets", params=BASE_PARAMS | {"limit": "200"}
        )
        self.assertEqual(capped.status_code, 200)
        self.assertEqual(self.provider.queries[1].limit, 7)

    async def test_invalid_input_is_rejected(self) -> None:
        """Codes, dates and segment bounds are validated before the provider call."""

        cases = (
            {"origin": "mow"},
            {"destination": "MOW"},
            {"date": "tomorrow"},
            {"max_segments": "0"},
            {"max_segments": "5"},
        )
        for overrides in cases:
            with self.subTest(overrides=overrides):
                response = await self.client.get(
                    "/api/v1/tickets", params=BASE_PARAMS | overrides
                )
                self.assertEqual(response.status_code, 422)
        self.assertEqual(self.provider.queries, [])

    async def test_missing_provider_returns_503(self) -> None:
        """Without a configured provider the endpoint reports unavailability."""

        self.app.state.tickets = None

        response = await self.client.get("/api/v1/tickets", params=BASE_PARAMS)

        self.assertEqual(response.status_code, 503)

    async def test_provider_error_and_timeout_are_reported(self) -> None:
        """Upstream failures are not disguised as an empty successful search."""

        self.provider.error = FlightProviderError("agent_unsupported_city")
        failed = await self.client.get("/api/v1/tickets", params=BASE_PARAMS)
        self.assertEqual(failed.status_code, 502)

        self.provider.error = None
        self.provider.delay = 0.2
        timed_out = await self.client.get("/api/v1/tickets", params=BASE_PARAMS)
        self.assertEqual(timed_out.status_code, 504)


if __name__ == "__main__":
    unittest.main()
