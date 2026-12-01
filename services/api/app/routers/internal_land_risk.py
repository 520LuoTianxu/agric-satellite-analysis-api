"""内部报送已持久化产品上的风险观测。下载机不得直连 API 库。"""

from __future__ import annotations

from typing import Any

from fastapi import APIRouter, HTTPException
from pydantic import BaseModel, Field
from starlette.concurrency import run_in_threadpool

from app.middleware.internal_auth import InternalAuth
from app.core.config import settings
from app.core.database_sync import SyncSession
from app.core.logging import logger
from app.services.land_data_bootstrap import has_manual_risk_request
from app.services.land_risk.enqueue import evaluate_and_persist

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

    def _run() -> dict[str, Any]:
        session = SyncSession()
        try:
            if not settings.land_risk_eval_enabled and not has_manual_risk_request(
                session, body.land_id.strip()
            ):
                raise HTTPException(503, "LAND_RISK_EVAL_DISABLED")
            result = evaluate_and_persist(session, body.land_id.strip(), body.payload)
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
        event_count=len(result.get("events") or []),
    )
