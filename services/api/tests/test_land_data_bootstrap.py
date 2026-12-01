"""单地块补数的授权、任务登记及缺口回归。"""

import unittest
from datetime import date, datetime, timedelta
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock, patch
from uuid import uuid4
from zoneinfo import ZoneInfo

import httpx
from fastapi import FastAPI, HTTPException
from fastapi.testclient import TestClient

from app.core.config import settings
from app.core.database import get_db
from app.core.rate_limit import limiter
from app.middleware.internal_auth import require_internal_token
from app.middleware.land_bootstrap_auth import require_land_bootstrap_operator
from app.routers.internal_land_risk import router as risk_router
from app.routers.lands import router as lands_router
from app.services import land_data_bootstrap as bootstrap
from app.services.land_data_bootstrap import resolve_bootstrap_window
from app.services.land_risk.enqueue import evaluate_from_envelope

SHANGHAI = ZoneInfo("Asia/Shanghai")
LAND = SimpleNamespace(land_id="fixture")
FIRST = date(2024, 3, 1)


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


class QueueTests(unittest.IsolatedAsyncioTestCase):
    async def test_fragmented_weather_only_stages_missing_days(self):
        db = MagicMock()
        existing = {FIRST + timedelta(days=n) for n in range(1, 27, 2)}
        staged = []

        async def stage(session, job):
            self.assertIs(session, db)
            self.assertFalse(db.commit.called)
            job.id = uuid4()
            staged.append(job)
            return SimpleNamespace(id=uuid4())

        with (
            patch.object(bootstrap, "_overlapping_jobs", AsyncMock(return_value=[])),
            patch.object(
                bootstrap,
                "load_existing_weather_dates",
                AsyncMock(return_value=existing),
            ),
            patch.object(bootstrap, "_stage_download", side_effect=stage),
        ):
            response = await bootstrap._queue_weather(
                db,
                LAND,
                start=FIRST,
                end=FIRST + timedelta(days=26),
                parent_job_id=uuid4(),
            )
        self.assertEqual(response["status"], "queued")
        self.assertEqual(len(response["work_item_ids"]), 14)
        self.assertTrue(
            all(job.params_json["bypass_schedule_land_filter"] for job in staged)
        )
        dates = {date.fromisoformat(job.params_json["date_from"]) for job in staged}
        self.assertTrue(dates.isdisjoint(existing))
        self.assertTrue(
            all(
                job.params_json["date_from"] == job.params_json["date_to"]
                for job in staged
            )
        )

    async def test_stages_job_and_work_item_in_same_session_without_committing(self):
        db = MagicMock()
        db.flush = AsyncMock()
        job = bootstrap.Job(
            id=uuid4(),
            land_id="fixture",
            type="soil_fetch",
            params_json=bootstrap.BYPASS_EXTRAS,
        )
        with patch.object(bootstrap, "enqueue_work_item", AsyncMock()) as enqueue:
            await bootstrap._stage_download(db, job)
        db.add.assert_called_once_with(job)
        db.flush.assert_awaited_once()
        db.commit.assert_not_called()
        self.assertIs(enqueue.await_args.args[0], db)
        self.assertEqual(
            enqueue.await_args.kwargs["payload"]["extras"]["job_id"], str(job.id)
        )

    async def test_satellite_reuses_inflight_and_completed_searches(self):
        db = MagicMock()
        covered = date(2024, 3, 2)
        end = date(2024, 3, 4)
        scanned = SimpleNamespace(
            status="completed",
            progress_json={"bootstrap_catalog_complete": True},
            params_json={"sensor": "S2", "bootstrap_scan_dates": ["2024-03-03"]},
        )
        active = SimpleNamespace(
            status="running",
            params_json={
                "sensor": "S1",
                "bootstrap_scan_dates": ["2024-03-01", "2024-03-04"],
            },
        )
        incomplete = SimpleNamespace(
            status="completed",
            progress_json={},
            params_json={"sensor": "S2", "bootstrap_scan_dates": ["2024-03-04"]},
        )
        plans = [
            SimpleNamespace(
                id=uuid4(),
                status="pending",
                params_json={
                    "sensor": sensor,
                    "date_from": FIRST.isoformat(),
                    "date_to": end.isoformat(),
                },
            )
            for sensor in ("S1", "S2")
        ]
        db.flush = AsyncMock()
        with (
            patch.object(
                bootstrap,
                "_overlapping_jobs",
                AsyncMock(return_value=[scanned, active, incomplete]),
            ),
            patch.object(
                bootstrap,
                "load_existing_scene_dates",
                AsyncMock(return_value={"S1": set(), "S2": {covered}}),
            ),
            patch.object(
                bootstrap, "find_invalid_satellite_lands", AsyncMock(return_value=set())
            ),
            patch.object(
                bootstrap,
                "build_satellite_batch_jobs_async",
                AsyncMock(return_value=([], plans)),
            ),
            patch.object(bootstrap, "stage_satellite_batch_dispatches", AsyncMock()),
            patch.object(
                bootstrap, "_lookup_work_ids", AsyncMock(return_value=["fixture-work"])
            ),
        ):
            response = await bootstrap._queue_satellite(
                db, LAND, start=FIRST, end=end, parent_job_id=uuid4()
            )
        self.assertEqual(response["status"], "queued")
        self.assertEqual(
            plans[0].params_json["bootstrap_scan_dates"], ["2024-03-02", "2024-03-03"]
        )
        self.assertEqual(
            plans[1].params_json["bootstrap_scan_dates"], ["2024-03-01", "2024-03-04"]
        )

    async def test_risk_window_is_passed_to_the_same_session(self):
        db = MagicMock()
        db.run_sync = AsyncMock(side_effect=lambda fn: fn("same-session"))
        end = date(2024, 4, 5)
        with patch(
            "app.services.land_risk.worker.schedule_manual_risk_window",
            return_value=("risk-id", "risk_already_evaluated"),
        ) as schedule:
            response = await bootstrap._queue_risk(db, LAND, start=FIRST, end=end)
        schedule.assert_called_once_with("same-session", "fixture", FIRST, end)
        self.assertEqual(response["reason"], "risk_already_evaluated")


class AuthorizationTests(unittest.IsolatedAsyncioTestCase):
    async def test_operator_scope_comes_from_upstream(self):
        def respond(request):
            if request.method == "POST":
                return httpx.Response(
                    200,
                    json={
                        "code": 200,
                        "data": {
                            "villageToken": "fixture-village",
                            "accountRoleList": [{"accountMobile": "18800000000"}],
                        },
                    },
                )
            return httpx.Response(200, json={"code": 200, "rows": [{"baseId": 38}]})

        factory = httpx.AsyncClient

        def client(**kwargs):
            return factory(transport=httpx.MockTransport(respond), **kwargs)

        with (
            patch(
                "app.middleware.land_bootstrap_auth.httpx.AsyncClient",
                side_effect=client,
            ),
            patch.object(settings, "land_bootstrap_operator_phones", "18800000000"),
        ):
            scope = await require_land_bootstrap_operator("Bearer fixture-bms", "38")
            self.assertEqual(scope, frozenset({"38"}))
            with self.assertRaises(HTTPException) as denied:
                await require_land_bootstrap_operator("Bearer fixture-bms", "99")
            self.assertEqual(denied.exception.status_code, 403)


class RouterTests(unittest.TestCase):
    def test_search_and_dispatch_require_login(self):
        app = FastAPI()
        app.include_router(lands_router)
        with patch.object(limiter, "enabled", False), TestClient(app) as client:
            self.assertEqual(
                client.get("/lands/data-bootstrap/search?q=fixture").status_code, 401
            )
            self.assertEqual(
                client.post(
                    "/lands/fixture/data-bootstrap", json={"start": "2024-03-01"}
                ).status_code,
                401,
            )

    def test_dispatch_requires_claim_and_routes_through_api(self):
        app = FastAPI()
        app.include_router(lands_router)
        app.dependency_overrides[require_land_bootstrap_operator] = lambda: frozenset(
            {"38"}
        )
        db = MagicMock()
        db.scalar = AsyncMock(return_value=LAND)

        async def database():
            yield db

        app.dependency_overrides[get_db] = database
        result = {
            "land_id": "fixture",
            "start": FIRST,
            "end": FIRST,
            "timezone": "Asia/Shanghai",
            "request_job_id": "request",
            **{
                kind: {"status": "queued"}
                for kind in ("satellite", "soil", "weather", "risk")
            },
        }
        with (
            patch.object(limiter, "enabled", False),
            patch(
                "app.routers.lands.bootstrap_land_data", AsyncMock(return_value=result)
            ) as enqueue,
            TestClient(app) as client,
        ):
            payload = {"start": FIRST.isoformat(), "end": FIRST.isoformat()}
            with patch.object(settings, "work_queue_mode", "legacy"):
                self.assertEqual(
                    client.post(
                        "/lands/fixture/data-bootstrap", json=payload
                    ).status_code,
                    503,
                )
            with patch.object(settings, "work_queue_mode", "claim"):
                self.assertEqual(
                    client.post(
                        "/lands/fixture/data-bootstrap", json=payload
                    ).status_code,
                    202,
                )
        enqueue.assert_awaited_once_with(db, LAND, start=FIRST, end=FIRST)

    def test_internal_submission_requires_manual_window_when_global_off(self):
        app = FastAPI()
        app.include_router(risk_router)
        app.dependency_overrides[require_internal_token] = lambda: None
        with (
            patch.object(settings, "land_risk_eval_enabled", False),
            patch(
                "app.routers.internal_land_risk.manual_risk_windows",
                return_value={(FIRST, FIRST)},
            ),
            patch(
                "app.routers.internal_land_risk.SyncSession", return_value=MagicMock()
            ),
            patch(
                "app.routers.internal_land_risk.evaluate_and_persist",
                return_value={"events": []},
            ) as publish,
            TestClient(app) as client,
        ):
            for day, status in ((None, 503), ("2024-03-02", 503), ("2024-03-01", 200)):
                response = client.post(
                    "/internal/land-risk/evaluate",
                    json={
                        "land_id": "fixture",
                        "payload": {"as_of": day},
                    },
                )
                self.assertEqual(response.status_code, status)
        # 仅有 as_of 时仍要校验补数窗，但不得用空包评估当前截面。
        publish.assert_not_called()

        with (
            patch.object(settings, "land_risk_eval_enabled", False),
            patch(
                "app.routers.internal_land_risk.manual_risk_windows",
                return_value={(FIRST, FIRST)},
            ),
            patch(
                "app.routers.internal_land_risk.SyncSession", return_value=MagicMock()
            ),
            patch(
                "app.routers.internal_land_risk.evaluate_and_persist",
                return_value={"events": []},
            ) as publish_obs,
            TestClient(app) as client,
        ):
            response = client.post(
                "/internal/land-risk/evaluate",
                json={
                    "land_id": "fixture",
                    "payload": {
                        "as_of": "2024-03-01",
                        "observations": [
                            {"date": "2024-03-01", "median": 0.5, "qualified": True}
                        ],
                    },
                },
            )
            self.assertEqual(response.status_code, 200)
        publish_obs.assert_called_once()
        self.assertEqual(publish_obs.call_args.kwargs["observation_start"], FIRST)

    def test_receipt_only_queues_windows_with_new_products(self):
        other = date(2024, 7, 1)
        with (
            patch.object(settings, "land_risk_eval_enabled", False),
            patch("app.core.database_sync.SyncSession", return_value=MagicMock()),
            patch(
                "app.services.land_risk.worker.manual_risk_windows",
                return_value={(FIRST, FIRST), (other, other)},
            ),
            patch(
                "app.services.land_risk.worker.schedule_manual_risk_window",
                side_effect=lambda s, land, start, end: (
                    "risk",
                    None if start == FIRST else "risk_already_evaluated",
                ),
            ) as schedule,
            patch("app.services.land_risk.enqueue.register_input") as register,
        ):
            response = evaluate_from_envelope(
                {"land_id": "fixture"}, {"weather_upserts": 1}
            )
        self.assertEqual(response["queued"], ["fixture"])
        self.assertEqual(schedule.call_count, 2)
        register.assert_called_once()
