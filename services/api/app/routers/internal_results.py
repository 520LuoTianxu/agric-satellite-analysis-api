"""Internal result apply endpoint (D3) — mirror mq_result_writer upserts over HTTP."""

from __future__ import annotations

import asyncio
from typing import Any

from fastapi import APIRouter, HTTPException, Request
from pydantic import BaseModel, Field

from app.middleware.internal_auth import InternalAuth
from app.core.logging import logger

router = APIRouter(prefix="/internal/results", tags=["internal-results"])


class ApplyRequest(BaseModel):
    """ResultMessage-like or domain inline payload.

    Same shapes accepted by ``agric_satellite_analysis_common.result_apply.apply_result_envelope``.
    """

    result: dict[str, Any] = Field(default_factory=dict)
    # Allow top-level fields as convenience (merged into result if result empty-ish)
    status: str | None = None
    payload: dict[str, Any] | None = None
    inline: dict[str, Any] | None = None
    oss_urls: dict[str, Any] | None = None
    extras: dict[str, Any] | None = None
    error: str | None = None
    kind: str | None = None


class ApplyResponse(BaseModel):
    ok: bool = True
    stats: dict[str, Any] = Field(default_factory=dict)


class CacheResponse(BaseModel):
    ok: bool = True
    result_id: str
    queued: bool
    ttl_seconds: int


def _envelope_from_body(body: ApplyRequest) -> dict[str, Any]:
    env = dict(body.result or {})
    if body.status is not None:
        env.setdefault("status", body.status)
    if body.payload is not None:
        env.setdefault("payload", body.payload)
    if body.inline is not None:
        env.setdefault("inline", body.inline)
    if body.oss_urls is not None:
        env.setdefault("oss_urls", body.oss_urls)
    if body.extras is not None:
        env.setdefault("extras", body.extras)
    if body.error is not None:
        env.setdefault("error", body.error)
    if body.kind is not None:
        env.setdefault("kind", body.kind)
        # Promote known domain fields from result root when kind set at top
        if body.kind and "kind" not in (body.result or {}):
            # If caller put domain fields only on body.result already, fine;
            # otherwise kind alone at top means result may hold the rest.
            pass
    return env


@router.post("/apply", response_model=ApplyResponse)
async def apply_results(
    body: ApplyRequest,
    _: InternalAuth,
):
    """Apply assessment/season job updates + weather/soil/scene upserts.

    Prefer ``POST /v1/internal/work/{id}/complete`` when a work_item lease
    exists; use this endpoint for legacy/MQ-free result delivery without a
    claim lease (e.g. weather/soil bulk after Celery finishes).
    """
    from agric_satellite_analysis_common.result_apply import apply_result_envelope

    envelope = _envelope_from_body(body)
    stats = await asyncio.to_thread(apply_result_envelope, envelope)
    ok = "error" not in stats
    if ok:
        from app.services.agri_alerts import evaluate_alerts_for_scene_result

        try:
            await asyncio.to_thread(evaluate_alerts_for_scene_result, envelope, stats)
        except Exception as exc:
            logger.exception("internal_scene_alert_evaluation_failed", error=str(exc))
        try:
            from app.services.land_risk.enqueue import evaluate_from_envelope

            await asyncio.to_thread(evaluate_from_envelope, envelope, stats)
        except Exception as risk_exc:
            logger.exception(
                "internal_scene_land_risk_evaluation_failed", error=str(risk_exc)
            )
    return ApplyResponse(ok=ok, stats=stats)


@router.post("/cache", response_model=CacheResponse)
async def cache_results(
    body: ApplyRequest,
    request: Request,
    _: InternalAuth,
):
    """仅缓存下载机结果通知，实际 OSS 下载和 PG 入库由 API 后台消费完成。"""
    from app.services.scene_result_cache import enqueue_scene_result

    envelope = _envelope_from_body(body)
    try:
        # 优先复用应用生命周期管理的Redis客户端；无lifespan上下文时由服务层兼容创建。
        redis_client = getattr(request.app.state, "redis_client", None)
        cached = await enqueue_scene_result(envelope, redis_client)
    except ValueError as exc:
        raise HTTPException(status_code=422, detail=str(exc)) from exc
    except Exception as exc:
        logger.exception("satellite_scene_result_cache_failed", error=str(exc))
        raise HTTPException(
            status_code=503,
            detail="satellite result cache unavailable",
        ) from exc
    return CacheResponse(**cached)
