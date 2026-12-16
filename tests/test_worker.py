"""Regression scenarios for lifecycle failures; no database or network required."""

import asyncio
import unittest
from datetime import UTC, date, datetime, timedelta
from unittest.mock import AsyncMock
from uuid import uuid4

from ubas_backend.query_manager.ports import ClaimedQuery, QueryRepository
from ubas_backend.query_manager.worker import QueryWorker
from ubas_backend.routing.diagnostics import SearchDiagnostics, SearchProgress
from ubas_backend.routing.planner import IncompleteSearchError
from ubas_backend.routing.policy import InvalidRouteRequest
from ubas_backend.routing.schemas import PlanResult, RouteRequest


def claimed_query() -> ClaimedQuery:
    return ClaimedQuery(
        query_id=uuid4(),
        request=RouteRequest(
            origin="MOW",
            destination="TYO",
            date_from=date(2027, 6, 1),
            date_to=date(2027, 6, 4),
        ),
        lease_token=uuid4(),
        attempt=1,
        max_attempts=3,
        lease_expires_at=datetime.now(UTC) + timedelta(seconds=1),
    )


def empty_result() -> PlanResult:
    return PlanResult(
        routes=(),
        searched_cities=(),
        evaluated_candidates=0,
        rejected={},
        complete=True,
        warnings=(),
        generated_at=datetime.now(UTC),
    )


class WorkerTests(unittest.IsolatedAsyncioTestCase):
    def setUp(self) -> None:
        self.repo = AsyncMock(spec=QueryRepository)
        self.repo.extend_lease.return_value = True
        self.repo.complete.return_value = True
        self.planner = AsyncMock()
        self.planner.plan.return_value = empty_result()
        self.worker = QueryWorker(
            self.repo,
            self.planner,
            concurrency=1,
            poll_interval=0.01,
            lease_duration=timedelta(seconds=0.09),
            retry_delay=timedelta(seconds=1),
        )

    async def asyncTearDown(self) -> None:
        await self.worker.stop()

    async def test_temporary_database_error_does_not_kill_slot(self) -> None:
        recovered = asyncio.Event()
        attempts = 0

        async def claim() -> None:
            nonlocal attempts
            attempts += 1
            if attempts == 1:
                raise ConnectionError("temporary outage")
            recovered.set()

        self.repo.claim_next.side_effect = claim
        with self.assertLogs("ubas_backend.query_manager.worker", level="ERROR"):
            self.worker.start()
            await asyncio.wait_for(recovered.wait(), 1)
        self.assertGreaterEqual(attempts, 2)
        self.assertFalse(self.worker._tasks[0].done())

    async def test_lost_lease_cancels_planning_and_does_not_write(self) -> None:
        cancelled = asyncio.Event()

        async def plan(_request: RouteRequest, *, progress=None) -> PlanResult:
            try:
                await asyncio.Event().wait()
            finally:
                cancelled.set()

        self.planner.plan.side_effect = plan
        self.repo.extend_lease.return_value = False
        with self.assertLogs("ubas_backend.query_manager.worker", level="WARNING"):
            await asyncio.wait_for(self.worker._execute(claimed_query()), 1)
        self.assertTrue(cancelled.is_set())
        self.repo.complete.assert_not_called()
        self.repo.fail.assert_not_called()

    async def test_failed_heartbeat_cancels_planning(self) -> None:
        cancelled = asyncio.Event()

        async def plan(_request: RouteRequest, *, progress=None) -> PlanResult:
            try:
                await asyncio.Event().wait()
            finally:
                cancelled.set()

        self.planner.plan.side_effect = plan
        self.repo.extend_lease.side_effect = ConnectionError("heartbeat unavailable")
        with self.assertRaises(ConnectionError):
            await self.worker._execute(claimed_query())
        self.assertTrue(cancelled.is_set())
        self.repo.complete.assert_not_called()

    async def test_invalid_request_is_not_retried(self) -> None:
        self.planner.plan.side_effect = InvalidRouteRequest("Invalid date range.")
        await self.worker._execute(claimed_query())
        self.assertIsNone(self.repo.fail.call_args.args[-1])
        self.assertEqual(self.repo.fail.call_args.args[2].code, "invalid_request")

    async def test_partial_search_is_failure_without_published_result(self) -> None:
        self.planner.plan.return_value = empty_result().model_copy(
            update={"complete": False, "warnings": ("provider_query_limit",)}
        )
        await self.worker._execute(claimed_query())
        self.repo.complete.assert_not_called()
        self.assertEqual(self.repo.fail.call_args.args[2].code, "search_incomplete")
        self.assertIsNone(self.repo.fail.call_args.args[-1])

    async def test_partial_search_with_routes_is_published(self) -> None:
        self.planner.plan.return_value = empty_result().model_copy(
            update={
                "routes": (object(),),
                "complete": False,
                "warnings": ("incomplete_provider",),
            }
        )
        await self.worker._execute(claimed_query())
        self.repo.fail.assert_not_called()
        result = self.repo.complete.call_args.args[2].result
        self.assertFalse(result.complete)
        self.assertTrue(result.routes)

    async def test_budget_failure_takes_priority_over_scope_and_source_warnings(self):
        diagnostics = SearchDiagnostics(warnings=["search_scope_limited"])
        for _ in range(100):
            diagnostics.warnings.append("agent_offer_limit")
            diagnostics.source_gap("incomplete_provider:LON:TYO")
        diagnostics.partial("offers_per_search_limit")
        error = IncompleteSearchError.from_diagnostics(diagnostics)
        self.assertEqual(len(error.warnings), 4)
        self.planner.plan.side_effect = error
        await self.worker._execute(claimed_query())
        failure = self.repo.fail.call_args.args[2]
        self.assertEqual(failure.code, "search_incomplete")
        self.assertEqual(
            failure.message, "Search could not finish: offers_per_search_limit"
        )
        self.assertFalse(failure.retryable)
        self.repo.complete.assert_not_called()

    async def test_shutdown_cancels_work_before_releasing(self) -> None:
        started = asyncio.Event()
        cancelled = asyncio.Event()

        async def plan(_request: RouteRequest, *, progress=None) -> PlanResult:
            started.set()
            try:
                await asyncio.Event().wait()
            finally:
                cancelled.set()

        async def release(*_args: object) -> bool:
            self.assertTrue(cancelled.is_set())
            return True

        self.repo.release.side_effect = release
        self.planner.plan.side_effect = plan
        task = asyncio.create_task(self.worker._execute(claimed_query()))
        await started.wait()
        task.cancel()
        with self.assertRaises(asyncio.CancelledError):
            await task
        self.repo.release.assert_awaited_once()

    async def test_planner_progress_is_persisted_with_current_lease(self) -> None:
        snapshot = SearchProgress(
            phase="tickets",
            queries_planned=425,
            queries_started=16,
            queries_finished=8,
            queries_active=8,
            queries_failed=1,
            offers_received=120,
        )

        async def plan(_request: RouteRequest, *, progress) -> PlanResult:
            await progress(snapshot)
            return empty_result()

        claim = claimed_query()
        self.planner.plan.side_effect = plan
        self.repo.update_progress.return_value = True
        await self.worker._execute(claim)
        saved = self.repo.update_progress.call_args.args
        self.assertEqual(saved[:2], (claim.query_id, claim.lease_token))
        self.assertEqual(saved[2].queries_planned, 425)
        self.assertEqual(saved[2].queries_active, 8)

    async def test_failed_result_write_does_not_kill_slot(self) -> None:
        recovered = asyncio.Event()
        count = 0

        async def claim() -> ClaimedQuery | None:
            nonlocal count
            count += 1
            if count == 1:
                return claimed_query()
            recovered.set()
            return None

        self.repo.claim_next.side_effect = claim
        self.repo.complete.side_effect = ConnectionError("write unavailable")
        with self.assertLogs("ubas_backend.query_manager.worker", level="ERROR"):
            self.worker.start()
            await asyncio.wait_for(recovered.wait(), 1)
        self.assertFalse(self.worker._tasks[0].done())
