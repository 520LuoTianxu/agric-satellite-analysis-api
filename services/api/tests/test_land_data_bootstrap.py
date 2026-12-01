"""单地块一键补数下发：时间窗、鉴权隔离与既有队列编排。"""

from __future__ import annotations

import unittest
import uuid
from datetime import date, datetime
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock, patch
from zoneinfo import ZoneInfo

from fastapi import FastAPI
from fastapi.testclient import TestClient

from app.core.config import settings
from app.core.database import get_db
from app.core.rate_limit import limiter
from app.middleware.internal_auth import require_internal_token
from app.routers.internal_land_risk import router as internal_land_risk_router
from app.routers.lands import router as lands_router
from app.services.land_data_bootstrap import (
    LAND_DATA_BOOTSTRAP_JOB_TYPE,
    bootstrap_land_data,
    collapse_date_ranges,
    has_manual_risk_request,
    missing_date_ranges,
    range_fully_covered,
    resolve_bootstrap_window,
)
from app.services.land_risk.enqueue import evaluate_from_envelope

SHANGHAI = ZoneInfo("Asia/Shanghai")


def _async_db(work_ids=None):
    db = AsyncMock()
    db.add = MagicMock()
    db.add_all = MagicMock()
    db.flush = AsyncMock()
    db.commit = AsyncMock()
    result = MagicMock()
    result.scalars.return_value.all.return_value = list(work_ids or [])
    db.execute = AsyncMock(return_value=result)
    return db


class WindowTests(unittest.TestCase):
    def test_end_defaults_to_now_in_shanghai(self):
        start, end = resolve_bootstrap_window(
            "2024-01-15",
            None,
            now=datetime(2024, 3, 2, 9, 30, tzinfo=SHANGHAI),
        )
        self.assertEqual(start, date(2024, 1, 15))
        self.assertEqual(end, date(2024, 3, 2))

    def test_utc_instant_is_converted_to_shanghai_date(self):
        start, end = resolve_bootstrap_window(
            "2023-12-31T16:00:00Z",
            "2024-01-10T15:59:59Z",
            now=datetime(2024, 6, 1, tzinfo=SHANGHAI),
        )
        self.assertEqual(start, date(2024, 1, 1))
        self.assertEqual(end, date(2024, 1, 10))

    def test_naive_datetime_is_treated_as_shanghai(self):
        start, end = resolve_bootstrap_window(
            "2024-02-01T23:00:00",
            "2024-02-02T01:00:00",
            now=datetime(2024, 2, 3, tzinfo=SHANGHAI),
        )
        self.assertEqual((start, end), (date(2024, 2, 1), date(2024, 2, 2)))

    def test_start_after_end_is_rejected(self):
        with self.assertRaises(ValueError):
            resolve_bootstrap_window("2024-05-02", "2024-05-01")

    def test_future_end_is_rejected(self):
        with self.assertRaises(ValueError):
            resolve_bootstrap_window(
                "2024-01-01",
                "2024-12-31",
                now=datetime(2024, 6, 1, tzinfo=SHANGHAI),
            )


class GapHelperTests(unittest.TestCase):
    def test_missing_ranges_keep_existing_days_out(self):
        existing = {date(2024, 3, 2), date(2024, 3, 3), date(2024, 3, 6)}
        self.assertEqual(
            missing_date_ranges(date(2024, 3, 1), date(2024, 3, 7), existing),
            [
                (date(2024, 3, 1), date(2024, 3, 1)),
                (date(2024, 3, 4), date(2024, 3, 5)),
                (date(2024, 3, 7), date(2024, 3, 7)),
            ],
        )

    def test_full_coverage_has_no_ranges(self):
        existing = {date(2024, 3, 1), date(2024, 3, 2)}
        self.assertEqual(
            missing_date_ranges(date(2024, 3, 1), date(2024, 3, 2), existing),
            [],
        )
        self.assertTrue(
            range_fully_covered(date(2024, 3, 1), date(2024, 3, 2), existing)
        )
        self.assertFalse(
            range_fully_covered(date(2024, 3, 1), date(2024, 3, 3), existing)
        )

    def test_collapse_only_when_too_many_gaps(self):
        ranges = [(date(2024, 1, i), date(2024, 1, i)) for i in range(1, 5)]
        collapsed, did = collapse_date_ranges(ranges, limit=10)
        self.assertFalse(did)
        self.assertEqual(collapsed, ranges)
        merged, did = collapse_date_ranges(ranges, limit=2)
        self.assertTrue(did)
        self.assertEqual(merged, [(date(2024, 1, 1), date(2024, 1, 4))])


class ManualRequestTests(unittest.TestCase):
    def test_request_matches_observation_inside_window(self):
        session = MagicMock()
        session.scalars.return_value.all.return_value = [
            {
                "risk_requested": True,
                "date_from": "2024-03-01",
                "date_to": "2024-06-01",
            }
        ]
        self.assertTrue(has_manual_risk_request(session, "33118", date(2024, 4, 12)))
        self.assertFalse(has_manual_risk_request(session, "33118", date(2024, 7, 1)))

    def test_missing_or_failed_requests_do_not_match(self):
        session = MagicMock()
        session.scalars.return_value.all.return_value = []
        self.assertFalse(has_manual_risk_request(session, "33118"))


class BootstrapOrchestrationTests(unittest.IsolatedAsyncioTestCase):
    async def test_dispatches_existing_pipelines_with_bypass_flag(self):
        land = SimpleNamespace(land_id="33118", base_id="38")
        parent_id = uuid.uuid4()
        sat_job = SimpleNamespace(
            id=uuid.uuid4(),
            status="pending",
            params_json={
                "sensor": "S2",
                "date_from": "2024-03-01",
                "date_to": "2024-04-01",
            },
        )
        weather_job_id = uuid.uuid4()
        soil_job_id = uuid.uuid4()
        assigned = {"n": 0}

        class FakeJob:
            def __init__(self, **kwargs):
                assigned["n"] += 1
                self.id = [parent_id, weather_job_id, soil_job_id][assigned["n"] - 1]
                self.status = kwargs.get("status")
                self.params_json = kwargs.get("params_json")
                self.finished_at = None
                for key, value in kwargs.items():
                    setattr(self, key, value)

        work_item_id = uuid.uuid4()
        db = _async_db([work_item_id])

        with (
            patch(
                "app.services.land_data_bootstrap.Job",
                side_effect=lambda **kwargs: FakeJob(**kwargs),
            ),
            patch(
                "app.services.land_data_bootstrap.find_invalid_satellite_lands",
                AsyncMock(return_value=set()),
            ),
            patch(
                "app.services.land_data_bootstrap.load_existing_scene_dates",
                AsyncMock(return_value={"S1": set(), "S2": set()}),
            ),
            patch(
                "app.services.land_data_bootstrap.load_existing_weather_dates",
                AsyncMock(return_value=set()),
            ),
            patch(
                "app.services.land_data_bootstrap.has_usable_soil_profile",
                AsyncMock(return_value=False),
            ),
            patch(
                "app.services.land_data_bootstrap.newest_risk_input_at",
                AsyncMock(return_value=datetime(2024, 4, 1, tzinfo=SHANGHAI)),
            ),
            patch(
                "app.services.land_data_bootstrap.build_satellite_batch_jobs_async",
                AsyncMock(return_value=([], [sat_job])),
            ) as create_batch,
            patch(
                "app.services.land_data_bootstrap.stage_satellite_batch_dispatches",
                AsyncMock(),
            ) as stage_batch,
            patch(
                "app.services.land_data_bootstrap._publish_domain_task",
                return_value="task-1",
            ) as publish,
            patch(
                "app.services.land_data_bootstrap.register_manual_risk_job",
                return_value="risk-job-1",
            ),
        ):
            result = await bootstrap_land_data(
                db,
                land,
                start=date(2024, 3, 1),
                end=date(2024, 4, 1),
            )

        self.assertEqual(result["land_id"], "33118")
        self.assertEqual(result["request_job_id"], str(parent_id))
        self.assertEqual(result["satellite"]["status"], "queued")
        self.assertEqual(result["weather"]["status"], "queued")
        self.assertEqual(result["soil"]["status"], "queued")
        self.assertEqual(result["risk"]["status"], "queued")
        self.assertEqual(result["risk"]["job_ids"], ["risk-job-1"])
        kwargs = create_batch.await_args.kwargs
        self.assertEqual(kwargs["date_from"], date(2024, 3, 1))
        self.assertEqual(kwargs["date_to"], date(2024, 4, 1))
        self.assertFalse(kwargs["force"])
        self.assertTrue(kwargs["extra_params"]["bypass_schedule_land_filter"])
        self.assertEqual(kwargs["sensors"], ("S1", "S2"))
        self.assertTrue(
            stage_batch.await_args.kwargs["extras"]["bypass_schedule_land_filter"]
        )
        published_types = [call.kwargs["type"] for call in publish.call_args_list]
        self.assertEqual(published_types, ["weather_backfill", "soil_fetch"])
        for call in publish.call_args_list:
            self.assertTrue(call.kwargs["extras"]["bypass_schedule_land_filter"])
            self.assertNotIn("15933", str(call.kwargs))
        self.assertIn("15933" not in str(result), (True,))

    async def test_invalid_geometry_skips_satellite_but_queues_other_sides(self):
        land = SimpleNamespace(land_id="33118", base_id="38")
        db = _async_db()

        class FakeJob:
            def __init__(self, **kwargs):
                self.id = uuid.uuid4()
                self.status = "pending"
                self.params_json = kwargs.get("params_json")
                self.finished_at = None

        with (
            patch(
                "app.services.land_data_bootstrap.Job",
                side_effect=lambda **k: FakeJob(**k),
            ),
            patch(
                "app.services.land_data_bootstrap.find_invalid_satellite_lands",
                AsyncMock(return_value={"33118"}),
            ),
            patch(
                "app.services.land_data_bootstrap.build_satellite_batch_jobs_async",
                AsyncMock(side_effect=AssertionError("should not plan")),
            ),
            patch(
                "app.services.land_data_bootstrap.load_existing_weather_dates",
                AsyncMock(return_value=set()),
            ),
            patch(
                "app.services.land_data_bootstrap.has_usable_soil_profile",
                AsyncMock(return_value=False),
            ),
            patch(
                "app.services.land_data_bootstrap.newest_risk_input_at",
                AsyncMock(return_value=datetime(2024, 4, 1, tzinfo=SHANGHAI)),
            ),
            patch(
                "app.services.land_data_bootstrap._publish_domain_task",
                return_value="task-1",
            ),
            patch(
                "app.services.land_data_bootstrap.register_manual_risk_job",
                return_value="risk-job-1",
            ),
        ):
            result = await bootstrap_land_data(
                db, land, start=date(2024, 3, 1), end=date(2024, 4, 1)
            )
        self.assertEqual(result["satellite"]["status"], "skipped")
        self.assertEqual(result["satellite"]["reason"], "invalid_geometry")
        self.assertEqual(result["weather"]["status"], "queued")
        self.assertEqual(result["soil"]["status"], "queued")
        self.assertEqual(result["risk"]["status"], "queued")

    async def test_weather_window_too_short_is_skipped_not_faked(self):
        land = SimpleNamespace(land_id="33118", base_id="38")
        db = _async_db()

        class FakeJob:
            def __init__(self, **kwargs):
                self.id = uuid.uuid4()
                self.status = "pending"
                self.params_json = kwargs.get("params_json")
                self.finished_at = None

        with (
            patch(
                "app.services.land_data_bootstrap.Job",
                side_effect=lambda **k: FakeJob(**k),
            ),
            patch(
                "app.services.land_data_bootstrap.find_invalid_satellite_lands",
                AsyncMock(return_value=set()),
            ),
            patch(
                "app.services.land_data_bootstrap.load_existing_scene_dates",
                AsyncMock(return_value={"S1": set(), "S2": set()}),
            ),
            patch(
                "app.services.land_data_bootstrap.has_usable_soil_profile",
                AsyncMock(return_value=False),
            ),
            patch(
                "app.services.land_data_bootstrap.newest_risk_input_at",
                AsyncMock(return_value=datetime(2024, 4, 1, tzinfo=SHANGHAI)),
            ),
            patch(
                "app.services.land_data_bootstrap.build_satellite_batch_jobs_async",
                AsyncMock(
                    return_value=(
                        [],
                        [
                            SimpleNamespace(
                                id=uuid.uuid4(),
                                status="pending",
                                params_json={
                                    "sensor": "S2",
                                    "date_from": "2024-04-01",
                                    "date_to": "2024-04-01",
                                },
                            )
                        ],
                    )
                ),
            ),
            patch(
                "app.services.land_data_bootstrap.stage_satellite_batch_dispatches",
                AsyncMock(),
            ),
            patch(
                "app.services.land_data_bootstrap._publish_domain_task",
                return_value="task-1",
            ),
            patch(
                "app.services.land_data_bootstrap.register_manual_risk_job",
                return_value="risk-job-1",
            ),
            patch(
                "app.services.land_data_bootstrap.resolve_historical_weather_window",
                side_effect=ValueError(
                    "date_from must be no later than the historical end date"
                ),
            ),
        ):
            result = await bootstrap_land_data(
                db, land, start=date(2024, 4, 1), end=date(2024, 4, 1)
            )
        self.assertEqual(result["weather"]["status"], "skipped")
        self.assertEqual(result["weather"]["reason"], "weather_not_yet_historical")
        self.assertEqual(result["satellite"]["status"], "queued")


class ExistingDataSkipTests(unittest.IsolatedAsyncioTestCase):
    async def test_partial_satellite_coverage_still_queues_missing_chunks(self):
        land = SimpleNamespace(land_id="33118", base_id="38")
        db = _async_db()
        covered = SimpleNamespace(
            id=uuid.uuid4(),
            status="pending",
            params_json={
                "sensor": "S2",
                "date_from": "2024-03-01",
                "date_to": "2024-03-02",
            },
        )
        gap = SimpleNamespace(
            id=uuid.uuid4(),
            status="pending",
            params_json={
                "sensor": "S2",
                "date_from": "2024-03-03",
                "date_to": "2024-03-10",
            },
        )
        s1_gap = SimpleNamespace(
            id=uuid.uuid4(),
            status="pending",
            params_json={
                "sensor": "S1",
                "date_from": "2024-03-01",
                "date_to": "2024-03-10",
            },
        )

        class FakeJob:
            def __init__(self, **kwargs):
                self.id = uuid.uuid4()
                self.status = "pending"
                self.params_json = kwargs.get("params_json")
                self.finished_at = None

        with (
            patch(
                "app.services.land_data_bootstrap.Job",
                side_effect=lambda **k: FakeJob(**k),
            ),
            patch(
                "app.services.land_data_bootstrap.find_invalid_satellite_lands",
                AsyncMock(return_value=set()),
            ),
            patch(
                "app.services.land_data_bootstrap.load_existing_scene_dates",
                AsyncMock(
                    return_value={
                        "S2": {date(2024, 3, 1), date(2024, 3, 2)},
                        "S1": set(),
                    }
                ),
            ),
            patch(
                "app.services.land_data_bootstrap.load_existing_weather_dates",
                AsyncMock(return_value=set()),
            ),
            patch(
                "app.services.land_data_bootstrap.has_usable_soil_profile",
                AsyncMock(return_value=False),
            ),
            patch(
                "app.services.land_data_bootstrap.newest_risk_input_at",
                AsyncMock(return_value=datetime(2024, 3, 10, tzinfo=SHANGHAI)),
            ),
            patch(
                "app.services.land_data_bootstrap.build_satellite_batch_jobs_async",
                AsyncMock(return_value=([], [covered, gap, s1_gap])),
            ),
            patch(
                "app.services.land_data_bootstrap.stage_satellite_batch_dispatches",
                AsyncMock(),
            ) as stage,
            patch(
                "app.services.land_data_bootstrap._publish_domain_task",
                return_value="task-1",
            ),
            patch(
                "app.services.land_data_bootstrap.register_manual_risk_job",
                return_value="risk-job-1",
            ),
        ):
            result = await bootstrap_land_data(
                db, land, start=date(2024, 3, 1), end=date(2024, 3, 10)
            )
        self.assertEqual(result["satellite"]["status"], "queued")
        self.assertEqual(
            set(result["satellite"]["job_ids"]), {str(gap.id), str(s1_gap.id)}
        )
        staged = stage.await_args.args[1]
        self.assertEqual({job.id for job in staged}, {gap.id, s1_gap.id})
        self.assertIn("already has 2 S2 dates", result["satellite"]["note"])

    async def test_fully_covered_satellite_window_is_skipped(self):
        land = SimpleNamespace(land_id="33118", base_id="38")
        db = _async_db()
        covered = SimpleNamespace(
            id=uuid.uuid4(),
            status="pending",
            params_json={
                "sensor": "S2",
                "date_from": "2024-03-01",
                "date_to": "2024-03-02",
            },
        )
        existing = {date(2024, 3, 1), date(2024, 3, 2)}

        class FakeJob:
            def __init__(self, **kwargs):
                self.id = uuid.uuid4()
                self.status = "pending"
                self.params_json = kwargs.get("params_json")
                self.finished_at = None

        with (
            patch(
                "app.services.land_data_bootstrap.Job",
                side_effect=lambda **k: FakeJob(**k),
            ),
            patch(
                "app.services.land_data_bootstrap.find_invalid_satellite_lands",
                AsyncMock(return_value=set()),
            ),
            patch(
                "app.services.land_data_bootstrap.load_existing_scene_dates",
                AsyncMock(return_value={"S2": existing, "S1": existing}),
            ),
            patch(
                "app.services.land_data_bootstrap.load_existing_weather_dates",
                AsyncMock(return_value=set()),
            ),
            patch(
                "app.services.land_data_bootstrap.has_usable_soil_profile",
                AsyncMock(return_value=False),
            ),
            patch(
                "app.services.land_data_bootstrap.newest_risk_input_at",
                AsyncMock(return_value=datetime(2024, 3, 2, tzinfo=SHANGHAI)),
            ),
            patch(
                "app.services.land_data_bootstrap.build_satellite_batch_jobs_async",
                AsyncMock(return_value=([], [covered])),
            ),
            patch(
                "app.services.land_data_bootstrap.stage_satellite_batch_dispatches",
                AsyncMock(side_effect=AssertionError("should not stage")),
            ),
            patch(
                "app.services.land_data_bootstrap._publish_domain_task",
                return_value="task-1",
            ),
            patch(
                "app.services.land_data_bootstrap.register_manual_risk_job",
                return_value="risk-job-1",
            ),
        ):
            result = await bootstrap_land_data(
                db, land, start=date(2024, 3, 1), end=date(2024, 3, 2)
            )
        self.assertEqual(result["satellite"]["status"], "skipped")
        self.assertEqual(result["satellite"]["reason"], "satellite_already_present")
        self.assertEqual(result["weather"]["status"], "queued")

    async def test_weather_skips_existing_days_and_queues_gaps(self):
        land = SimpleNamespace(land_id="33118", base_id="38")
        db = _async_db()

        class FakeJob:
            def __init__(self, **kwargs):
                self.id = uuid.uuid4()
                self.status = "pending"
                self.params_json = kwargs.get("params_json")
                self.finished_at = None

        existing = {date(2024, 3, 2), date(2024, 3, 3)}
        with (
            patch(
                "app.services.land_data_bootstrap.Job",
                side_effect=lambda **k: FakeJob(**k),
            ),
            patch(
                "app.services.land_data_bootstrap.find_invalid_satellite_lands",
                AsyncMock(return_value={"33118"}),
            ),
            patch(
                "app.services.land_data_bootstrap.load_existing_weather_dates",
                AsyncMock(return_value=existing),
            ),
            patch(
                "app.services.land_data_bootstrap.has_usable_soil_profile",
                AsyncMock(return_value=False),
            ),
            patch(
                "app.services.land_data_bootstrap.newest_risk_input_at",
                AsyncMock(return_value=datetime(2024, 3, 5, tzinfo=SHANGHAI)),
            ),
            patch(
                "app.services.land_data_bootstrap.resolve_historical_weather_window",
                return_value=SimpleNamespace(
                    start=date(2024, 3, 1), end=date(2024, 3, 5)
                ),
            ),
            patch(
                "app.services.land_data_bootstrap._publish_domain_task",
                return_value="task-1",
            ) as publish,
            patch(
                "app.services.land_data_bootstrap.register_manual_risk_job",
                return_value="risk-job-1",
            ),
        ):
            result = await bootstrap_land_data(
                db, land, start=date(2024, 3, 1), end=date(2024, 3, 5)
            )
        self.assertEqual(result["weather"]["status"], "queued")
        windows = [
            (call.kwargs["extras"]["date_from"], call.kwargs["extras"]["date_to"])
            for call in publish.call_args_list
            if call.kwargs["type"] == "weather_backfill"
        ]
        self.assertEqual(
            windows, [("2024-03-01", "2024-03-01"), ("2024-03-04", "2024-03-05")]
        )
        self.assertIn("skipped 2 existing days", result["weather"]["note"])

    async def test_weather_all_present_is_skipped(self):
        land = SimpleNamespace(land_id="33118", base_id="38")
        db = _async_db()

        class FakeJob:
            def __init__(self, **kwargs):
                self.id = uuid.uuid4()
                self.status = "pending"
                self.params_json = kwargs.get("params_json")
                self.finished_at = None

        days = {date(2024, 3, 1), date(2024, 3, 2)}
        with (
            patch(
                "app.services.land_data_bootstrap.Job",
                side_effect=lambda **k: FakeJob(**k),
            ),
            patch(
                "app.services.land_data_bootstrap.find_invalid_satellite_lands",
                AsyncMock(return_value={"33118"}),
            ),
            patch(
                "app.services.land_data_bootstrap.load_existing_weather_dates",
                AsyncMock(return_value=days),
            ),
            patch(
                "app.services.land_data_bootstrap.has_usable_soil_profile",
                AsyncMock(return_value=False),
            ),
            patch(
                "app.services.land_data_bootstrap.newest_risk_input_at",
                AsyncMock(return_value=datetime(2024, 3, 2, tzinfo=SHANGHAI)),
            ),
            patch(
                "app.services.land_data_bootstrap.resolve_historical_weather_window",
                return_value=SimpleNamespace(
                    start=date(2024, 3, 1), end=date(2024, 3, 2)
                ),
            ),
            patch(
                "app.services.land_data_bootstrap._publish_domain_task",
                side_effect=lambda **kwargs: (
                    (_ for _ in ()).throw(AssertionError("should not publish weather"))
                    if kwargs["type"] == "weather_backfill"
                    else "task-1"
                ),
            ),
            patch(
                "app.services.land_data_bootstrap.register_manual_risk_job",
                return_value="risk-job-1",
            ),
        ):
            result = await bootstrap_land_data(
                db, land, start=date(2024, 3, 1), end=date(2024, 3, 2)
            )
        self.assertEqual(result["weather"]["status"], "skipped")
        self.assertEqual(result["weather"]["reason"], "weather_already_present")
        self.assertEqual(result["soil"]["status"], "queued")

    async def test_existing_soil_profile_is_skipped(self):
        land = SimpleNamespace(land_id="33118", base_id="38")
        db = _async_db()

        class FakeJob:
            def __init__(self, **kwargs):
                self.id = uuid.uuid4()
                self.status = "pending"
                self.params_json = kwargs.get("params_json")
                self.finished_at = None

        with (
            patch(
                "app.services.land_data_bootstrap.Job",
                side_effect=lambda **k: FakeJob(**k),
            ),
            patch(
                "app.services.land_data_bootstrap.find_invalid_satellite_lands",
                AsyncMock(return_value={"33118"}),
            ),
            patch(
                "app.services.land_data_bootstrap.load_existing_weather_dates",
                AsyncMock(return_value=set()),
            ),
            patch(
                "app.services.land_data_bootstrap.has_usable_soil_profile",
                AsyncMock(return_value=True),
            ),
            patch(
                "app.services.land_data_bootstrap.newest_risk_input_at",
                AsyncMock(return_value=datetime(2024, 3, 2, tzinfo=SHANGHAI)),
            ),
            patch(
                "app.services.land_data_bootstrap._publish_domain_task",
                return_value="task-1",
            ) as publish,
            patch(
                "app.services.land_data_bootstrap.register_manual_risk_job",
                return_value="risk-job-1",
            ),
        ):
            result = await bootstrap_land_data(
                db, land, start=date(2024, 3, 1), end=date(2024, 3, 2)
            )
        self.assertEqual(result["soil"]["status"], "skipped")
        self.assertEqual(result["soil"]["reason"], "soil_profile_present")
        self.assertTrue(
            all(call.kwargs["type"] != "soil_fetch" for call in publish.call_args_list)
        )

    async def test_risk_skips_when_already_evaluated_without_new_inputs(self):
        land = SimpleNamespace(land_id="33118", base_id="38")
        completed_at = datetime(2024, 3, 10, tzinfo=SHANGHAI)
        existing = SimpleNamespace(
            id=uuid.uuid4(),
            status="completed",
            completed_at=completed_at,
            available_at=completed_at,
        )
        db = _async_db()
        db.scalar = AsyncMock(return_value=existing)

        class FakeJob:
            def __init__(self, **kwargs):
                self.id = uuid.uuid4()
                self.status = "pending"
                self.params_json = kwargs.get("params_json")
                self.finished_at = None

        with (
            patch(
                "app.services.land_data_bootstrap.Job",
                side_effect=lambda **k: FakeJob(**k),
            ),
            patch(
                "app.services.land_data_bootstrap.find_invalid_satellite_lands",
                AsyncMock(return_value={"33118"}),
            ),
            patch(
                "app.services.land_data_bootstrap.load_existing_weather_dates",
                AsyncMock(return_value=set()),
            ),
            patch(
                "app.services.land_data_bootstrap.has_usable_soil_profile",
                AsyncMock(return_value=True),
            ),
            patch(
                "app.services.land_data_bootstrap.newest_risk_input_at",
                AsyncMock(return_value=completed_at),
            ),
            patch(
                "app.services.land_data_bootstrap.register_manual_risk_job",
                side_effect=AssertionError("should not re-register"),
            ),
            patch(
                "app.services.land_data_bootstrap._publish_domain_task",
                return_value="task-1",
            ),
        ):
            result = await bootstrap_land_data(
                db, land, start=date(2024, 3, 1), end=date(2024, 3, 10)
            )
        self.assertEqual(result["risk"]["status"], "skipped")
        self.assertEqual(result["risk"]["reason"], "risk_already_evaluated")
        self.assertEqual(result["risk"]["job_ids"], [str(existing.id)])

    async def test_risk_queues_when_new_products_arrived(self):
        land = SimpleNamespace(land_id="33118", base_id="38")
        completed_at = datetime(2024, 3, 1, tzinfo=SHANGHAI)
        existing = SimpleNamespace(
            id=uuid.uuid4(),
            status="completed",
            completed_at=completed_at,
            available_at=completed_at,
        )
        db = _async_db()
        db.scalar = AsyncMock(return_value=existing)

        class FakeJob:
            def __init__(self, **kwargs):
                self.id = uuid.uuid4()
                self.status = "pending"
                self.params_json = kwargs.get("params_json")
                self.finished_at = None

        with (
            patch(
                "app.services.land_data_bootstrap.Job",
                side_effect=lambda **k: FakeJob(**k),
            ),
            patch(
                "app.services.land_data_bootstrap.find_invalid_satellite_lands",
                AsyncMock(return_value={"33118"}),
            ),
            patch(
                "app.services.land_data_bootstrap.load_existing_weather_dates",
                AsyncMock(return_value=set()),
            ),
            patch(
                "app.services.land_data_bootstrap.has_usable_soil_profile",
                AsyncMock(return_value=True),
            ),
            patch(
                "app.services.land_data_bootstrap.newest_risk_input_at",
                AsyncMock(return_value=datetime(2024, 3, 10, tzinfo=SHANGHAI)),
            ),
            patch(
                "app.services.land_data_bootstrap.register_manual_risk_job",
                return_value="risk-job-new",
            ),
            patch(
                "app.services.land_data_bootstrap._publish_domain_task",
                return_value="task-1",
            ),
        ):
            result = await bootstrap_land_data(
                db, land, start=date(2024, 3, 1), end=date(2024, 3, 10)
            )
        self.assertEqual(result["risk"]["status"], "queued")
        self.assertEqual(result["risk"]["job_ids"], ["risk-job-new"])


class RouterAuthTests(unittest.TestCase):
    def _client(self, land: SimpleNamespace | None):
        app = FastAPI()
        app.include_router(lands_router)

        async def fake_db():
            db = AsyncMock()
            db.get = AsyncMock(return_value=land)
            yield db

        app.dependency_overrides[get_db] = fake_db
        return TestClient(app)

    def test_missing_base_header_is_rejected(self):
        land = SimpleNamespace(land_id="33118", base_id="38", deleted_at=None)
        with patch.object(limiter, "enabled", False), self._client(land) as client:
            reply = client.post(
                "/lands/33118/data-bootstrap",
                json={"start": "2024-03-01"},
            )
        self.assertEqual(reply.status_code, 400)

    def test_foreign_base_is_not_found(self):
        land = SimpleNamespace(land_id="33118", base_id="38", deleted_at=None)
        with patch.object(limiter, "enabled", False), self._client(land) as client:
            reply = client.post(
                "/lands/33118/data-bootstrap",
                json={"start": "2024-03-01"},
                headers={"Hr-Base-Id": "99"},
            )
        self.assertEqual(reply.status_code, 404)

    def test_valid_request_returns_accepted_payload(self):
        land = SimpleNamespace(land_id="33118", base_id="38", deleted_at=None)
        payload = {
            "land_id": "33118",
            "start": date(2024, 3, 1),
            "end": date(2024, 4, 1),
            "timezone": "Asia/Shanghai",
            "request_job_id": "req-1",
            "satellite": {
                "status": "queued",
                "reason": None,
                "job_ids": ["s1"],
                "work_item_ids": ["w1"],
                "task_ids": [],
                "note": None,
            },
            "weather": {
                "status": "queued",
                "reason": None,
                "job_ids": ["we1"],
                "work_item_ids": ["w2"],
                "task_ids": ["t-w"],
                "note": None,
            },
            "soil": {
                "status": "queued",
                "reason": None,
                "job_ids": ["so1"],
                "work_item_ids": ["w3"],
                "task_ids": ["t-s"],
                "note": "current soil profile refresh (SoilGrids/Polaris); not a historical series or lab NPK",
            },
            "risk": {
                "status": "queued",
                "reason": None,
                "job_ids": ["r1"],
                "work_item_ids": [],
                "task_ids": [],
                "note": None,
            },
        }
        with (
            patch.object(limiter, "enabled", False),
            patch(
                "app.routers.lands.bootstrap_land_data",
                AsyncMock(return_value=payload),
            ) as bootstrap,
            self._client(land) as client,
        ):
            reply = client.post(
                "/lands/33118/data-bootstrap",
                json={"start": "2024-03-01", "end": "2024-04-01"},
                headers={"Hr-Base-Id": "38"},
            )
        self.assertEqual(reply.status_code, 202)
        body = reply.json()
        self.assertEqual(body["land_id"], "33118")
        self.assertEqual(body["timezone"], "Asia/Shanghai")
        self.assertEqual(body["satellite"]["status"], "queued")
        self.assertTrue(bootstrap.awaited)
        self.assertEqual(bootstrap.await_args.args[1], land)

    def test_does_not_use_auth_disabled_org_context(self):
        import inspect
        from app.routers import lands as lands_mod

        source = inspect.getsource(lands_mod.bootstrap_land_data_endpoint)
        self.assertIn("get_risk_context", source)
        self.assertNotIn("_writer", source)
        self.assertNotIn("get_org_context", source)


class EnvelopeGatingTests(unittest.TestCase):
    def test_disabled_auto_eval_ignores_lands_without_manual_request(self):
        with (
            patch.object(settings, "land_risk_eval_enabled", False),
            patch(
                "app.services.land_data_bootstrap.has_manual_risk_request",
                return_value=False,
            ),
            patch("app.core.database_sync.SyncSession") as session_cls,
        ):
            session_cls.return_value = MagicMock()
            result = evaluate_from_envelope(
                {
                    "extras": {
                        "land_id": "33118",
                        "scene_id": "S2-1",
                        "date": "2024-04-01",
                    }
                },
                {"scene_upserts": 1, "scene_land_ids": ["33118"]},
            )
        self.assertIsNone(result)
        session_cls.return_value.commit.assert_not_called()

    def test_disabled_auto_eval_still_registers_requested_land(self):
        session = MagicMock()
        with (
            patch.object(settings, "land_risk_eval_enabled", False),
            patch(
                "app.services.land_data_bootstrap.has_manual_risk_request",
                return_value=True,
            ),
            patch("app.core.database_sync.SyncSession", return_value=session),
            patch("app.services.land_risk.worker.schedule_land_risk") as schedule,
            patch("app.services.land_risk.enqueue.register_input") as register,
        ):
            result = evaluate_from_envelope(
                {
                    "extras": {
                        "land_id": "33118",
                        "scene_id": "S2-1",
                        "date": "2024-04-01",
                    }
                },
                {"scene_upserts": 1, "scene_land_ids": ["33118"]},
            )
        self.assertEqual(result["registered"], True)
        self.assertEqual(result["land_ids"], ["33118"])
        schedule.assert_called()
        register.assert_called()
        session.commit.assert_called()


class InternalEvaluateGateTests(unittest.TestCase):
    def test_disabled_without_request_still_returns_disabled(self):
        app = FastAPI()
        app.include_router(internal_land_risk_router)
        app.dependency_overrides[require_internal_token] = lambda: None
        session = MagicMock()
        with (
            patch.object(settings, "land_risk_eval_enabled", False),
            patch(
                "app.routers.internal_land_risk.has_manual_risk_request",
                return_value=False,
            ),
            patch("app.routers.internal_land_risk.SyncSession", return_value=session),
            patch(
                "app.routers.internal_land_risk.evaluate_and_persist",
                side_effect=AssertionError("must not evaluate"),
            ),
            TestClient(app) as client,
        ):
            reply = client.post("/internal/land-risk/evaluate", json={"land_id": "A"})
        self.assertEqual(reply.status_code, 503)
        self.assertEqual(reply.json()["detail"], "LAND_RISK_EVAL_DISABLED")

    def test_disabled_with_manual_request_allows_evaluate(self):
        app = FastAPI()
        app.include_router(internal_land_risk_router)
        app.dependency_overrides[require_internal_token] = lambda: None
        session = MagicMock()
        with (
            patch.object(settings, "land_risk_eval_enabled", False),
            patch(
                "app.routers.internal_land_risk.has_manual_risk_request",
                return_value=True,
            ),
            patch("app.routers.internal_land_risk.SyncSession", return_value=session),
            patch(
                "app.routers.internal_land_risk.evaluate_and_persist",
                return_value={"season_id": "s1", "events": [1]},
            ),
            TestClient(app) as client,
        ):
            reply = client.post(
                "/internal/land-risk/evaluate", json={"land_id": "33118"}
            )
        self.assertEqual(reply.status_code, 200)
        self.assertEqual(reply.json()["event_count"], 1)
        session.commit.assert_called()


class ConstantTests(unittest.TestCase):
    def test_job_type_fits_column_and_avoids_reference_land(self):
        self.assertLessEqual(len(LAND_DATA_BOOTSTRAP_JOB_TYPE), 50)
        self.assertNotIn("15933", LAND_DATA_BOOTSTRAP_JOB_TYPE)


if __name__ == "__main__":
    unittest.main()
