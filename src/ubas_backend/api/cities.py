"""Read-only endpoints over the city catalog."""

from typing import Annotated, cast

from fastapi import APIRouter, Depends, HTTPException, Path, Query, Request, status

from ubas_backend.routing.ports import CityDirectory, TopologyRepository
from ubas_backend.routing.schemas import CityProfile, Code

router = APIRouter(prefix="/cities", tags=["cities"])


def get_catalog(request: Request) -> CityDirectory:
    catalog = getattr(request.app.state, "cities", None)
    if catalog is None:
        raise HTTPException(
            status_code=status.HTTP_503_SERVICE_UNAVAILABLE,
            detail="City catalog is not configured.",
        )
    return cast("CityDirectory", catalog)


def get_topology(request: Request) -> TopologyRepository:
    topology = getattr(request.app.state, "topology", None)
    if topology is None:
        raise HTTPException(
            status_code=status.HTTP_503_SERVICE_UNAVAILABLE,
            detail="Topology is not configured.",
        )
    return cast("TopologyRepository", topology)


CatalogDep = Annotated[CityDirectory, Depends(get_catalog)]
TopologyDep = Annotated[TopologyRepository, Depends(get_topology)]


@router.get("", response_model=tuple[CityProfile, ...])
async def list_cities(
    catalog: CatalogDep,
    limit: Annotated[int, Query(ge=1, le=500)] = 100,
    offset: Annotated[int, Query(ge=0)] = 0,
    min_tourism_score: Annotated[float, Query(ge=0.0, le=100.0)] = 0,
    q: Annotated[str | None, Query(min_length=1, max_length=64)] = None,
) -> tuple[CityProfile, ...]:
    """List city profiles ordered by tourism score, best first."""

    return await catalog.list_by_tourism(
        limit=limit,
        offset=offset,
        min_tourism_score=min_tourism_score,
        query=q,
    )


@router.get("/{city_code}", response_model=CityProfile)
async def get_city(
    city_code: Annotated[str, Path(pattern=r"^[A-Z]{3}$")],
    catalog: CatalogDep,
) -> CityProfile:
    profiles = await catalog.get_many((city_code,))
    if not profiles:
        raise HTTPException(
            status_code=status.HTTP_404_NOT_FOUND, detail="City was not found."
        )
    return profiles[0]


@router.get("/{city_code}/connections", response_model=tuple[Code, ...])
async def city_connections(
    city_code: Annotated[str, Path(pattern=r"^[A-Z]{3}$")],
    topology: TopologyDep,
) -> tuple[Code, ...]:
    """Covered cities reachable from this city by known direct links."""

    return await topology.destinations((city_code,))
