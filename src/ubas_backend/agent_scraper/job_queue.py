"""Short PostgreSQL transactions for airport-pair jobs."""

from dataclasses import dataclass
from datetime import datetime, timedelta
from typing import Any
from uuid import UUID, uuid4

from sqlalchemy import DateTime, Text, delete, func, insert, select, update
from sqlalchemy.dialects.postgresql import JSONB
from sqlalchemy.orm import Mapped, mapped_column

from ubas_backend.agent_scraper.models import CapturedOffers, SearchRequest
from ubas_backend.database import SessionFactory
from ubas_backend.query_manager.models import QueryBase
from ubas_backend.routing.ports import FlightProviderError

LEASE = timedelta(seconds=15)


class Job(QueryBase):
    __tablename__ = "scraper_jobs"

    id: Mapped[UUID] = mapped_column(primary_key=True)
    request: Mapped[dict[str, Any]] = mapped_column(JSONB)
    result: Mapped[dict[str, Any] | None] = mapped_column(JSONB)
    error: Mapped[str | None] = mapped_column(Text)
    attempt: Mapped[int]
    limit_attempts: Mapped[int]
    token: Mapped[UUID | None]
    available_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), index=True)
    expires_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), index=True)


@dataclass(frozen=True)
class Claim:
    id: UUID
    token: UUID
    payload: dict[str, Any]
    can_retry: bool


class JobQueue:
    def __init__(self, sessions: SessionFactory) -> None:
        self.sessions = sessions

    async def submit(
        self, job_id: UUID, request: SearchRequest, timeout: float, attempts: int
    ) -> None:
        now = func.clock_timestamp()
        async with self.sessions.begin() as session:
            await session.execute(delete(Job).where(Job.expires_at <= now))
            await session.execute(
                insert(Job).values(
                    id=job_id,
                    request=request.model_dump(mode="json"),
                    available_at=now,
                    expires_at=now + timedelta(seconds=timeout),
                    attempt=0,
                    limit_attempts=attempts,
                )
            )

    async def remove(self, job_id: UUID) -> None:
        async with self.sessions.begin() as session:
            await session.execute(delete(Job).where(Job.id == job_id))

    async def poll(self, job_id: UUID) -> CapturedOffers | None:
        now = func.clock_timestamp()
        async with self.sessions() as session:
            row = (
                await session.execute(
                    select(
                        Job.result,
                        Job.error,
                        (
                            (Job.attempt >= Job.limit_attempts)
                            & (Job.available_at <= now)
                        ).label("exhausted"),
                    ).where(Job.id == job_id, Job.expires_at > now)
                )
            ).one_or_none()
        if row is None:
            raise FlightProviderError("agent_node_timeout")
        if row.error:
            raise FlightProviderError(row.error)
        if row.result is not None:
            return CapturedOffers.model_validate(row.result)
        if row.exhausted:
            raise FlightProviderError("agent_node_attempts_exhausted")
        return None

    async def claim(self) -> Claim | None:
        now = func.clock_timestamp()
        candidate = (
            select(Job.id)
            .where(
                Job.available_at <= now,
                Job.expires_at > now,
                Job.attempt < Job.limit_attempts,
                Job.result.is_(None),
                Job.error.is_(None),
            )
            .order_by(Job.available_at, Job.id)
            .limit(1)
            .with_for_update(skip_locked=True)
            .scalar_subquery()
        )
        token = uuid4()
        async with self.sessions.begin() as session:
            row = (
                await session.execute(
                    update(Job)
                    .where(Job.id == candidate)
                    .values(
                        token=token, available_at=now + LEASE, attempt=Job.attempt + 1
                    )
                    .returning(Job.id, Job.request, Job.attempt, Job.limit_attempts)
                    .execution_options(synchronize_session=False)
                )
            ).one_or_none()
            if row is None:
                return None
            return Claim(row.id, token, row.request, row.attempt < row.limit_attempts)

    async def _owned_update(self, claim: Claim, **values: Any) -> bool:
        now = func.clock_timestamp()
        async with self.sessions.begin() as session:
            return (
                await session.scalar(
                    update(Job)
                    .where(
                        Job.id == claim.id,
                        Job.token == claim.token,
                        Job.available_at > now,
                        Job.expires_at > now,
                    )
                    .values(**values)
                    .returning(Job.id)
                )
                is not None
            )

    async def renew(self, claim: Claim) -> bool:
        return await self._owned_update(
            claim, available_at=func.clock_timestamp() + LEASE
        )

    async def complete(self, claim: Claim, result: CapturedOffers) -> bool:
        return await self._owned_update(
            claim, token=None, result=result.model_dump(mode="json")
        )

    async def fail(self, claim: Claim, *, transient: bool) -> bool:
        if transient and claim.can_retry:
            return await self._owned_update(
                claim, token=None, available_at=func.clock_timestamp()
            )
        return await self._owned_update(claim, token=None, error="agent_node_failed")
