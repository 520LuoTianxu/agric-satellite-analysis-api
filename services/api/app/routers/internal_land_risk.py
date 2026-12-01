"""内部报送已持久化产品上的风险观测。下载机不得直连 API 库。"""

from __future__ import annotations

from datetime import datetime, timezone
from typing import Any

from fastapi import APIRouter, HTTPException
from pydantic import BaseModel, Field
from starlette.concurrency import run_in_threadpool

from app.middleware.internal_auth import InternalAuth
from app.core.config import settings
from app.core.database_sync import SyncSession
from app.core.logging import logger
from app.services.land_risk.enqueue import _dt, evaluate_and_persist
from app.services.land_risk.worker import SHANGHAI, manual_risk_windows

router = APIRouter(prefix="/internal/land-risk", tags=["internal-land-risk"])


class RiskEvaluateRequest(BaseModel):
    land_id: str
    payload: dict[str, Any] = Field(default_factory=dict)


class RiskEvaluateResponse(BaseModel):
    ok: bool = True
    land_id: str
    season_id: str | None = None
    event_count: int = 0


@router.post("/evaluate", response_model=RiskEvaluateResponse)
async def evaluate_submitted(
    body: RiskEvaluateRequest,
    _: InternalAuth,
):
    """接收下载机或 API 在产品入库之后报送的结构化观测并落库。"""
    if not body.land_id.strip():
        raise HTTPException(400, "缺少地块 ID")

    requested_as_of = None
    if not settings.land_risk_eval_enabled:
        requested_as_of = _dt(body.payload.get("as_of"))
        if requested_as_of is None:
            raise HTTPException(503, "LAND_RISK_EVAL_DISABLED")

    def _run() -> dict[str, Any]:
        session = SyncSession()
        try:
            land_id = body.land_id.strip()
            observation_start = None
            if requested_as_of is not None:
                day = requested_as_of.astimezone(SHANGHAI).date()
                observation_start = min(
                    (
                        start
                        for start, end in manual_risk_windows(session, land_id)
                        if start <= day <= end
                    ),
                    default=None,
                )
                if observation_start is None:
                    raise HTTPException(503, "LAND_RISK_EVAL_DISABLED")
            result = evaluate_and_persist(
                session, land_id, body.payload, observation_start=observation_start
            )
            # 已有产品按季回放历史季与当前截面，不因这次单截面落库而跳过未发布的季。
            from app.models.tables import LandParcel
            from app.services.land_risk.season_replay import (
                authorized_replay_window,
                replay_seasons_from_stored,
            )
            from app.services.land_risk.worker import _HISTORY_DAYS

            land = session.get(LandParcel, land_id)
            if land is not None and land.deleted_at is None:
                now = datetime.now(timezone.utc)
                authorized = manual_risk_windows(session, land_id)
                # 开关关闭时只回放已授权的补数窗；未授权则跳过按季回放。
                if settings.land_risk_eval_enabled or authorized:
                    window = authorized_replay_window(
                        session,
                        land_id,
                        now.astimezone(SHANGHAI).date(),
                        history_days=_HISTORY_DAYS,
                    )
                    replay = replay_seasons_from_stored(
                        session, land, now, window=window
                    )
                    result = {**result, "season_replay": replay}
            session.commit()
            return result
        except HTTPException:
            session.rollback()
            raise
        except Exception:
            session.rollback()
            logger.exception("internal_land_risk_evaluate_failed", land_id=body.land_id)
            raise
        finally:
            session.close()

    try:
        result = await run_in_threadpool(_run)
    except HTTPException:
        raise
    except Exception as exc:
        raise HTTPException(500, "风险评估落库失败") from exc
    return RiskEvaluateResponse(
        ok=True,
        land_id=body.land_id,
        season_id=result.get("season_id"),
        event_count=len(result.get("events") or [])
        + sum(
            item.get("event_count") or 0
            for item in (result.get("season_replay") or {}).get("published") or []
        ),
    )
