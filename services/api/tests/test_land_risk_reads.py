"""风险读接口鉴权：跨租户不能取得摘要或事件。"""

from __future__ import annotations

import unittest
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock, patch

from fastapi import FastAPI, HTTPException
from fastapi.testclient import TestClient

from app.core.config import settings
from app.core.database import get_db
from app.middleware.internal_auth import require_internal_token
from app.middleware.risk_auth import get_risk_context
from app.routers.internal_land_risk import router as internal_land_risk_router
from app.routers.land_risk import router as land_risk_router
from app.services.land_risk.reads import authorized_land, risk_detail, risk_summary


class FakeDB:
    def __init__(self, lands: dict[str, SimpleNamespace]):
        self.lands = lands

    async def get(self, _model, key):
        return self.lands.get(str(key))


class RolloutTests(unittest.TestCase):
    def test_land_risk_flag_code_defaults_are_enabled(self):
        from app.core.config import Settings

        for name in (
            "land_risk_read_enabled",
            "land_risk_eval_enabled",
            "land_risk_alert_projection_enabled",
        ):
            with self.subTest(name=name):
                self.assertIs(Settings.model_fields[name].default, True)

    def test_disabled_read_routes_do_not_open_database_before_migration(self):
        app = FastAPI()
        app.include_router(land_risk_router)

        async def no_db():
            raise AssertionError("closed feature must not open a database session")

        app.dependency_overrides[get_db] = no_db
        # 显式关闭时仍返回 503，不依赖代码默认值。
        with (
            patch.object(settings, "land_risk_read_enabled", False),
            TestClient(app) as client,
        ):
            for path in (
                "/lands/A/risk-summary",
                "/lands/A/risk-alerts",
                "/lands/A/risk-history",
                "/lands/A/risks/event",
            ):
                with self.subTest(path=path):
                    reply = client.get(path, headers={"Hr-Base-Id": "38"})
                    self.assertEqual(reply.status_code, 503)
                    self.assertEqual(reply.json()["detail"], "LAND_RISK_READ_DISABLED")

    def test_default_enabled_read_routes_pass_the_feature_flag(self):
        app = FastAPI()
        app.include_router(land_risk_router)

        async def fake_db():
            return object()

        async def fake_ctx():
            return SimpleNamespace(base_id="38", user_id=None)

        app.dependency_overrides[get_db] = fake_db
        app.dependency_overrides[get_risk_context] = fake_ctx
        with (
            patch("app.routers.land_risk.risk_summary", new=AsyncMock(return_value={"ok": True})),
            patch("app.routers.land_risk.risk_alerts", new=AsyncMock(return_value={"items": []})),
            patch("app.routers.land_risk.risk_history", new=AsyncMock(return_value={"items": []})),
            patch("app.routers.land_risk.risk_detail", new=AsyncMock(return_value={"ok": True})),
            TestClient(app) as client,
        ):
            for path in (
                "/lands/A/risk-summary",
                "/lands/A/risk-alerts",
                "/lands/A/risk-history",
                "/lands/A/risks/event",
            ):
                with self.subTest(path=path):
                    reply = client.get(path, headers={"Hr-Base-Id": "38"})
                    self.assertNotEqual(reply.json().get("detail"), "LAND_RISK_READ_DISABLED")
                    self.assertEqual(reply.status_code, 200)

    def test_disabled_internal_evaluation_does_not_open_database(self):
        app = FastAPI()
        app.include_router(internal_land_risk_router)
        app.dependency_overrides[require_internal_token] = lambda: None
        session = MagicMock()
        with (
            patch.object(settings, "land_risk_eval_enabled", False),
            patch("app.routers.internal_land_risk.SyncSession", return_value=session) as db_factory,
            patch(
                "app.routers.internal_land_risk.evaluate_and_persist",
                side_effect=AssertionError("must not evaluate without a request"),
            ),
            TestClient(app) as client,
        ):
            reply = client.post("/internal/land-risk/evaluate", json={"land_id": "A"})
            self.assertEqual(reply.status_code, 503)
            self.assertEqual(reply.json()["detail"], "LAND_RISK_EVAL_DISABLED")
            db_factory.assert_not_called()
            session.commit.assert_not_called()

    def test_default_enabled_internal_evaluation_enters_handler(self):
        app = FastAPI()
        app.include_router(internal_land_risk_router)
        app.dependency_overrides[require_internal_token] = lambda: None
        session = MagicMock()
        with (
            patch("app.routers.internal_land_risk.SyncSession", return_value=session) as db_factory,
            patch(
                "app.routers.internal_land_risk.evaluate_and_persist",
                return_value={"season_id": "s1", "events": [1]},
            ) as publish,
            TestClient(app) as client,
        ):
            reply = client.post("/internal/land-risk/evaluate", json={"land_id": "A"})
            self.assertNotEqual(reply.json().get("detail"), "LAND_RISK_EVAL_DISABLED")
            self.assertEqual(reply.status_code, 200)
            db_factory.assert_called()
            # 只有 land_id、没有观测时不得用空包写当前截面，但仍进入回放入口并提交。
            publish.assert_not_called()
            session.commit.assert_called_once()


class RiskAuthTests(unittest.IsolatedAsyncioTestCase):
    async def test_missing_base_header_is_rejected(self):
        with self.assertRaises(HTTPException) as error:
            await get_risk_context(hr_base_id=None, account_id="209")
        self.assertEqual(error.exception.status_code, 400)

    async def test_xianghe_can_omit_account_id(self):
        ctx = await get_risk_context(hr_base_id="38", account_id=None)
        self.assertEqual(ctx.base_id, "38")
        self.assertIsNone(ctx.user_id)

    async def test_foreign_land_is_not_found(self):
        db = FakeDB(
            {
                "A": SimpleNamespace(land_id="A", base_id="38", deleted_at=None),
                "B": SimpleNamespace(land_id="B", base_id="39", deleted_at=None),
            }
        )
        land = await authorized_land(db, "A", "38")
        self.assertEqual(land.land_id, "A")
        with self.assertRaises(HTTPException) as error:
            await authorized_land(db, "B", "38")
        self.assertEqual(error.exception.status_code, 404)
        with self.assertRaises(HTTPException) as error:
            await authorized_land(db, "A", "39")
        self.assertEqual(error.exception.status_code, 404)

    async def test_summary_and_detail_hide_foreign_tenant(self):
        land_a = SimpleNamespace(land_id="A", base_id="38", deleted_at=None)
        db = FakeDB({"A": land_a})
        db.execute = AsyncMock(side_effect=AssertionError("should not query after 404"))
        with self.assertRaises(HTTPException) as error:
            await risk_summary(db, "A", "39", None)
        self.assertEqual(error.exception.status_code, 404)
        with self.assertRaises(HTTPException) as error:
            await risk_detail(db, "A", "39", "11111111-1111-1111-1111-111111111111")
        self.assertEqual(error.exception.status_code, 404)
        self.assertFalse(db.execute.called)


if __name__ == "__main__":
    unittest.main()
