"""按单个地块一键下发卫星补数、天气、土壤和风险登记。

本模块只编排既有队列：卫星走 10km 共享 `satellite_batch`，天气/土壤走
已有 `weather_backfill` / `soil_fetch` work_items，风险登记 `land_risk_jobs`，
不新增风险计算用的 work_item 类型，也不等待下载完成。
请求窗内已入库的卫星日期、已有天气日和可用土壤剖面会自动跳过，只补缺口；
不要因为地块曾经有过任何数据就把整段请求跳掉。
"""

from __future__ import annotations

import asyncio
import uuid
from datetime import date, datetime, timedelta, timezone
from typing import Any
from zoneinfo import ZoneInfo

from sqlalchemy import func, or_, select, text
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
from app.models.tables import (
    Job,
    LandParcel,
    SoilFieldSummary,
    SoilProfile,
    WeatherDaily,
    WorkItem,
)
from app.services.satellite_batch import (
    build_satellite_batch_jobs_async,
    find_invalid_satellite_lands,
    stage_satellite_batch_dispatches,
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


MAX_WEATHER_GAP_TASKS = 12
_RISK_INPUT_LOOKBACK_DAYS = 550


def iter_days(start: date, end: date):
    cursor = start
    while cursor <= end:
        yield cursor
        cursor += timedelta(days=1)


def missing_date_ranges(
    start: date, end: date, existing: set[date]
) -> list[tuple[date, date]]:
    """把窗口内缺失的日期合并成闭区间，已有日期保持不动。"""
    missing = [day for day in iter_days(start, end) if day not in existing]
    if not missing:
        return []
    ranges: list[tuple[date, date]] = []
    run_start = previous = missing[0]
    for day in missing[1:]:
        if day == previous + timedelta(days=1):
            previous = day
            continue
        ranges.append((run_start, previous))
        run_start = previous = day
    ranges.append((run_start, previous))
    return ranges


def collapse_date_ranges(
    ranges: list[tuple[date, date]], *, limit: int = MAX_WEATHER_GAP_TASKS
) -> tuple[list[tuple[date, date]], bool]:
    if len(ranges) <= limit:
        return ranges, False
    return [(ranges[0][0], ranges[-1][1])], True


def range_fully_covered(start: date, end: date, existing: set[date]) -> bool:
    if start > end:
        return True
    return all(day in existing for day in iter_days(start, end))


async def load_existing_scene_dates(
    db: AsyncSession, land_id: str, start: date, end: date
) -> dict[str, set[date]]:
    """读取窗口内已入库的非去云 S1/S2 日期；去云产品不算正式已覆盖。"""
    from app.core.agri_classify import decloud_scene_id_sql

    result: dict[str, set[date]] = {"S1": set(), "S2": set()}
    query = text(
        f"""
        SELECT sensor, date
        FROM agric_satellite.parcel_scene_products
        WHERE land_id = :land_id
          AND sensor IN ('S1', 'S2')
          AND date >= :date_from AND date <= :date_to
          AND NOT ({decloud_scene_id_sql()})
          AND LOWER(COALESCE(NULLIF(BTRIM(product_source), ''),
                NULLIF(BTRIM(pixel_data->>'source'), ''), ''))
              <> 'uncrtaints_decloud'
        """
    )
    rows = await db.execute(
        query, {"land_id": land_id, "date_from": start, "date_to": end}
    )
    for sensor, scene_date in rows:
        if scene_date is not None and sensor in result:
            result[str(sensor).upper()].add(scene_date)
    return result


async def load_existing_weather_dates(
    db: AsyncSession, land_id: str, start: date, end: date
) -> set[date]:
    """已有可用天气日：至少有气温或降水，空壳行不算覆盖。"""
    rows = (
        (
            await db.execute(
                select(WeatherDaily.date).where(
                    WeatherDaily.land_id == land_id,
                    WeatherDaily.date >= start,
                    WeatherDaily.date <= end,
                    or_(
                        WeatherDaily.temperature_2m_mean.is_not(None),
                        WeatherDaily.temperature_2m_max.is_not(None),
                        WeatherDaily.precipitation_sum.is_not(None),
                    ),
                )
            )
        )
        .scalars()
        .all()
    )
    return {day for day in rows if day is not None}


async def has_usable_soil_profile(db: AsyncSession, land_id: str) -> bool:
    summary = await db.scalar(
        select(SoilFieldSummary.id).where(SoilFieldSummary.land_id == land_id).limit(1)
    )
    if summary is not None:
        return True
    profile = await db.scalar(
        select(SoilProfile.id).where(SoilProfile.land_id == land_id).limit(1)
    )
    return profile is not None


async def newest_risk_input_at(
    db: AsyncSession, land_id: str, *, end: date
) -> datetime | None:
    """最近一次会影响 stored-products 评估的产品或天气入库时间。"""
    start = end - timedelta(days=_RISK_INPUT_LOOKBACK_DAYS)
    scene_at = (
        await db.execute(
            text(
                """
                SELECT max(ingested_at)
                FROM agric_satellite.parcel_scene_products
                WHERE land_id = :land_id
                  AND date <= :date_to
                """
            ),
            {"land_id": land_id, "date_to": end},
        )
    ).scalar()
    weather_at = await db.scalar(
        select(func.max(WeatherDaily.updated_at)).where(
            WeatherDaily.land_id == land_id,
            WeatherDaily.date >= start,
            WeatherDaily.date <= end,
        )
    )
    stamps = [
        value if value.tzinfo else value.replace(tzinfo=timezone.utc)
        for value in (scene_at, weather_at)
        if value is not None
    ]
    return max(stamps) if stamps else None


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
    existing = await load_existing_scene_dates(db, land.land_id, start, end)
    existing_note = (
        f"window already has {len(existing['S2'])} S2 dates and "
        f"{len(existing['S1'])} S1 dates"
    )
    try:
        _, jobs = await build_satellite_batch_jobs_async(
            [land],
            date_from=start,
            date_to=end,
            sensors=("S1", "S2"),
            force=False,
            parent_job_id=parent_job_id,
            job_land_id=land.land_id,
            extra_params=dict(BYPASS_EXTRAS),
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
    kept = []
    skipped_chunks = 0
    for job in jobs:
        params = job.params_json or {}
        sensor = str(params.get("sensor") or "").upper()
        try:
            chunk_start = date.fromisoformat(str(params.get("date_from"))[:10])
            chunk_end = date.fromisoformat(str(params.get("date_to"))[:10])
        except (TypeError, ValueError):
            kept.append(job)
            continue
        covered = existing.get(sensor, set())
        if range_fully_covered(chunk_start, chunk_end, covered):
            skipped_chunks += 1
            continue
        kept.append(job)
    if not kept:
        return _side(
            status="skipped",
            reason="satellite_already_present",
            note=(
                f"{existing_note}; every planned S1/S2 chunk in the window "
                "already has ingested dates, so no download jobs were queued"
            ),
        )
    db.add_all(kept)
    await stage_satellite_batch_dispatches(
        db,
        kept,
        priority=MANUAL_TASK_PRIORITY,
        extras=dict(BYPASS_EXTRAS),
    )
    await db.flush()
    job_ids = [job.id for job in kept if job.status != "failed"]
    if not job_ids:
        return _side(
            status="skipped",
            reason="no_satellite_jobs",
            job_ids=[str(job.id) for job in kept],
            note=existing_note,
        )
    work_ids = await _lookup_work_ids(db, parent_ids=job_ids)
    return _side(
        status="queued",
        job_ids=[str(item) for item in job_ids],
        work_item_ids=work_ids,
        note=(
            f"{existing_note}; queued {len(job_ids)} jobs for remaining dates/sensors"
            + (
                f", skipped {skipped_chunks} already-complete chunks"
                if skipped_chunks
                else ""
            )
            + "; already ingested dates will not be re-downloaded"
        ),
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
        return _side(status="skipped", reason=reason, note=message)
    existing = await load_existing_weather_dates(
        db, land.land_id, window.start, window.end
    )
    total_days = (window.end - window.start).days + 1
    ranges = missing_date_ranges(window.start, window.end, existing)
    if not ranges:
        return _side(
            status="skipped",
            reason="weather_already_present",
            note=(
                f"{total_days} historical days "
                f"({window.start.isoformat()} to {window.end.isoformat()}) "
                "already exist in weather_daily"
            ),
        )
    queued_ranges, collapsed = collapse_date_ranges(ranges)
    job_ids: list[str] = []
    work_ids: list[str] = []
    task_ids: list[str] = []
    missing_days = sum((item[1] - item[0]).days + 1 for item in ranges)
    for index, (gap_start, gap_end) in enumerate(queued_ranges):
        job = Job(
            land_id=land.land_id,
            type="weather_backfill",
            status="pending",
            parent_job_id=parent_job_id,
            params_json={
                "date_from": gap_start.isoformat(),
                "date_to": gap_end.isoformat(),
                **BYPASS_EXTRAS,
            },
        )
        db.add(job)
        await db.flush()
        task_id = str(uuid.uuid5(job.id, f"weather-backfill-{index}"))
        extras = {
            "date_from": gap_start.isoformat(),
            "date_to": gap_end.isoformat(),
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
            if not job_ids:
                return _side(
                    status="skipped",
                    reason="publish_failed",
                    job_ids=[str(job.id)],
                    note=str(exc)[:300],
                )
            break
        job_ids.append(str(job.id))
        task_ids.append(published)
        work_ids.extend(
            await _lookup_work_ids(
                db, keys=[f"weather_backfill:{task_id}"], parent_ids=[job.id]
            )
        )
    note = (
        f"queued {missing_days} missing weather days in {len(ranges)} gap(s); "
        f"skipped {len(existing)} existing days"
    )
    if collapsed:
        note += "; adjacent gaps were merged into one fetch window"
    return _side(
        status="queued",
        job_ids=job_ids,
        work_item_ids=work_ids,
        task_ids=task_ids,
        note=note,
    )


async def _queue_soil(
    db: AsyncSession,
    land: LandParcel,
    *,
    parent_job_id: uuid.UUID,
) -> dict[str, Any]:
    if await has_usable_soil_profile(db, land.land_id):
        return _side(
            status="skipped",
            reason="soil_profile_present",
            note="usable soil profile already exists; not a historical series or lab NPK, no forced refresh",
        )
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
        note="no usable soil profile yet; queued current SoilGrids/Polaris refresh, not lab NPK",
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


async def _queue_risk(
    db: AsyncSession,
    land: LandParcel,
    *,
    start: date,
    end: date,
) -> dict[str, Any]:
    from app.models.land_risk import LandRiskJob
    from app.services.land_risk.constants import ALGORITHM_VERSION_PHASE1, CAP_BUNDLE
    from app.services.land_risk.worker import _RECOMPUTE_KEY

    existing_job = await db.scalar(
        select(LandRiskJob)
        .where(
            LandRiskJob.land_id == land.land_id,
            LandRiskJob.capability == CAP_BUNDLE,
            LandRiskJob.algorithm_version == ALGORITHM_VERSION_PHASE1,
            LandRiskJob.input_signature == _RECOMPUTE_KEY,
        )
        .order_by(LandRiskJob.updated_at.desc())
        .limit(1)
    )
    newest = await newest_risk_input_at(db, land.land_id, end=end)
    if existing_job is not None:
        reference = existing_job.completed_at or existing_job.available_at
        if reference is not None and reference.tzinfo is None:
            reference = reference.replace(tzinfo=timezone.utc)
        if existing_job.status in ("pending", "running"):
            if newest is None or (reference is not None and newest <= reference):
                return _side(
                    status="skipped",
                    reason="risk_already_queued",
                    job_ids=[str(existing_job.id)],
                    note="a stored-products risk job is already pending for the same inputs",
                )
        elif existing_job.status == "completed" and existing_job.completed_at:
            if newest is None or newest <= reference:
                return _side(
                    status="skipped",
                    reason="risk_already_evaluated",
                    job_ids=[str(existing_job.id)],
                    note=(
                        "already evaluated from the same ingested products in this "
                        "window; will register again only when new inputs arrive"
                    ),
                )
    risk_job_id = await asyncio.to_thread(register_manual_risk_job, land.land_id)
    return _side(
        status="queued",
        job_ids=[risk_job_id] if risk_job_id else [],
        note=(
            "registered land_risk_jobs for stored products; later scenes still "
            "report via internal evaluate"
        ),
    )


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
        risk = await _queue_risk(db, land, start=start, end=end)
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
    "collapse_date_ranges",
    "has_manual_risk_request",
    "has_usable_soil_profile",
    "load_existing_scene_dates",
    "load_existing_weather_dates",
    "missing_date_ranges",
    "newest_risk_input_at",
    "parse_bootstrap_instant",
    "range_fully_covered",
    "register_manual_risk_job",
    "resolve_bootstrap_window",
]
