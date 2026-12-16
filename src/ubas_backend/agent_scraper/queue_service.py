"""Worker producer and independent pull-based scraper slots."""

import asyncio
import logging
import os
from uuid import uuid4

from ubas_backend.agent_scraper.config import Settings
from ubas_backend.agent_scraper.job_queue import Claim, JobQueue
from ubas_backend.agent_scraper.local_service import create_local_service
from ubas_backend.agent_scraper.models import CapturedOffers, SearchRequest
from ubas_backend.agent_scraper.ports import OfferService
from ubas_backend.agent_scraper.scraper_agent import TransientScrapeError
from ubas_backend.agent_scraper.service import FlightSearchService
from ubas_backend.database import create_query_engine, create_sessions
from ubas_backend.routing.ports import FlightProviderError

logger = logging.getLogger(__name__)


def create_queue_service(settings: Settings) -> FlightSearchService:
    engine = create_query_engine(os.environ["UBAS_DATABASE_URL"])
    queue = JobQueue(create_sessions(engine))

    async def scrape(request: SearchRequest, config: Settings) -> CapturedOffers:
        return await dispatch(queue, request, config)

    return FlightSearchService(
        settings=settings.model_copy(
            update={
                "max_concurrency": settings.node_queue_capacity,
                "max_attempts": 1,
            }
        ),
        scrape=scrape,
        close_scrape=engine.dispose,
    )


async def dispatch(
    queue: JobQueue, request: SearchRequest, settings: Settings
) -> CapturedOffers:
    job_id = uuid4()
    try:
        async with asyncio.timeout(settings.node_timeout_seconds):
            await queue.submit(
                job_id,
                request,
                settings.node_timeout_seconds,
                settings.node_max_attempts,
            )
            while True:
                await asyncio.sleep(0.25)
                result = await queue.poll(job_id)
                if result is not None:
                    return result
    except FlightProviderError:
        raise
    except TimeoutError as exc:
        raise FlightProviderError("agent_node_timeout") from exc
    except Exception as exc:
        raise FlightProviderError("agent_queue_unavailable") from exc
    finally:
        try:
            async with asyncio.timeout(2):
                await queue.remove(job_id)
        except Exception:
            logger.warning("scraper_job_cleanup_failed job=%s", job_id)


async def execute_claim(queue: JobQueue, claim: Claim, service: OfferService) -> None:
    async def capture() -> CapturedOffers:
        return await service.get_offers(SearchRequest.model_validate(claim.payload))

    task = asyncio.create_task(capture())
    try:
        while not task.done():
            await asyncio.wait([task], timeout=2)
            if not task.done() and not await queue.renew(claim):
                return
        try:
            result = task.result()
        except TransientScrapeError:
            await queue.fail(claim, transient=True)
        except Exception as error:
            logger.warning(
                "scraper_job_failed job=%s reason=%s", claim.id, type(error).__name__
            )
            await queue.fail(claim, transient=False)
        else:
            await queue.complete(claim, result)
    finally:
        task.cancel()
        await asyncio.gather(task, return_exceptions=True)


async def run_slot(queue: JobQueue, service: OfferService) -> None:
    while True:
        try:
            claim = await queue.claim()
            if claim is None:
                await asyncio.sleep(0.5)
            else:
                await execute_claim(queue, claim, service)
        except Exception as error:
            logger.warning("scraper_slot_error reason=%s", type(error).__name__)
            await asyncio.sleep(2)


async def run_node(settings: Settings) -> None:
    logging.basicConfig(level=logging.INFO)
    service = create_local_service(settings)
    try:
        await consume(settings, service, os.environ["UBAS_DATABASE_URL"])
    finally:
        await service.aclose()


async def consume(settings: Settings, service: OfferService, database_url: str) -> None:
    engine = create_query_engine(database_url)
    queue = JobQueue(create_sessions(engine))
    slots = (
        settings.http_max_concurrency
        if settings.transport == "http"
        else settings.max_concurrency
    )
    logger.info("scraper_queue_started slots=%d", slots)
    try:
        async with asyncio.TaskGroup() as group:
            for _ in range(slots):
                group.create_task(run_slot(queue, service))
    finally:
        await engine.dispose()
