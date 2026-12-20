from datetime import date
from typing import Annotated, cast

from fastapi import APIRouter, Depends, HTTPException, Query, Request, status

from ubas_backend.routing.ports import FlightProviderError
from ubas_backend.routing.schemas import FlightSearchResult
from ubas_backend.routing.tickets import RawTicketSearch

router = APIRouter(prefix="/tickets", tags=["tickets"])

CodeQuery = Annotated[str, Query(pattern=r"^[A-Z]{3}$")]


def get_ticket_search(request: Request) -> RawTicketSearch:
    search = getattr(request.app.state, "tickets", None)
    if search is None:
        raise HTTPException(
            status_code=status.HTTP_503_SERVICE_UNAVAILABLE,
            detail="Flight provider is not configured.",
        )
    return cast("RawTicketSearch", search)


TicketSearchDep = Annotated[RawTicketSearch, Depends(get_ticket_search)]


@router.get("", response_model=FlightSearchResult)
async def search_tickets(
    search: TicketSearchDep,
    origin: CodeQuery,
    destination: CodeQuery,
    departure_date: Annotated[date, Query(alias="date")],
    max_segments: Annotated[int, Query(ge=1, le=4)] = 1,
    limit: Annotated[int | None, Query(ge=1, le=200)] = None,
) -> FlightSearchResult:
    """Return provider offers as-is; planner filters and scores are not applied."""

    if origin == destination:
        raise HTTPException(
            status_code=status.HTTP_422_UNPROCESSABLE_CONTENT,
            detail="Origin and destination must differ.",
        )
    try:
        return await search.search(
            origin,
            destination,
            departure_date,
            max_segments=max_segments,
            limit=limit,
        )
    except FlightProviderError as error:
        raise HTTPException(
            status_code=status.HTTP_502_BAD_GATEWAY,
            detail=f"Flight provider failed: {error}",
        ) from error
    except TimeoutError as error:
        raise HTTPException(
            status_code=status.HTTP_504_GATEWAY_TIMEOUT,
            detail="Flight provider timed out.",
        ) from error
