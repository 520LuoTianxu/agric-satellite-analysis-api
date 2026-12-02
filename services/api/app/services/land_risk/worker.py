"""API 本机消费已入库的风险输入，下载机仅通过既有回执触发。"""

from __future__ import annotations

import asyncio
from datetime import date, datetime, time, timedelta, timezone

import numpy as np
from sqlalchemy import or_, select, text
from sqlalchemy.dialects.postgresql import insert
from sqlalchemy.orm import Session

from agric_satellite_analysis_common.agri_classify import (
    effective_cloud_pct,
    is_decloud_product,
    is_official_optical_product,
    lonlat_clear_fraction,
)
from agric_satellite_analysis_common.land_risk_stored import (
    FINGERPRINT_PEAK_DAYS,
    PONDING_BASELINE_MAX_DAYS,
    PONDING_OBSERVE_DAYS,
    rain_windows,
)
from agric_satellite_analysis_common.lonlat_pixels import extract_pixels
from agric_satellite_analysis_common.phenology import infer_phenology, number
from app.core.database_sync import SyncSession
from app.core.logging import logger
from app.models.land_risk import LandRiskJob
from app.models.tables import Job, LandParcel
from app.services.land_risk.constants import (
    ALGORITHM_VERSION_PHASE1,
    CAP_BUNDLE,
    SOURCE_S2_CLEAR,
    SOURCE_S2_DECLOUD,
)
from app.services.land_risk.evaluate import BundleInput, SHANGHAI
from app.services.land_risk.seasons import attribute_seasons, current_season
from app.services.land_risk.stored_observations import enrich_bundle_from_products, fingerprint_context
from app.services.land_risk.types import (
    FieldObservation,
    OpticalWindow,
    PlantingRecord,
    QualityInput,
)
from app.services.parcel_insights import official_points

_RECOMPUTE_KEY = "stored-products"
_MANUAL_PREFIX = "stored-products-window:"
_POLL_SECONDS = 10
_RECENT_DAYS = 90
_HISTORY_DAYS = 550

_METADATA_SQL = """
    SELECT date, scene_id, acquired_at, ingested_at, ndvi_avg, cloud_cover,
           parcel_cloud_cover_pct, cloud_cover_over_30,
           COALESCE(NULLIF(BTRIM(product_source), ''), pixel_data->>'source') AS source,
           COALESCE(NULLIF(BTRIM(decloud_quality), ''), pixel_data->>'decloud_quality') AS decloud_quality,
           COALESCE(NULLIF(BTRIM(parcel_cloud_source), ''), pixel_data->>'parcel_cloud_source') AS parcel_cloud_source,
           pixel_data->'decloud_reasons' AS decloud_reasons,
           pixel_data->>'stac_item_id' AS acquisition_id
    FROM agric_satellite.parcel_scene_products
    WHERE land_id = :land AND sensor = 'S2' AND date BETWEEN :start AND :end
      AND ingested_at <= :known_at AND (acquired_at IS NULL OR acquired_at <= :as_of)
    ORDER BY date, scene_id
"""
_PIXELS_SQL = text("""
    SELECT date, scene_id, pixel_data
    FROM agric_satellite.parcel_scene_products
    WHERE land_id = :land AND sensor = 'S2' AND (date BETWEEN :start AND :end OR date = ANY(CAST(:peak_days AS date[])))
      AND ingested_at <= :known_at AND (acquired_at IS NULL OR acquired_at <= :as_of)
""")
_S1_SQL = text("""
    SELECT date, scene_id, acquired_at, ingested_at, pixel_data,
           pixel_data->>'relative_orbit' AS relative_orbit,
           pixel_data->>'stac_item_id' AS acquisition_id
    FROM agric_satellite.parcel_scene_products
    WHERE land_id = :land AND sensor = 'S1' AND date = ANY(CAST(:radar_days AS date[]))
      AND ingested_at <= :known_at AND (acquired_at IS NULL OR acquired_at <= :as_of)
    ORDER BY date, scene_id
""")
_WEATHER_SQL = text("""
    SELECT date, precipitation_sum, et0_fao_mm, wind_speed_10m_max,
           created_at, updated_at
    FROM agric_satellite.weather_daily
    WHERE land_id = :land AND date BETWEEN :start AND :end
      AND COALESCE(updated_at, created_at) <= :known_at
    ORDER BY date
""")


def schedule_land_risk(session: Session, land_id: str, now: datetime) -> None:
    """同一地块的多条入库回执合并到一行待算任务。"""
    stmt = insert(LandRiskJob).values(
        land_id=land_id,
        capability=CAP_BUNDLE,
        algorithm_version=ALGORITHM_VERSION_PHASE1,
        input_signature=_RECOMPUTE_KEY,
        status="pending",
        available_at=now,
        updated_at=now,
    )
    session.execute(
        stmt.on_conflict_do_update(
            constraint="land_risk_jobs_uniq",
            set_={
                "status": "pending",
                "available_at": now,
                "updated_at": now,
                "attempts": 0,
                "last_error": None,
                "completed_at": None,
            },
        )
    )


def manual_risk_windows(session: Session, land_id: str) -> set[tuple[date, date]]:
    """一键补数授权只覆盖登记过的日期，不把地块变成全量自动评估。"""
    rows = session.scalars(
        select(Job.params_json).where(
            Job.land_id == land_id,
            Job.type == "land_data_bootstrap",
            Job.status != "failed",
            Job.params_json["risk_requested"].astext == "true",
        )
    ).all()
    return {
        (date.fromisoformat(row["date_from"]), date.fromisoformat(row["date_to"]))
        for row in rows
    }


def schedule_manual_risk_window(
    session: Session,
    land_id: str,
    start: date,
    end: date,
) -> tuple[str, str | None]:
    """登记按季回放任务。当前截面已评估时，仍会为未发布的历史季重新排队。"""
    from app.services.land_risk.season_replay import (
        SEASON_WINDOW_PREFIX,
        seasons_need_replay,
    )

    signature = f"{SEASON_WINDOW_PREFIX}{start.isoformat()}:{end.isoformat()}"
    now = datetime.now(timezone.utc)
    needs = seasons_need_replay(session, land_id, start, end, now=now)
    existing = session.scalar(
        select(LandRiskJob).where(
            LandRiskJob.land_id == land_id,
            LandRiskJob.capability == CAP_BUNDLE,
            LandRiskJob.algorithm_version == ALGORITHM_VERSION_PHASE1,
            LandRiskJob.input_signature == signature,
        )
    )
    if existing is None:
        job_id = session.scalar(
            insert(LandRiskJob)
            .values(
                land_id=land_id,
                capability=CAP_BUNDLE,
                algorithm_version=ALGORITHM_VERSION_PHASE1,
                input_signature=signature,
                status="pending",
                available_at=now,
                updated_at=now,
            )
            .returning(LandRiskJob.id)
        )
        return str(job_id), None
    if existing.status in {"pending", "processing"}:
        return str(existing.id), "risk_already_queued"
    if existing.status == "completed" and not needs:
        return str(existing.id), "risk_already_evaluated"
    existing.status = "pending"
    existing.available_at = now
    existing.completed_at = None
    existing.attempts = 0
    existing.last_error = None
    existing.updated_at = now
    return str(existing.id), None


def _manual_job_window(signature: str) -> tuple[date, date] | None:
    from app.services.land_risk.season_replay import SEASON_WINDOW_PREFIX

    if signature.startswith(SEASON_WINDOW_PREFIX):
        start, end = signature.removeprefix(SEASON_WINDOW_PREFIX).split(":")
        return date.fromisoformat(start), date.fromisoformat(end)
    if signature.startswith(_MANUAL_PREFIX):
        start, end, *_rest = signature.removeprefix(_MANUAL_PREFIX).split(":")
        return date.fromisoformat(start), date.fromisoformat(end)
    return None


def _stored_plans(
    session: Session, land_id: str, as_of: datetime
) -> list[PlantingRecord]:
    # 补拉影像时用户填写的作季只作计划，取最近一份非空配置。
    row = session.scalar(
        select(Job.params_json)
        .where(
            Job.land_id == land_id,
            Job.type == "backfill",
            Job.created_at <= as_of,
            Job.status != "failed",
            Job.params_json["growing_seasons"].astext.is_not(None),
            Job.params_json["growing_seasons"].astext != "[]",
        )
        .order_by(Job.created_at.desc())
        .limit(1)
    )
    plans = []
    for item in (row or {}).get("growing_seasons") or []:
        try:
            start = datetime.fromisoformat(item["start_date"]).date()
            end = datetime.fromisoformat(item["end_date"]).date()
        except (KeyError, ValueError, TypeError):
            continue
        if end < start:
            continue
        crops = item.get("crops") or []
        plans.append(
            PlantingRecord(crops[0] if len(crops) == 1 else None, start, end, "plan")
        )
    return plans


def _scene_observation(
    row: dict, pixels: list[dict], as_of: datetime
) -> tuple[FieldObservation, QualityInput]:
    scene_id = row["scene_id"]
    decloud = is_decloud_product(row["source"], scene_id)
    source_type = SOURCE_S2_DECLOUD if decloud else SOURCE_S2_CLEAR
    observed = row["acquired_at"] or datetime.combine(
        row["date"], datetime.min.time(), SHANGHAI
    )
    values = []
    if not decloud:
        for pixel in pixels:
            value = number(pixel.get("NDVI", pixel.get("ndvi")))
            if (
                pixel.get("clear") in (1, "1")
                and value is not None
                and -1 <= value <= 1
            ):
                values.append(value)
    # 未标云或没有指数值的像元不计入有效覆盖，不能把仅有的均值用作掉队确认。
    fraction = len(values) / len(pixels) if pixels else None
    clear_fraction = lonlat_clear_fraction(pixels)
    cloud = effective_cloud_pct(
        row["parcel_cloud_cover_pct"],
        row["cloud_cover"],
        parcel_cloud_source=row["parcel_cloud_source"],
        clear_frac=clear_fraction,
        source=row["source"],
        scene_id=scene_id,
    )
    official = is_official_optical_product(
        source=row["source"],
        scene_id=scene_id,
        decloud_quality=row["decloud_quality"],
        parcel_cloud_cover_pct=row["parcel_cloud_cover_pct"],
        cloud_cover=row["cloud_cover"],
        cloud_cover_over_30=row["cloud_cover_over_30"],
        parcel_cloud_source=row["parcel_cloud_source"],
        clear_frac=clear_fraction,
    )
    marker = {
        "source_id": scene_id,
        "source_type": source_type,
        "observed_at": observed,
        "available_at": row["ingested_at"] or as_of,
        "is_decloud": decloud,
        "valid_fraction": fraction,
    }
    med, p10 = (
        (float(x) for x in np.quantile(values, [0.5, 0.1])) if values else (None, None)
    )
    return FieldObservation(
        date=row["date"],
        acquisition_id=row["acquisition_id"] or scene_id,
        median=med,
        p10=p10,
        qualified=official,
        **marker,
    ), QualityInput(cloud_fraction=cloud / 100 if cloud is not None else None, **marker)


def load_stored_bundle(
    session: Session,
    land: LandParcel,
    as_of: datetime,
    *,
    window: tuple[date, date] | None = None,
    season_id: str | None = None,
) -> BundleInput:
    """从已经持久化的 S2 元数据和地块像元重建证据，缺少的空间对照保持未知。"""
    known_at = as_of
    if window:
        start, end = window
        # 手动补历史资料时，新入库的旧影像可以使用；观测日仍受所选结束日限制。
        as_of = min(known_at, datetime.combine(end, time.max, SHANGHAI))
    else:
        end = as_of.astimezone(SHANGHAI).date()
        start = end - timedelta(days=_HISTORY_DAYS)
    records = []
    sow = land.autumn_sowing_date
    if sow and sow <= end:
        records.append(PlantingRecord("冬小麦", sow, None))
    plans = _stored_plans(session, land.land_id, known_at)
    historical_starts = [
        plan.sow_date for plan in plans
        if plan.crop and plan.sow_date and plan.harvest_date and plan.harvest_date <= end
    ]
    # 长期历史只读物候元数据，后面按同作物的峰值日期读取必要像元。
    query_start = min(start, end - timedelta(days=_HISTORY_DAYS), *historical_starts)
    query = {
        "land": land.land_id,
        "start": query_start,
        "end": end,
        "as_of": as_of,
        "known_at": known_at,
    }
    rows = [dict(row) for row in session.execute(text(_METADATA_SQL), query).mappings()]

    optical = [
        OpticalWindow(
            datetime.fromisoformat(win["start_date"]).date(),
            datetime.fromisoformat(win["end_date"]).date(),
            peak=date.fromisoformat(win["peak_date"]) if win.get("peak_date") else None,
        )
        for win in infer_phenology(
            official_points(rows, include_phenology_candidates=True),
            start=query_start,
            end=end,
        )["windows"]
        if win["start_date"] and win["end_date"]
    ]
    attribution = attribute_seasons(records, plans, optical)
    active = current_season(attribution, end, season_id)
    pixel_start = start if window else (
        date.fromisoformat(active["start_date"]) if active else end - timedelta(days=_RECENT_DAYS)
    )
    _, comparable = fingerprint_context(attribution, active, optical, end)
    radius = timedelta(days=FINGERPRINT_PEAK_DAYS)
    peak_days = sorted({
        row["date"] for row in rows
        if row["date"] < pixel_start and any(
            max(season["start"], season["peak"] - radius) <= row["date"]
            <= min(season["end"], season["peak"] + radius)
            for season in comparable
        )
    })
    pixel_query = {**query, "start": pixel_start, "peak_days": peak_days}
    meta = {(row["date"], row["scene_id"]): row for row in rows}
    observations, quality = [], []
    s2_scenes = []
    result = session.execute(_PIXELS_SQL.execution_options(yield_per=1), pixel_query)
    for row in result.mappings():
        scene = meta.get((row["date"], row["scene_id"]))
        if scene:
            pixel_data = row["pixel_data"] or {}
            pixels = extract_pixels(pixel_data)
            observation, item = _scene_observation(scene, pixels, as_of)
            if row["date"] >= pixel_start:
                observations.append(observation)
                quality.append(item)
            s2_scenes.append(
                {
                    "date": row["date"],
                    "scene_id": row["scene_id"],
                    "acquisition_id": scene["acquisition_id"],
                    "pixels": pixels,
                    "pixel_data": {"analysis_grid": pixel_data.get("analysis_grid")},
                    "qualified": observation.qualified and not observation.is_decloud,
                }
            )
    weather_query = {**query, "start": pixel_start - timedelta(days=14)}
    weather = [dict(row) for row in session.execute(_WEATHER_SQL, weather_query).mappings()]
    radar_days = set()
    # 雷达像元只读本季降雨事件的前后窗口，普通晴天不用展开入库像元。
    for rain in rain_windows(weather):
        first, last = date.fromisoformat(rain["start"]), date.fromisoformat(rain["end"])
        if not pixel_start <= first <= last <= end:
            continue
        radar_days.update(first - timedelta(days=i) for i in range(1, PONDING_BASELINE_MAX_DAYS + 1))
        radar_days.update(last + timedelta(days=i) for i in range(1, min(PONDING_OBSERVE_DAYS, (end - last).days) + 1))
    s1_scenes = [
        dict(row) for row in session.execute(_S1_SQL, {**query, "radar_days": sorted(radar_days)}).mappings()
    ] if radar_days else []
    bundle = BundleInput(
        land.land_id,
        as_of,
        observations=observations,
        quality=quality,
        records=records,
        plans=plans,
        optical_windows=optical,
        season_id=season_id,
        availability_cutoff=known_at if window else None,
        observation_start=window[0] if window else None,
    )
    return enrich_bundle_from_products(
        bundle, s2_scenes=s2_scenes, s1_scenes=s1_scenes, weather=weather, analysis_start=pixel_start
    )


def drain_land_risk_once() -> bool:
    """领一条任务。失败只回滚该次发布，保留任务并延后重试。"""
    with SyncSession.begin() as session:
        now = datetime.now(timezone.utc)
        # 未执行一期库迁移时保留周期轮询，但避免每轮报缺表。
        if (
            session.scalar(text("SELECT to_regclass('agric_satellite.land_risk_jobs')"))
            is None
        ):
            return False
        from app.services.land_risk.season_replay import (
            SEASON_WINDOW_PREFIX as season_window_prefix,
            replay_seasons_from_stored,
        )

        job = session.scalar(
            select(LandRiskJob)
            .where(
                or_(
                    LandRiskJob.input_signature == _RECOMPUTE_KEY,
                    LandRiskJob.input_signature.startswith(_MANUAL_PREFIX),
                    LandRiskJob.input_signature.startswith(season_window_prefix),
                ),
                LandRiskJob.algorithm_version == ALGORITHM_VERSION_PHASE1,
                LandRiskJob.status == "pending",
                LandRiskJob.available_at <= now,
            )
            .order_by(LandRiskJob.available_at)
            .limit(1)
            .with_for_update(skip_locked=True)
        )
        if job is None:
            return False
        try:
            with session.begin_nested():
                land = session.get(LandParcel, job.land_id)
                if land is not None and land.deleted_at is None:
                    replay_seasons_from_stored(
                        session,
                        land,
                        now,
                        window=_manual_job_window(job.input_signature),
                    )
            job.status = "completed"
            job.completed_at = now
            job.last_error = None
        except Exception as exc:
            job.attempts += 1
            job.available_at = now + timedelta(
                seconds=min(300, _POLL_SECONDS * 2 ** min(job.attempts, 5))
            )
            job.last_error = f"{type(exc).__name__}: {exc}"[:500]
            logger.exception("land_risk_recompute_failed", land_id=job.land_id)
        job.updated_at = now
        return True


async def run_land_risk_worker() -> None:
    """跟随 API 生命周期轮询，数据库行锁保证多实例不会同时领取同一地块。"""
    while True:
        try:
            if await asyncio.to_thread(drain_land_risk_once):
                continue
        except Exception:
            logger.exception("land_risk_queue_scan_failed")
        await asyncio.sleep(_POLL_SECONDS)
