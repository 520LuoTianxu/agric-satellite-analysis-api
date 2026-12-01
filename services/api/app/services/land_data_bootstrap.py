"""按单个地块一键下发卫星补数、天气、土壤和风险登记。

本模块只编排既有队列：卫星走 10km 共享 `satellite_batch`，天气/土壤走
已有 `weather_backfill` / `soil_fetch` work_items，风险登记 `land_risk_jobs`，
不新增风险计算用的 work_item 类型，也不等待下载完成。
请求窗内已入库的卫星日期、已有天气日和可用土壤剖面会自动跳过，只补缺口；
不要因为地块曾经有过任何数据就把整段请求跳掉。
"""

from __future__ import annotations

import uuid
from datetime import date, datetime, timedelta
from typing import Any
from zoneinfo import ZoneInfo

from sqlalchemy import func, or_, select, text
from sqlalchemy.ext.asyncio import AsyncSession

from agric_satellite_analysis_common.scheduled_land_filter import (
    BYPASS_SCHEDULE_LAND_FILTER_PARAM,
)
from agric_satellite_analysis_common.task_priority import MANUAL_TASK_PRIORITY
from agric_satellite_analysis_common.weather_window import (
    resolve_historical_weather_window,
)
from app.core.logging import logger
from app.models.tables import (
    Job,
    LandParcel,
    SoilFieldSummary,
    SoilProfile,
    SoilLayer,
    WeatherDaily,
    WorkItem,
)
from app.services.work_items import enqueue_work_item, work_item_idempotency_key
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
    latest = (
        select(SoilProfile.id)
        .where(SoilProfile.land_id == land_id)
        .order_by(SoilProfile.fetched_at.desc(), SoilProfile.id.desc())
        .limit(1)
        .scalar_subquery()
    )
    # 土壤页读取最新剖面；带不到有效指标的空层或空汇总不能挡住修复。
    profile = await db.scalar(
        select(SoilLayer.id)
        .where(
            SoilLayer.profile_id == latest,
            or_(
                SoilLayer.sand_pct.is_not(None),
                SoilLayer.silt_pct.is_not(None),
                SoilLayer.clay_pct.is_not(None),
                SoilLayer.ph.is_not(None),
                SoilLayer.soc_g_kg.is_not(None),
                SoilLayer.bd_kg_dm3.is_not(None),
                SoilLayer.cec_cmol_kg.is_not(None),
                SoilLayer.nitrogen_g_kg.is_not(None),
                SoilLayer.cfvo_pct.is_not(None),
                SoilLayer.fc_vol_pct.is_not(None),
                SoilLayer.wp_vol_pct.is_not(None),
                SoilLayer.awc_mm.is_not(None),
                SoilLayer.ksat_cm_day.is_not(None),
            ),
        )
        .limit(1)
    )
    if profile is not None:
        return True
    summary = await db.scalar(
        select(SoilFieldSummary.id)
        .where(
            SoilFieldSummary.land_id == land_id,
            SoilFieldSummary.profile_id == latest,
            or_(
                SoilFieldSummary.avg_ph.is_not(None),
                SoilFieldSummary.total_soc_stock_t_ha.is_not(None),
                SoilFieldSummary.rootzone_awc_mm.is_not(None),
                func.nullif(func.btrim(SoilFieldSummary.dominant_texture), "").is_not(
                    None
                ),
            ),
        )
        .limit(1)
    )
    return summary is not None


async def _overlapping_jobs(db, land_id, kind, start, end, statuses):
    return (
        await db.scalars(
            select(Job).where(
                Job.land_id == land_id,
                Job.type == kind,
                Job.status.in_(statuses),
                Job.params_json["date_from"].astext <= end.isoformat(),
                Job.params_json["date_to"].astext >= start.isoformat(),
            )
        )
    ).all()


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
    scanned = {sensor: set() for sensor in existing}
    active = {sensor: set() for sensor in existing}
    today = datetime.now(SHANGHAI).date()
    for job in await _overlapping_jobs(
        db,
        land.land_id,
        "satellite_batch",
        start,
        end,
        ("pending", "running", "completed"),
    ):
        params = job.params_json
        sensor = params.get("sensor")
        days = params.get("bootstrap_scan_dates")
        if sensor not in existing or days is None:
            continue
        if job.status == "completed":
            progress = job.progress_json or {}
            if not progress.get("bootstrap_catalog_complete"):
                continue
            target = scanned[sensor]
        else:
            target = active[sensor]
        # 当天仍可能有新景，只复用已结束日期的成功目录扫描。
        target.update(
            day
            for value in days
            if start <= (day := date.fromisoformat(value)) <= end
            and (job.status != "completed" or day < today)
        )
    existing_note = f"已有 S2 {len(existing['S2'])} 日、S1 {len(existing['S1'])} 日"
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
            status="failed", reason="satellite_dispatch_failed", note=str(exc)[:300]
        )
    kept = []
    for job in jobs:
        params = job.params_json
        sensor = params["sensor"]
        chunk_start = date.fromisoformat(params["date_from"])
        chunk_end = date.fromisoformat(params["date_to"])
        known = existing[sensor] | scanned[sensor] | active[sensor]
        missing = [
            day.isoformat()
            for day in iter_days(chunk_start, chunk_end)
            if day not in known
        ]
        if missing:
            job.params_json = {**params, "bootstrap_scan_dates": missing}
            kept.append(job)
    if not kept:
        return _side(
            status="skipped",
            reason="satellite_already_queued"
            if any(active.values())
            else (
                "satellite_already_checked"
                if any(scanned.values())
                else "satellite_already_present"
            ),
            note=existing_note,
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
        note=f"{existing_note}，新增 {len(job_ids)} 个待领取批次",
    )


async def _stage_download(db: AsyncSession, job: Job) -> WorkItem:
    # Job 与工单使用同一个 API 事务；下载机只能领取已经提交的完整任务。
    db.add(job)
    await db.flush()
    task_id = str(job.id)
    extras = {"job_id": task_id, **job.params_json}
    return await enqueue_work_item(
        db,
        type=job.type,
        payload={"land_id": job.land_id, "extras": extras, "task_id": task_id},
        priority=MANUAL_TASK_PRIORITY,
        idempotency_key=work_item_idempotency_key(
            job.type, task_id=task_id, extras=extras
        ),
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
        window = resolve_historical_weather_window(
            today=datetime.now(SHANGHAI).date(), date_from=start, date_to=end
        )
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
    in_flight = set()
    for job in await _overlapping_jobs(
        db,
        land.land_id,
        "weather_backfill",
        window.start,
        window.end,
        ("pending", "running"),
    ):
        in_flight.update(
            iter_days(
                max(window.start, date.fromisoformat(job.params_json["date_from"])),
                min(window.end, date.fromisoformat(job.params_json["date_to"])),
            )
        )
    ranges = missing_date_ranges(window.start, window.end, existing | in_flight)
    if not ranges:
        return _side(
            status="skipped",
            reason=(
                "weather_already_queued"
                if in_flight - existing
                else "weather_already_present"
            ),
        )
    job_ids, work_ids = [], []
    for gap_start, gap_end in ranges:
        job = Job(
            land_id=land.land_id,
            type="weather_backfill",
            status="pending",
            parent_job_id=parent_job_id,
            params_json={
                "date_from": gap_start.isoformat(),
                "date_to": gap_end.isoformat(),
                "bootstrap_weather_job": True,
                **BYPASS_EXTRAS,
            },
        )
        item = await _stage_download(db, job)
        job_ids.append(str(job.id))
        work_ids.append(str(item.id))
    days = sum((end - start).days + 1 for start, end in ranges)
    return _side(
        status="queued",
        job_ids=job_ids,
        work_item_ids=work_ids,
        task_ids=job_ids,
        note=f"排队 {days} 个缺失天气日，共 {len(ranges)} 段",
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
    pending = await db.scalar(
        select(Job.id)
        .where(
            Job.land_id == land.land_id,
            Job.type == "soil_fetch",
            Job.status.in_(("pending", "running")),
        )
        .limit(1)
    )
    if pending is not None:
        return _side(
            status="skipped", reason="soil_already_queued", job_ids=[str(pending)]
        )
    job = Job(
        land_id=land.land_id,
        type="soil_fetch",
        status="pending",
        parent_job_id=parent_job_id,
        params_json={"bootstrap_soil_job": True, **BYPASS_EXTRAS},
    )
    item = await _stage_download(db, job)
    return _side(
        status="queued",
        job_ids=[str(job.id)],
        work_item_ids=[str(item.id)],
        task_ids=[str(job.id)],
        note="排队补充当前土壤剖面",
    )


async def _queue_risk(
    db: AsyncSession, land: LandParcel, *, start: date, end: date
) -> dict[str, Any]:
    from app.services.land_risk.worker import schedule_manual_risk_window

    job_id, reason = await db.run_sync(
        lambda session: schedule_manual_risk_window(session, land.land_id, start, end)
    )
    return _side(
        status="skipped" if reason else "queued", reason=reason, job_ids=[job_id]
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

    # 风险任务与下载任务一起提交；数据库异常会回滚本次全部登记，避免假报成功。
    risk = await _queue_risk(db, land, start=start, end=end)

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
