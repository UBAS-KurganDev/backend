"""Queue integration on a disposable migrated PostgreSQL database."""

import asyncio
import os
import unittest
from datetime import timedelta
from unittest.mock import AsyncMock
from uuid import uuid4

from sqlalchemy import delete, func, make_url, select, update
from test_scraper_nodes import captured, node_settings, request

from ubas_backend.agent_scraper.job_queue import Job, JobQueue
from ubas_backend.agent_scraper.queue_service import (
    create_queue_service,
    dispatch,
    execute_claim,
    run_slot,
)
from ubas_backend.agent_scraper.scraper_agent import TransientScrapeError
from ubas_backend.database import create_query_engine, create_sessions
from ubas_backend.migrate import migrate_connection
from ubas_backend.routing.ports import FlightProviderError

URL = os.getenv("UBAS_TEST_DATABASE_URL")


@unittest.skipUnless(URL, "Set UBAS_TEST_DATABASE_URL for PostgreSQL checks")
class QueueTests(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        if not (make_url(URL).database or "").startswith("ubas_test_"):
            raise RuntimeError("Use a disposable ubas_test_* database")
        self.engine = create_query_engine(URL)
        self.addAsyncCleanup(self.engine.dispose)
        async with self.engine.begin() as conn:
            await conn.run_sync(migrate_connection)
            await conn.execute(delete(Job))
        self.queue = JobQueue(create_sessions(self.engine))
        with unittest.mock.patch.dict(os.environ, UBAS_DATABASE_URL=URL):
            self.service = create_queue_service(node_settings(node_queue=True))
        self.addAsyncCleanup(self.service.aclose)

    async def test_timeout_without_nodes_removes_job(self):
        with self.assertRaisesRegex(FlightProviderError, "agent_node_timeout"):
            await dispatch(
                self.queue, request(), node_settings(node_timeout_seconds=0.4)
            )
        async with self.engine.connect() as conn:
            self.assertIsNone(await conn.scalar(select(Job.id)))

    async def test_parallel_claim_and_stale_owner(self):

        key = uuid4()
        await self.queue.submit(key, request(), 30, 2)
        claims = await asyncio.gather(*(self.queue.claim() for _ in range(8)))
        (first,) = filter(None, claims)
        self.assertTrue(await self.queue.renew(first))
        async with self.engine.begin() as conn:
            await conn.execute(
                update(Job).values(available_at=func.now() - timedelta(seconds=1))
            )
        self.assertFalse(await self.queue.complete(first, captured()))
        second = await self.queue.claim()
        self.assertFalse(await self.queue.renew(first))
        self.assertFalse(await self.queue.fail(first, transient=False))
        self.assertTrue(await self.queue.complete(second, captured()))
        self.assertEqual(await self.queue.poll(key), captured())

    async def test_retry_and_cleanup(self):
        source = AsyncMock()
        source.get_offers.side_effect = [TransientScrapeError("busy"), captured()]
        slot = asyncio.create_task(run_slot(self.queue, source))
        try:
            self.assertEqual(await self.service.get_offers(request()), captured())
            self.assertEqual(source.get_offers.await_count, 2)
            self.assertEqual(await self.service.get_offers(request()), captured())
            self.assertEqual(source.get_offers.await_count, 2)
            async with self.engine.connect() as conn:
                self.assertIsNone(await conn.scalar(select(Job.id)))
        finally:
            slot.cancel()
            await asyncio.gather(slot, return_exceptions=True)

    async def test_cancel_stops_capture(self):
        started = asyncio.Event()
        stopped = asyncio.Event()

        async def block(_):
            started.set()
            try:
                await asyncio.Future()
            finally:
                stopped.set()

        source = AsyncMock()
        source.get_offers.side_effect = block
        producer = asyncio.create_task(self.service.get_offers(request()))
        async with asyncio.timeout(5):
            while (claim := await self.queue.claim()) is None:
                await asyncio.sleep(0.05)
            consumer = asyncio.create_task(execute_claim(self.queue, claim, source))
            await started.wait()
            producer.cancel()
            with self.assertRaises(asyncio.CancelledError):
                await producer
            await consumer
            self.assertTrue(stopped.is_set())

    async def test_terminal_failure(self):

        key = uuid4()
        await self.queue.submit(key, request(), 30, 1)
        claim = await self.queue.claim()
        await self.queue.fail(claim, transient=True)
        self.assertIsNone(await self.queue.claim())
        with self.assertRaises(FlightProviderError):
            await self.queue.poll(key)
