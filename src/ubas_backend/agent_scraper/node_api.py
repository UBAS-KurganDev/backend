"""Internal HTTP server that runs one scraper node per process."""

import argparse
import asyncio
import hmac
import logging
from collections.abc import AsyncIterator
from contextlib import asynccontextmanager
from ipaddress import IPv4Address
from typing import Annotated, cast

import httpx
import uvicorn
from fastapi import Depends, FastAPI, Header, HTTPException, Request
from pydantic import SecretStr

from ubas_backend.agent_scraper.config import Settings
from ubas_backend.agent_scraper.local_service import create_local_service
from ubas_backend.agent_scraper.models import CapturedOffers, SearchRequest
from ubas_backend.agent_scraper.nodes import SEARCH_PATH, TOKEN_HEADER
from ubas_backend.agent_scraper.ports import OfferService
from ubas_backend.agent_scraper.queue_service import consume, run_node
from ubas_backend.agent_scraper.scraper_agent import TransientScrapeError
from ubas_backend.routing.ports import FlightProviderError

logger = logging.getLogger(__name__)


def _cloud_host(settings: Settings, attribute: str) -> IPv4Address | None:
    if not settings.node_revision or not settings.node_token:
        return None
    try:
        response = httpx.get(
            "http://169.254.169.254/computeMetadata/v1/instance/attributes/"
            f"ubas-{attribute}-host",
            headers={"Metadata-Flavor": "Google"},
            timeout=2,
            trust_env=False,
        )
    except httpx.TransportError:
        logger.warning("scraper_metadata_unavailable")
        return None
    if response.status_code == 404:
        return None
    response.raise_for_status()
    host = IPv4Address(response.text.strip())
    if not host.is_private or host.is_loopback or host.is_link_local:
        raise ValueError("Expected private service host")
    return host


def cloud_queue_url(settings: Settings) -> str | None:
    host = _cloud_host(settings, "queue")
    if not host or not settings.node_token:
        return None
    key = settings.node_token.get_secret_value().encode()
    password = hmac.digest(key, f"ubas-scraper-v1:{host}".encode(), "sha256").hex()
    return f"postgresql://ubas_scraper:{password}@{host}:15432/ubas"


def cloud_cache_settings(settings: Settings) -> Settings:
    if settings.redis_url is not None or not settings.node_token:
        return settings
    try:
        host = _cloud_host(settings, "redis")
    except httpx.HTTPError, ValueError:
        logger.warning("scraper_cache_metadata_invalid")
        return settings
    if host is None:
        return settings
    key = settings.node_token.get_secret_value().encode()
    password = hmac.digest(key, f"ubas-redis-v1:{host}".encode(), "sha256").hex()
    url = SecretStr(f"redis://scraper:{password}@{host}:6379/0")
    return settings.model_copy(update={"redis_url": url})


async def _wait_for_disconnect(request: Request) -> None:
    while (await request.receive())["type"] != "http.disconnect":
        pass


def create_node_app(
    settings: Settings | None = None,
    service: OfferService | None = None,
    *,
    queue_url: str | None = None,
) -> FastAPI:
    """Build a node app; tests and benchmarks may inject an OfferService."""
    node_settings = settings or Settings()
    owns_service = service is None

    @asynccontextmanager
    async def lifespan(app: FastAPI) -> AsyncIterator[None]:
        logging.basicConfig(level=logging.INFO)
        app.state.service = (
            service if service is not None else create_local_service(node_settings)
        )
        try:
            async with asyncio.TaskGroup() as group:
                consumer = None
                if queue_url:
                    consumer = group.create_task(
                        consume(node_settings, app.state.service, queue_url)
                    )
                try:
                    yield
                finally:
                    if consumer:
                        consumer.cancel()
        finally:
            if owns_service:
                await cast("OfferService", app.state.service).aclose()

    app = FastAPI(title="UBAS Scraper Node", lifespan=lifespan)

    def authorize(
        token: Annotated[str | None, Header(alias=TOKEN_HEADER)] = None,
    ) -> None:
        expected = node_settings.node_token
        if expected is not None and token != expected.get_secret_value():
            raise HTTPException(status_code=401, detail="agent_node_unauthorized")

    @app.get("/healthz")
    async def healthz() -> dict[str, str]:
        health = {"status": "ok"}
        if queue_url:
            health["queue"] = "enabled"
        if node_settings.node_revision:
            health["revision"] = node_settings.node_revision
        return health

    @app.post(SEARCH_PATH, response_model=CapturedOffers)
    async def search(
        body: SearchRequest,
        http_request: Request,
        _: Annotated[None, Depends(authorize)] = None,
    ) -> CapturedOffers:
        active = cast("OfferService", http_request.app.state.service)
        search_task = asyncio.create_task(active.get_offers(body))
        disconnect = asyncio.create_task(_wait_for_disconnect(http_request))
        try:
            done, _pending = await asyncio.wait(
                (search_task, disconnect), return_when=asyncio.FIRST_COMPLETED
            )
            if search_task in done:
                return search_task.result()
            disconnect.result()
            raise HTTPException(status_code=499, detail="agent_client_disconnected")
        except TransientScrapeError as error:
            # The coordinator may retry the same pair on another node.
            raise HTTPException(status_code=503, detail=str(error)) from error
        except FlightProviderError as error:
            # Source rejected this pair/date; retrying cannot change that.
            raise HTTPException(status_code=422, detail=str(error)) from error

        finally:
            search_task.cancel()
            disconnect.cancel()
            await asyncio.gather(search_task, disconnect, return_exceptions=True)

    return app


def main() -> None:
    settings = Settings()
    parser = argparse.ArgumentParser(description="Run one agent.ru scraper node.")
    parser.add_argument("--host", default=settings.node_host)
    parser.add_argument("--port", type=int, default=settings.node_port)
    arguments = parser.parse_args()
    if settings.node_queue:
        asyncio.run(run_node(settings))
        return
    uvicorn.run(
        create_node_app(
            cloud_cache_settings(settings), queue_url=cloud_queue_url(settings)
        ),
        host=arguments.host,
        port=arguments.port,
        log_level="info",
    )


if __name__ == "__main__":
    main()
