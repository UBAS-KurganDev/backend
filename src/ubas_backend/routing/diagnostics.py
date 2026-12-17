"""Per-search diagnostics owned by one planner invocation."""

import asyncio
import json
import logging
from collections import Counter
from collections.abc import Awaitable, Callable
from contextvars import ContextVar
from dataclasses import dataclass, field
from time import monotonic
from uuid import uuid4

query_context: ContextVar[str | None] = ContextVar("query_id", default=None)
logger = logging.getLogger(__name__)


@dataclass(frozen=True, slots=True)
class SearchProgress:
    phase: str
    queries_planned: int
    queries_started: int
    queries_finished: int
    queries_active: int
    queries_failed: int
    offers_received: int


type ProgressSink = Callable[[SearchProgress], Awaitable[None]]


@dataclass
class SearchDiagnostics:
    rejected: Counter[str] = field(default_factory=Counter)
    warnings: list[str] = field(default_factory=list)
    budget_failure: str | None = None
    source_failure: str | None = None
    evaluated: int = 0
    search_id: str = field(default_factory=lambda: uuid4().hex)
    started_at: float = field(default_factory=monotonic)
    phase: str = "preparation"
    queries_planned: int = 0
    queries_started: int = 0
    queries_finished: int = 0
    queries_failed: int = 0
    middle_queries_planned: int = 0
    middle_queries_skipped: int = 0
    queries_cancelled: int = 0
    queries_incomplete: int = 0
    offers_received: int = 0
    offers_accepted: int = 0
    search_nodes: int = 0
    routes_valid: int = 0
    frontier_peak: int = 0
    frontier_pushes: int = 0
    frontier_pops: int = 0
    paths_created: int = 0
    continuations_checked: int = 0
    continuations_pruned: int = 0
    index_build_seconds: float = 0.0
    route_search_seconds: float = 0.0
    time_to_first_route: float | None = None
    time_to_top_10: float | None = None

    def log(self, outcome: str) -> None:
        logger.info(
            "planner_progress %s",
            json.dumps(
                {
                    "search_id": self.search_id,
                    "query_id": query_context.get(),
                    "outcome": outcome,
                    "phase": self.phase,
                    "elapsed_seconds": round(monotonic() - self.started_at, 3),
                    "queries_planned": self.queries_planned,
                    "middle_queries_planned": self.middle_queries_planned,
                    "middle_queries_skipped": self.middle_queries_skipped,
                    "queries_started": self.queries_started,
                    "queries_finished": self.queries_finished,
                    "queries_failed": self.queries_failed,
                    "queries_cancelled": self.queries_cancelled,
                    "queries_incomplete": self.queries_incomplete,
                    "queries_active": self.queries_started
                    - self.queries_finished
                    - self.queries_cancelled,
                    "offers_received": self.offers_received,
                    "offers_accepted": self.offers_accepted,
                    "search_nodes": self.search_nodes,
                    "evaluated_candidates": self.evaluated,
                    "routes_valid": self.routes_valid,
                    "frontier_peak": self.frontier_peak,
                    "frontier_pushes": self.frontier_pushes,
                    "frontier_pops": self.frontier_pops,
                    "paths_created": self.paths_created,
                    "continuations_checked": self.continuations_checked,
                    "continuations_pruned": self.continuations_pruned,
                    "index_build_seconds": self.index_build_seconds,
                    "route_search_seconds": self.route_search_seconds,
                    "time_to_first_route": self.time_to_first_route,
                    "time_to_top_10": self.time_to_top_10,
                    "rejected": dict(self.rejected),
                    "warnings": dict(Counter(self.warnings)),
                }
            ),
        )

    def snapshot(self) -> SearchProgress:
        return SearchProgress(
            phase=self.phase,
            queries_planned=self.queries_planned,
            queries_started=self.queries_started,
            queries_finished=self.queries_finished,
            queries_active=max(
                0,
                self.queries_started - self.queries_finished - self.queries_cancelled,
            ),
            queries_failed=self.queries_failed,
            offers_received=self.offers_received,
        )

    async def publish(self, sink: ProgressSink | None) -> None:
        if sink is None:
            return
        try:
            await sink(self.snapshot())
        except asyncio.CancelledError:
            raise
        except Exception:
            logger.exception("Could not persist planner progress")

    async def report_progress(self, sink: ProgressSink | None = None) -> None:
        while True:
            self.log("running")
            await self.publish(sink)
            await asyncio.sleep(5)

    @property
    def within_budget(self) -> bool:
        return self.budget_failure is None

    @property
    def source_complete(self) -> bool:
        return self.source_failure is None

    @property
    def complete(self) -> bool:
        return self.within_budget and self.source_complete

    def prune(self, positions: int) -> None:
        self.continuations_pruned += positions
        self.rejected["price_bound"] += positions

    def source_gap(self, message: str) -> None:
        self.source_failure = self.source_failure or message
        self.warnings.append(message)

    def partial(self, message: str) -> None:
        self.budget_failure = self.budget_failure or message
        self.warnings.append(message)
