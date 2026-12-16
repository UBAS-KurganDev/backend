"""Prepare the queue before restarting a worker that predates transfer modes."""

import asyncio
import os

from sqlalchemy import func, inspect, or_, update
from sqlalchemy.ext.asyncio import AsyncEngine

from ubas_backend.database import create_query_engine
from ubas_backend.query_manager.models import ACTIVE_STATUSES, RouteQueryRow


async def prepare_legacy_rollback(engine: AsyncEngine) -> None:
    async with engine.begin() as connection:
        if not await connection.run_sync(
            lambda sync_connection: inspect(sync_connection).has_table(
                RouteQueryRow.__tablename__
            )
        ):
            return

        payload = RouteQueryRow.request_json
        has_mode = payload["max_transfers"].as_string().is_not(None)
        active = RouteQueryRow.status.in_(ACTIVE_STATUSES)
        await connection.execute(
            update(RouteQueryRow)
            .where(active, has_mode)
            .values(
                status="failed",
                failure_code="release_rollback",
                failure_message="После отката сервера начните новый поиск.",
                failure_retryable=False,
                updated_at=func.clock_timestamp(),
                completed_at=func.clock_timestamp(),
                lease_token=None,
                lease_expires_at=None,
                progress_json=None,
            )
        )
        # An earlier writer may have persisted explicit nulls for legacy requests.
        await connection.execute(
            update(RouteQueryRow)
            .where(
                active,
                ~has_mode,
                or_(
                    payload.has_key("max_transfers"),
                    payload.has_key("accepted_window_days"),
                ),
            )
            .values(
                request_json=payload.delete_path(["max_transfers"]).delete_path(
                    ["accepted_window_days"]
                )
            )
        )


async def run() -> None:
    engine = create_query_engine(os.environ["UBAS_DATABASE_URL"])
    try:
        await prepare_legacy_rollback(engine)
    finally:
        await engine.dispose()


if __name__ == "__main__":
    asyncio.run(run())
