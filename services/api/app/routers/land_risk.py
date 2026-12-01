"""地块风险已发布结果读取。用户访问不现算。"""

from __future__ import annotations

from typing import Annotated

from fastapi import APIRouter, Depends, HTTPException, Query
from sqlalchemy.ext.asyncio import AsyncSession

from app.core.config import settings
from app.core.database import get_db
from app.middleware.risk_auth import RiskContext, get_risk_context
from app.services.land_risk.reads import risk_alerts, risk_detail, risk_history, risk_summary


async def require_land_risk_read_enabled() -> None:
    """风险表由独立迁移创建，未开放时在查询前返回前端可识别的状态。"""
    if not settings.land_risk_read_enabled:
        raise HTTPException(503, "LAND_RISK_READ_DISABLED")


router = APIRouter(
    tags=["land-risk"], dependencies=[Depends(require_land_risk_read_enabled)]
)
Context = Annotated[RiskContext, Depends(get_risk_context)]
Database = Annotated[AsyncSession, Depends(get_db)]


@router.get("/lands/{land_id}/risk-summary")
async def get_risk_summary(
    land_id: str,
    ctx: Context,
    db: Database,
    season_id: str | None = Query(None),
):
    return await risk_summary(db, land_id, ctx.base_id, season_id)


@router.get("/lands/{land_id}/risks/{risk_id}")
async def get_risk_detail(
    land_id: str,
    risk_id: str,
    ctx: Context,
    db: Database,
):
    return await risk_detail(db, land_id, ctx.base_id, risk_id)


@router.get("/lands/{land_id}/risk-history")
async def get_risk_history(
    land_id: str,
    ctx: Context,
    db: Database,
    season_id: str | None = Query(None),
    limit: int = Query(50, ge=1, le=200),
    offset: int = Query(0, ge=0),
):
    return await risk_history(
        db, land_id, ctx.base_id, season_id=season_id, limit=limit, offset=offset
    )

@router.get("/lands/{land_id}/risk-alerts")
async def get_risk_alerts(
    land_id: str,
    ctx: Context,
    db: Database,
    season_id: str | None = Query(None),
):
    return await risk_alerts(db, land_id, ctx.base_id, season_id)
