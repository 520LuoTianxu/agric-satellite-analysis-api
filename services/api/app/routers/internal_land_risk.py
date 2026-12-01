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


def payload_has_evaluation_inputs(body: dict[str, Any] | None) -> bool:
    """仅有 as_of、没有观测或专项输入时，不能当作一次完整的当前评估。"""
    if not body:
        return False
    for key in (
        "observations",
        "quality",
        "greenup",
        "emergence",
        "fingerprint",
        "ponding",
        "ponding_events",
        "moisture",
        "wind_events",
        "rain_windows",
    ):
        if body.get(key):
            return True
    return False


def run_internal_land_risk_evaluate(
    session,
    land_id: str,
    payload: dict[str, Any] | None,
    *,
    now: datetime | None = None,
    eval_enabled: bool | None = None,
) -> dict[str, Any]:
    """内部评估入口：完整 payload 才写当前截面，然后按已入库产品回放各季。"""
    from app.models.tables import LandParcel
    from app.services.land_risk.season_replay import (
        authorized_replay_window,
        replay_seasons_from_stored,
    )
    from app.services.land_risk.worker import _HISTORY_DAYS

    body = payload or {}
    enabled = settings.land_risk_eval_enabled if eval_enabled is None else eval_enabled
    observation_start = None
    requested_as_of = None if enabled else _dt(body.get("as_of"))
    if not enabled:
        if requested_as_of is None:
            raise HTTPException(503, "LAND_RISK_EVAL_DISABLED")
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

    if payload_has_evaluation_inputs(body):
        result = evaluate_and_persist(
            session, land_id, body, observation_start=observation_start
        )
    else:
        # 补偿或只带 as_of 的请求不得用空包覆盖已发布的当前截面。
        result = {
            "land_id": land_id,
            "season_id": None,
            "events": [],
            "persist": {"status": "skipped_empty_payload"},
        }

    land = session.get(LandParcel, land_id)
    if land is not None and land.deleted_at is None:
        moment = now or datetime.now(timezone.utc)
        authorized = manual_risk_windows(session, land_id)
        if enabled or authorized:
            window = authorized_replay_window(
                session,
                land_id,
                moment.astimezone(SHANGHAI).date(),
                history_days=_HISTORY_DAYS,
            )
            replay = replay_seasons_from_stored(session, land, moment, window=window)
            result = {**result, "season_replay": replay}
    return result


@router.post("/evaluate", response_model=RiskEvaluateResponse)
async def evaluate_submitted(
    body: RiskEvaluateRequest,
    _: InternalAuth,
):
    """接收下载机或 API 在产品入库之后报送的结构化观测并落库。"""
    if not body.land_id.strip():
        raise HTTPException(400, "缺少地块 ID")

    if not settings.land_risk_eval_enabled:
        if _dt(body.payload.get("as_of")) is None:
            raise HTTPException(503, "LAND_RISK_EVAL_DISABLED")

    def _run() -> dict[str, Any]:
        session = SyncSession()
        try:
            result = run_internal_land_risk_evaluate(
                session, body.land_id.strip(), body.payload
            )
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
