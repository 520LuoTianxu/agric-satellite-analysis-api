"""按单个地块一键下发卫星补数、天气、土壤和风险登记。

本模块只编排既有队列：卫星走 10km 共享 `satellite_batch`，天气/土壤走
已有 `weather_backfill` / `soil_fetch` work_items，风险登记 `land_risk_jobs`，
不新增风险计算用的 work_item 类型，也不等待下载完成。
"""

from __future__ import annotations

import asyncio
import uuid
from datetime import date, datetime
from typing import Any
from zoneinfo import ZoneInfo

from sqlalchemy import or_, select
from sqlalchemy.ext.asyncio import AsyncSession
from sqlalchemy.orm import Session

from agric_satellite_analysis_common.scheduled_land_filter import (
    BYPASS_SCHEDULE_LAND_FILTER_PARAM,
)
from agric_satellite_analysis_common.task_priority import MANUAL_TASK_PRIORITY
from agric_satellite_analysis_common.weather_window import (
    MAX_WEATHER_HISTORY_DAYS,
    resolve_historical_weather_window,
)
from app.core.logging import logger
from app.models.tables import Job, LandParcel, WorkItem
from app.services.satellite_batch import (
    create_satellite_batch_jobs,
    find_invalid_satellite_lands,
)

SHANGHAI = ZoneInfo("Asia/Shanghai")
LAND_DATA_BOOTSTRAP_JOB_TYPE = "land_data_bootstrap"
BYPASS_EXTRAS = {BYPASS_SCHEDULE_LAND_FILTER_PARAM: True}


def parse_bootstrap_instant(value: str, *, field: str) -> datetime:
    """把日期或 ISO 时间解析为 Asia/Shanghai 时刻。无时区时按上海时区理解。"""
    text = (value or "").strip()
    if not text:
        raise ValueError(f"{field} is required")
    if len(text) >= 10 and text[4] == "-" and text[7] == "-":
        date_part = text[:10]
        rest = text[10:]
        if not rest:
            try:
                day = date.fromisoformat(date_part)
            except ValueError as exc:
                raise ValueError(f"{field} must be a date or ISO datetime") from exc
            return datetime(day.year, day.month, day.day, tzinfo=SHANGHAI)
    normalized = text[:-1] + "+00:00" if text.endswith("Z") else text
    try:
        instant = datetime.fromisoformat(normalized)
    except ValueError as exc:
        raise ValueError(f"{field} must be a date or ISO datetime") from exc
    if instant.tzinfo is None:
        instant = instant.replace(tzinfo=SHANGHAI)
    return instant.astimezone(SHANGHAI)


def resolve_bootstrap_window(
    start: str,
    end: str | None,
    *,
    now: datetime | None = None,
) -> tuple[date, date]:
    """解析一键补数时间窗；结束时间缺省为当前 Asia/Shanghai。"""
    current = now or datetime.now(SHANGHAI)
    start_at = parse_bootstrap_instant(start, field="start")
    end_at = parse_bootstrap_instant(end, field="end") if end else current
    start_day = start_at.date()
    end_day = end_at.date()
    if start_day > end_day:
        raise ValueError("start must be no later than end")
    if end_day > current.date():
        raise ValueError("end cannot be later than now")
    return start_day, end_day


def has_manual_risk_request(
    session: Session,
    land_id: str,
    observed_at: datetime | date | None = None,
) -> bool:
    """该地块是否已通过一键补数登记了风险任务，且观测日落在请求窗内。"""
    rows = session.scalars(
        select(Job.params_json)
        .where(
            Job.land_id == land_id,
            Job.type == LAND_DATA_BOOTSTRAP_JOB_TYPE,
            Job.status != "failed",
        )
        .order_by(Job.created_at.desc())
        .limit(20)
    ).all()
    observed_day: date | None
    if observed_at is None:
        observed_day = None
    elif isinstance(observed_at, datetime):
        observed_day = observed_at.astimezone(SHANGHAI).date()
    else:
        observed_day = observed_at
    for params in rows:
        if not isinstance(params, dict) or not params.get("risk_requested"):
            continue
        try:
            window_start = date.fromisoformat(str(params.get("date_from"))[:10])
            window_end = date.fromisoformat(str(params.get("date_to"))[:10])
        except (TypeError, ValueError):
            continue
        if observed_day is None or window_start <= observed_day <= window_end:
            return True
    return False


def _side(
    *,
    status: str,
    reason: str | None = None,
    job_ids: list[str] | None = None,
    work_item_ids: list[str] | None = None,
    task_ids: list[str] | None = None,
    note: str | None = None,
) -> dict[str, Any]:
    return {
        "status": status,
        "reason": reason,
        "job_ids": list(job_ids or []),
        "work_item_ids": list(work_item_ids or []),
        "task_ids": list(task_ids or []),
        "note": note,
    }


async def _lookup_work_ids(
    db: AsyncSession,
    *,
    parent_ids: list[uuid.UUID] | None = None,
    keys: list[str] | None = None,
) -> list[str]:
    conditions = []
    if parent_ids:
        conditions.append(WorkItem.parent_job_id.in_(parent_ids))
    if keys:
        conditions.append(WorkItem.idempotency_key.in_(keys))
    if not conditions:
        return []
    rows = (
        (await db.execute(select(WorkItem.id).where(or_(*conditions)))).scalars().all()
    )
    return [str(item) for item in rows]


async def _queue_satellite(
    db: AsyncSession,
    land: LandParcel,
    *,
    start: date,
    end: date,
    parent_job_id: uuid.UUID,
) -> dict[str, Any]:
    invalid = await find_invalid_satellite_lands([land])
    if land.land_id in invalid:
        return _side(status="skipped", reason="invalid_geometry")
    try:
        _, jobs, _ = await create_satellite_batch_jobs(
            db,
            [land],
            date_from=start,
            date_to=end,
            sensors=("S1", "S2"),
            parent_job_id=parent_job_id,
            job_land_id=land.land_id,
            dispatch_priority=MANUAL_TASK_PRIORITY,
            extra_params=dict(BYPASS_EXTRAS),
            dispatch_extras=dict(BYPASS_EXTRAS),
        )
    except ValueError as exc:
        logger.exception(
            "land_data_bootstrap_satellite_failed",
            land_id=land.land_id,
            error=str(exc),
        )
        return _side(
            status="skipped", reason="satellite_dispatch_failed", note=str(exc)[:300]
        )
    queued = [job for job in jobs if job.status != "failed"]
    if not queued:
        return _side(
            status="skipped",
            reason="no_satellite_jobs",
            job_ids=[str(job.id) for job in jobs],
        )
    await db.flush()
    job_ids = [job.id for job in queued]
    work_ids = await _lookup_work_ids(db, parent_ids=job_ids)
    return _side(
        status="queued",
        job_ids=[str(item) for item in job_ids],
        work_item_ids=work_ids,
    )


def _publish_domain_task(
    *,
    type: str,
    land_id: str,
    extras: dict[str, Any],
    task_id: str,
) -> str:
    from app.mq_publish import publish_api_task

    return publish_api_task(
        type=type,
        land_id=land_id,
        extras=extras,
        task_id=task_id,
        priority=MANUAL_TASK_PRIORITY,
    )


async def _queue_weather(
    db: AsyncSession,
    land: LandParcel,
    *,
    start: date,
    end: date,
    parent_job_id: uuid.UUID,
) -> dict[str, Any]:
    try:
        window = resolve_historical_weather_window(date_from=start, date_to=end)
    except ValueError as exc:
        reason = "weather_window_invalid"
        message = str(exc)
        if "exceeds" in message:
            reason = "weather_window_too_long"
        elif "historical end date" in message:
            reason = "weather_not_yet_historical"
        return _side(
            status="skipped",
            reason=reason,
            note=message,
        )
    job = Job(
        land_id=land.land_id,
        type="weather_backfill",
        status="pending",
        parent_job_id=parent_job_id,
        params_json={
            "date_from": window.start.isoformat(),
            "date_to": window.end.isoformat(),
            **BYPASS_EXTRAS,
        },
    )
    db.add(job)
    await db.flush()
    task_id = str(uuid.uuid5(job.id, "weather-backfill"))
    extras = {
        "date_from": window.start.isoformat(),
        "date_to": window.end.isoformat(),
        "job_id": str(job.id),
        **BYPASS_EXTRAS,
    }
    try:
        published = _publish_domain_task(
            type="weather_backfill",
            land_id=land.land_id,
            extras=extras,
            task_id=task_id,
        )
    except Exception as exc:
        logger.exception(
            "land_data_bootstrap_weather_failed",
            land_id=land.land_id,
            error=str(exc),
        )
        job.status = "failed"
        job.error = str(exc)[:3900]
        return _side(
            status="skipped",
            reason="publish_failed",
            job_ids=[str(job.id)],
            note=str(exc)[:300],
        )
    key = f"weather_backfill:{task_id}"
    work_ids = await _lookup_work_ids(db, keys=[key], parent_ids=[job.id])
    return _side(
        status="queued",
        job_ids=[str(job.id)],
        work_item_ids=work_ids,
        task_ids=[published],
        note=(
            f"historical weather {window.start.isoformat()} to {window.end.isoformat()}"
            + (
                f"; archive ends yesterday, max {MAX_WEATHER_HISTORY_DAYS} days"
                if window.end != end or window.start != start
                else ""
            )
        ),
    )


async def _queue_soil(
    db: AsyncSession,
    land: LandParcel,
    *,
    parent_job_id: uuid.UUID,
) -> dict[str, Any]:
    job = Job(
        land_id=land.land_id,
        type="soil_fetch",
        status="pending",
        parent_job_id=parent_job_id,
        params_json=dict(BYPASS_EXTRAS),
    )
    db.add(job)
    await db.flush()
    task_id = str(uuid.uuid5(job.id, "soil-fetch"))
    extras = {"job_id": str(job.id), **BYPASS_EXTRAS}
    try:
        published = _publish_domain_task(
            type="soil_fetch",
            land_id=land.land_id,
            extras=extras,
            task_id=task_id,
        )
    except Exception as exc:
        logger.exception(
            "land_data_bootstrap_soil_failed",
            land_id=land.land_id,
            error=str(exc),
        )
        job.status = "failed"
        job.error = str(exc)[:3900]
        return _side(
            status="skipped",
            reason="publish_failed",
            job_ids=[str(job.id)],
            note=str(exc)[:300],
        )
    key = f"soil_fetch:{job.id}"
    work_ids = await _lookup_work_ids(db, keys=[key], parent_ids=[job.id])
    return _side(
        status="queued",
        job_ids=[str(job.id)],
        work_item_ids=work_ids,
        task_ids=[published],
        note="current soil profile refresh (SoilGrids/Polaris); not a historical series or lab NPK",
    )


def register_manual_risk_job(land_id: str) -> str | None:
    """为该地块登记/唤醒一条 stored-products 风险任务，供 API 本机 worker 消费。"""
    from app.core.database_sync import SyncSession
    from app.models.land_risk import LandRiskJob
    from app.services.land_risk.constants import ALGORITHM_VERSION_PHASE1, CAP_BUNDLE
    from app.services.land_risk.worker import schedule_land_risk

    session = SyncSession()
    try:
        schedule_land_risk(session, land_id, datetime.now(tz=SHANGHAI).astimezone())
        session.commit()
        job_id = session.scalar(
            select(LandRiskJob.id)
            .where(
                LandRiskJob.land_id == land_id,
                LandRiskJob.capability == CAP_BUNDLE,
                LandRiskJob.algorithm_version == ALGORITHM_VERSION_PHASE1,
            )
            .order_by(LandRiskJob.updated_at.desc())
            .limit(1)
        )
        return str(job_id) if job_id else None
    except Exception:
        session.rollback()
        raise
    finally:
        session.close()


async def bootstrap_land_data(
    db: AsyncSession,
    land: LandParcel,
    *,
    start: date,
    end: date,
) -> dict[str, Any]:
    """下发单地块补数与风险登记，立即返回已排队的任务标识。"""
    parent = Job(
        land_id=land.land_id,
        type=LAND_DATA_BOOTSTRAP_JOB_TYPE,
        status="pending",
        params_json={
            "date_from": start.isoformat(),
            "date_to": end.isoformat(),
            "timezone": "Asia/Shanghai",
            "risk_requested": True,
            **BYPASS_EXTRAS,
        },
    )
    db.add(parent)
    await db.flush()

    satellite = await _queue_satellite(
        db, land, start=start, end=end, parent_job_id=parent.id
    )
    weather = await _queue_weather(
        db, land, start=start, end=end, parent_job_id=parent.id
    )
    soil = await _queue_soil(db, land, parent_job_id=parent.id)

    risk = _side(status="skipped", reason="land_risk_unavailable")
    try:
        risk_job_id = await asyncio.to_thread(register_manual_risk_job, land.land_id)
        risk = _side(
            status="queued",
            job_ids=[risk_job_id] if risk_job_id else [],
            note="registered land_risk_jobs for stored products in the window; later scenes still report via internal evaluate",
        )
    except Exception as exc:
        logger.exception(
            "land_data_bootstrap_risk_failed",
            land_id=land.land_id,
            error=str(exc),
        )
        risk = _side(
            status="skipped", reason="land_risk_unavailable", note=str(exc)[:300]
        )

    parent.params_json = {
        **(parent.params_json or {}),
        "satellite": satellite,
        "weather": weather,
        "soil": soil,
        "risk": risk,
    }
    parent.status = "completed"
    parent.finished_at = datetime.now(tz=SHANGHAI).astimezone()
    await db.commit()
    return {
        "land_id": land.land_id,
        "start": start,
        "end": end,
        "timezone": "Asia/Shanghai",
        "request_job_id": str(parent.id),
        "satellite": satellite,
        "weather": weather,
        "soil": soil,
        "risk": risk,
    }


__all__ = [
    "BYPASS_EXTRAS",
    "LAND_DATA_BOOTSTRAP_JOB_TYPE",
    "SHANGHAI",
    "bootstrap_land_data",
    "has_manual_risk_request",
    "parse_bootstrap_instant",
    "register_manual_risk_job",
    "resolve_bootstrap_window",
]
