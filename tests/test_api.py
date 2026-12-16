"""HTTP boundary regressions, driven directly through ASGI."""

import json
import os
import unittest
from datetime import UTC, datetime, timedelta
from unittest.mock import AsyncMock, patch
from uuid import uuid4

from ubas_backend.main import create_app
from ubas_backend.query_manager.ports import QueryRepository
from ubas_backend.query_manager.schemas import SubmitQueryResponse
from ubas_backend.query_manager.service import QueryManager
from ubas_backend.routing.config import PlannerConfig, SearchDateLimits
from ubas_backend.routing.policy import RequestPolicy
from ubas_backend.settings import Settings


class ApiTests(unittest.IsolatedAsyncioTestCase):
    async def request(
        self, *, path="", method="POST", headers=(), payload=None, config=None
    ):
        app = create_app()
        repo = AsyncMock(spec=QueryRepository)
        repo.submit.return_value = SubmitQueryResponse(
            query_id=uuid4(), status="queued", reused=False
        )
        app.state.query_manager = QueryManager(
            repo, RequestPolicy(config or PlannerConfig())
        )
        body = json.dumps(payload).encode() if payload is not None else b""
        path = "/api/v1/queries" + path
        scope = {
            "type": "http",
            "asgi": {"version": "3.0"},
            "http_version": "1.1",
            "method": method,
            "scheme": "http",
            "path": path,
            "raw_path": path.encode(),
            "query_string": b"",
            "root_path": "",
            "headers": [(b"content-type", b"application/json"), *headers],
            "server": ("localhost", 8000),
            "client": ("localhost", 123),
        }
        messages = []

        async def receive():
            return {"type": "http.request", "body": body, "more_body": False}

        async def send(message):
            messages.append(message)

        await app(scope, receive, send)
        status = next(
            m["status"] for m in messages if m["type"] == "http.response.start"
        )
        result = next(m["body"] for m in messages if m["type"] == "http.response.body")
        return status, json.loads(result), repo

    async def post(self, *, key=None, days=4, config=None, **fields):
        start = datetime.now(UTC).date() + timedelta(days=2)
        headers = [] if key is None else [(b"idempotency-key", key.encode())]
        return await self.request(
            headers=headers,
            payload={
                "origin": "MOW",
                "destination": "TYO",
                "date_from": start.isoformat(),
                "date_to": (start + timedelta(days=days - 1)).isoformat(),
                **fields,
            },
            config=config,
        )

    async def assert_rejected(self, **fields):
        status, _, repo = await self.post(**fields)
        self.assertEqual(status, 422)
        repo.submit.assert_not_called()

    async def test_empty_idempotency_key_is_422(self):
        await self.assert_rejected(key="")

    async def test_excessive_date_range_is_422_before_enqueue(self):
        await self.assert_rejected(days=31)

    async def test_unconfigured_currency_is_422(self):
        await self.assert_rejected(currency="USD")

    async def test_transfer_mode_sets_the_inclusive_window_and_reaches_the_queue(self):
        for mode, days in [(1, 25), (2, 15)]:
            with self.subTest(mode=mode):
                status, _, repo = await self.post(max_transfers=mode, days=days)
                self.assertEqual(status, 202)
                repo.submit.assert_awaited_once()
                self.assertEqual(
                    repo.submit.call_args.args[0].request.max_transfers, mode
                )
                self.assertEqual(
                    repo.submit.call_args.args[0].request.accepted_window_days, days
                )
                await self.assert_rejected(max_transfers=mode, days=days + 1)

    async def test_invalid_modes_are_rejected_before_enqueue(self):
        for mode in (0, 3, True, "2"):
            with self.subTest(mode=mode):
                await self.assert_rejected(max_transfers=mode)

    async def test_date_limits_match_the_config_used_for_validation(self):
        limits = SearchDateLimits(one_transfer_max_days=12, two_transfers_max_days=3)
        config = PlannerConfig(search_date_limits=limits)
        status, body, repo = await self.request(
            method="GET", path="/date-limits", config=config
        )
        self.assertEqual(status, 200)
        self.assertEqual(body, limits.model_dump())
        repo.submit.assert_not_called()
        await self.assert_rejected(max_transfers=2, days=4, config=config)

    def test_embedded_worker_loads_catalog_but_migrations_do_not_require_it(self):
        with patch.dict(
            os.environ,
            {
                "UBAS_DATABASE_URL": "postgresql://unused",
                "UBAS_CATALOG_PATH": "./catalog.sqlite3",
                "UBAS_EMBEDDED_WORKER": "true",
                "UBAS_FLIGHT_PROVIDER_FACTORY": "module:factory",
            },
            clear=True,
        ):
            self.assertIsNotNone(
                Settings.from_environment(need_planner=None).catalog_path
            )
            self.assertIsNotNone(
                Settings.from_environment(need_planner=False).catalog_path
            )
