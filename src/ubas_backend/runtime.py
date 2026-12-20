"""Composition root and deterministic cleanup for API and worker resources."""

import importlib
from contextlib import AsyncExitStack
from dataclasses import dataclass
from pathlib import Path
from typing import cast

from ubas_backend.database import create_query_engine, create_sessions
from ubas_backend.query_manager.repository import PostgresQueryRepository
from ubas_backend.query_manager.service import QueryManager
from ubas_backend.query_manager.worker import QueryWorker
from ubas_backend.routing.planner import RoutePlanner
from ubas_backend.routing.policy import RequestPolicy
from ubas_backend.routing.ports import (
    AsyncCloseable,
    CityDirectory,
    FlightProvider,
    TopologyRepository,
)
from ubas_backend.routing.storage import (
    SqliteCityRepository,
    SqliteGeographyRepository,
    SqliteTopologyRepository,
)
from ubas_backend.routing.tickets import RawTicketSearch
from ubas_backend.settings import Settings


def _load_provider(target: str) -> FlightProvider:
    module_name, separator, attribute = target.partition(":")
    if not separator or not module_name or not attribute:
        raise RuntimeError(
            "UBAS_FLIGHT_PROVIDER_FACTORY must use 'package.module:factory' format"
        )
    factory = getattr(importlib.import_module(module_name), attribute)
    if not callable(factory):
        raise RuntimeError("Configured flight provider factory is not callable")
    provider = factory()
    if not callable(getattr(provider, "search", None)):
        raise RuntimeError("Flight provider must implement search(FlightQuery)")
    return cast("FlightProvider", provider)


def create_planner(
    settings: Settings,
    resources: AsyncExitStack,
    *,
    provider: FlightProvider | None = None,
    topology: TopologyRepository | None = None,
) -> RoutePlanner:
    """Choose concrete repositories here; the planner depends only on protocols."""
    if provider is None:
        provider = _load_provider(settings.flight_provider_factory)
        if isinstance(provider, AsyncCloseable):
            resources.push_async_callback(provider.aclose)

    path = settings.catalog_path or Path("var/catalog.sqlite3")
    if topology is None:
        topology = SqliteTopologyRepository(path)
        resources.callback(topology.close)
    cities = SqliteCityRepository(path)
    resources.callback(cities.close)
    geography = SqliteGeographyRepository(path)
    resources.callback(geography.close)
    return RoutePlanner(
        flights=provider,
        topology=topology,
        cities=cities,
        config=settings.planner_config,
        geography=geography,
    )


@dataclass
class Runtime:
    manager: QueryManager
    worker: QueryWorker | None
    resources: AsyncExitStack
    cities: CityDirectory
    topology: TopologyRepository
    tickets: RawTicketSearch | None

    async def close(self) -> None:
        await self.resources.aclose()


async def create_runtime(settings: Settings, *, include_worker: bool) -> Runtime:
    resources = AsyncExitStack()
    try:
        engine = create_query_engine(settings.database_url)
        resources.push_async_callback(engine.dispose)
        async with engine.connect():
            pass
        repository = PostgresQueryRepository(
            create_sessions(engine),
            lease_duration=settings.worker_lease_duration,
            max_attempts=settings.worker_max_attempts,
        )
        geography = SqliteGeographyRepository(
            settings.catalog_path or Path("var/catalog.sqlite3")
        )
        resources.callback(geography.close)
        topology = SqliteTopologyRepository(
            settings.catalog_path or Path("var/catalog.sqlite3")
        )
        resources.callback(topology.close)
        manager = QueryManager(
            repository, RequestPolicy(settings.planner_config), geography
        )
        flights: FlightProvider | None = None
        if settings.flight_provider_factory:
            flights = _load_provider(settings.flight_provider_factory)
            if isinstance(flights, AsyncCloseable):
                resources.push_async_callback(flights.aclose)
        tickets = (
            RawTicketSearch(flights, settings.planner_config)
            if flights is not None
            else None
        )
        worker = None
        if include_worker:
            planner = create_planner(
                settings, resources, provider=flights, topology=topology
            )
            worker = QueryWorker(
                repository,
                planner,
                concurrency=settings.worker_concurrency,
                poll_interval=settings.worker_poll_interval,
                lease_duration=settings.worker_lease_duration,
                retry_delay=settings.worker_retry_delay,
                execution_timeout=settings.worker_execution_timeout,
            )
            resources.push_async_callback(worker.stop)
        cities = SqliteCityRepository(
            settings.catalog_path or Path("var/catalog.sqlite3")
        )
        resources.callback(cities.close)
        return Runtime(
            manager=manager,
            worker=worker,
            resources=resources,
            cities=cities,
            topology=topology,
            tickets=tickets,
        )
    except BaseException:
        await resources.aclose()
        raise
