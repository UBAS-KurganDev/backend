"""Build the in-process source service used by workers and scraper nodes."""

from ubas_backend.agent_scraper.config import Settings
from ubas_backend.agent_scraper.http_transport import HttpTransport
from ubas_backend.agent_scraper.service import FlightSearchService


def create_local_service(settings: Settings) -> FlightSearchService:
    """Use direct HTTP with bounded Chromium fallback when configured."""
    if settings.transport == "http":
        transport = HttpTransport(fallback_max_concurrency=settings.max_concurrency)
        http_settings = settings.model_copy(
            update={"max_concurrency": settings.http_max_concurrency}
        )
        return FlightSearchService(
            settings=http_settings,
            scrape=transport.scrape,
            close_scrape=transport.aclose,
        )
    return FlightSearchService(settings=settings)
