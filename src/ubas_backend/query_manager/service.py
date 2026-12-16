"""Application service: validate requests and delegate durable operations."""

from uuid import UUID

from ubas_backend.query_manager.ports import QueryRepository
from ubas_backend.query_manager.schemas import (
    GetQueryResponse,
    QueryResult,
    SubmitQueryRequest,
    SubmitQueryResponse,
)
from ubas_backend.routing.config import SearchDateLimits
from ubas_backend.routing.policy import InvalidRouteRequest, RequestPolicy
from ubas_backend.routing.ports import CityGeography


class QueryManager:
    def __init__(
        self,
        repository: QueryRepository,
        policy: RequestPolicy,
        geography: CityGeography | None = None,
    ) -> None:
        self._repository = repository
        self._policy = policy
        self._geography = geography

    @property
    def search_date_limits(self) -> SearchDateLimits:
        return self._policy.config.search_date_limits

    async def submit_query(self, request: SubmitQueryRequest) -> SubmitQueryResponse:
        route = request.request
        key = request.idempotency_key
        if key is not None:
            # submit() rechecks the key in case a concurrent request reserves it.
            existing = await self._repository.find_by_key(key, route)
            if existing is not None:
                return existing

        if route.max_transfers is not None:
            route = route.model_copy(
                update={
                    "accepted_window_days": self._policy.window_days(
                        route.max_transfers
                    )
                }
            )
            request = request.model_copy(update={"request": route})
        self._policy.validate(route)
        if self._geography is not None:
            zone = await self._geography.timezone(route.origin)
            if zone is None:
                raise InvalidRouteRequest("Unknown origin city timezone.")
            self._policy.validate(route, origin_timezone=zone)
        return await self._repository.submit(request)

    async def get_query(self, query_id: UUID) -> GetQueryResponse:
        return await self._repository.get(query_id)

    async def get_query_result(self, query_id: UUID) -> QueryResult:
        return await self._repository.get_result(query_id)
