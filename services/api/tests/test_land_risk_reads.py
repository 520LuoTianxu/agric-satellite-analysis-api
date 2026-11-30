"""风险读接口鉴权：跨租户不能取得摘要或事件。"""

from __future__ import annotations

import unittest
from types import SimpleNamespace
from unittest.mock import AsyncMock

from fastapi import HTTPException

from app.middleware.risk_auth import get_risk_context
from app.services.land_risk.reads import authorized_land, risk_detail, risk_summary


class FakeDB:
    def __init__(self, lands: dict[str, SimpleNamespace]):
        self.lands = lands

    async def get(self, _model, key):
        return self.lands.get(str(key))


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
