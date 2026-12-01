"""产品持久化之后登记并评估。下载机只通过内部接口报送，不直连 API 库。"""

from __future__ import annotations

from datetime import date, datetime, timezone
from math import isfinite
from typing import Any

from app.core.logging import logger
from app.services.land_risk.constants import (
    SOURCE_S1,
    SOURCE_S2_CLEAR,
    SOURCE_S2_DECLOUD,
    SOURCE_WEATHER,
)
from app.services.land_risk.evaluate import BundleInput, evaluate_bundle
from app.services.land_risk.persist import persist_bundle, register_input
from app.services.land_risk.types import (
    FieldObservation,
    OpticalWindow,
    PlantingRecord,
    QualityInput,
    RainWindow,
)


def _dt(value: Any) -> datetime | None:
    if value is None:
        return None
    if isinstance(value, datetime):
        return value if value.tzinfo else value.replace(tzinfo=timezone.utc)
    if isinstance(value, date) and not isinstance(value, datetime):
        return datetime(value.year, value.month, value.day, tzinfo=timezone.utc)
    text = str(value).replace("Z", "+00:00")
    try:
        parsed = datetime.fromisoformat(text)
    except ValueError:
        return None
    return parsed if parsed.tzinfo else parsed.replace(tzinfo=timezone.utc)


def _day(value: Any) -> date | None:
    if value is None:
        return None
    if isinstance(value, datetime):
        return value.date()
    if isinstance(value, date):
        return value
    try:
        return date.fromisoformat(str(value)[:10])
    except ValueError:
        return None


def parse_bundle_payload(land_id: str, body: dict[str, Any]) -> BundleInput:
    """把内部报送的结构化观测转成评估输入。"""
    as_of = _dt(body.get("as_of")) or datetime.now(timezone.utc)
    observations = []
    for raw in body.get("observations") or []:
        day = _day(raw.get("date") or raw.get("observed_at"))
        if day is None:
            continue
        observations.append(
            FieldObservation(
                date=day,
                source_id=str(
                    raw.get("source_id") or raw.get("scene_id") or day.isoformat()
                ),
                source_type=str(raw.get("source_type") or SOURCE_S2_CLEAR),
                source_version=str(raw.get("source_version") or "1"),
                acquisition_id=str(raw["acquisition_id"])
                if raw.get("acquisition_id")
                else None,
                observed_at=_dt(raw.get("observed_at")),
                available_at=_dt(raw.get("available_at")) or as_of,
                median=_float(raw.get("median")),
                p10=_float(raw.get("p10")),
                valid_fraction=_float(raw.get("valid_fraction")),
                valid_area_ha=_float(raw.get("valid_area_ha")),
                is_decloud=bool(raw.get("is_decloud")),
                qualified=bool(raw.get("qualified", True)),
                reference_median=_float(raw.get("reference_median")),
                reference_same_crop=bool(raw.get("reference_same_crop")),
                reference_sample_n=_int(raw.get("reference_sample_n")),
                patch_area_ha=_float(raw.get("patch_area_ha")),
                patch_geojson=raw.get("patch_geojson")
                if isinstance(raw.get("patch_geojson"), dict)
                else None,
                patch_label=raw.get("patch_label"),
                common_coverage_fraction=_float(raw.get("common_coverage_fraction")),
            )
        )
    quality = []
    for raw in body.get("quality") or []:
        quality.append(
            QualityInput(
                source_id=str(raw.get("source_id") or raw.get("scene_id") or ""),
                source_type=str(raw.get("source_type") or SOURCE_S2_CLEAR),
                source_version=str(raw.get("source_version") or "1"),
                observed_at=_dt(raw.get("observed_at")),
                available_at=_dt(raw.get("available_at")) or as_of,
                valid_fraction=_float(raw.get("valid_fraction")),
                cloud_fraction=_float(raw.get("cloud_fraction")),
                mixed_pixel_fraction=_float(raw.get("mixed_pixel_fraction")),
                is_decloud=bool(raw.get("is_decloud")),
                gap_days=_int(raw.get("gap_days")),
                has_clear_anchors=bool(raw.get("has_clear_anchors")),
            )
        )
    records = [_record(item, "record") for item in body.get("records") or []]
    plans = [_record(item, "plan") for item in body.get("plans") or []]
    optical = []
    for raw in body.get("optical_windows") or []:
        start = _day(raw.get("start") or raw.get("start_date"))
        end = _day(raw.get("end") or raw.get("end_date"))
        if start and end:
            optical.append(
                OpticalWindow(
                    start=start,
                    end=end,
                    peak=_day(raw.get("peak") or raw.get("peak_date")),
                    valley=_day(raw.get("valley")),
                    amplitude=_float(raw.get("amplitude")),
                )
            )
    rains = []
    for raw in body.get("rain_windows") or []:
        start = _day(raw.get("start") or raw.get("start_date"))
        end = _day(raw.get("end") or raw.get("end_date") or start)
        if start and end:
            rains.append(
                RainWindow(start=start, end=end, amount_mm=_float(raw.get("amount_mm")))
            )
    return BundleInput(
        land_id=land_id,
        as_of=as_of,
        observations=observations,
        quality=quality,
        records=[item for item in records if item is not None],
        plans=[item for item in plans if item is not None],
        optical_windows=optical,
        rain_windows=rains,
        patch_iou=_float(body.get("patch_iou")),
        common_coverage_fraction=_float(body.get("common_coverage_fraction")),
        season_id=str(body["season_id"]) if body.get("season_id") else None,
        input_version=str(body.get("input_version") or "1"),
    )


def _record(raw: dict[str, Any], default_source: str) -> PlantingRecord | None:
    sow = _day(raw.get("sow_date") or raw.get("sowing_date"))
    harvest = _day(raw.get("harvest_date"))
    if sow is None and harvest is None:
        return None
    return PlantingRecord(
        crop=raw.get("crop") or raw.get("crop_label"),
        sow_date=sow,
        harvest_date=harvest,
        source=str(raw.get("source") or default_source),
        season_id=str(raw["season_id"]) if raw.get("season_id") else None,
    )


def _float(value: Any) -> float | None:
    if value is None or value == "":
        return None
    try:
        parsed = float(value)
    except (TypeError, ValueError):
        return None
    return parsed if isfinite(parsed) else None


def _int(value: Any) -> int | None:
    if value is None or value == "":
        return None
    try:
        return int(value)
    except (TypeError, ValueError):
        return None


def evaluate_and_persist(session, land_id: str, body: dict[str, Any]) -> dict[str, Any]:
    payload = parse_bundle_payload(land_id, body)
    result = evaluate_bundle(payload)
    persisted = persist_bundle(session, result)
    return {**result, "persist": persisted}


def evaluate_from_envelope(
    envelope: dict[str, Any], stats: dict[str, Any]
) -> dict[str, Any] | None:
    """持久化回执后登记输入。有普通影像时只提交后台任务。"""
    from app.core.config import settings
    from app.core.database_sync import SyncSession
    from app.services.land_risk.worker import schedule_land_risk

    if not getattr(settings, "land_risk_eval_enabled", False):
        return None
    while isinstance(envelope.get("apply"), dict):
        envelope = envelope["apply"]
    while isinstance(stats.get("apply"), dict):
        stats = stats["apply"]
    scene_upserts = int(stats.get("scene_upserts") or 0)
    oss_stats = stats.get("oss") if isinstance(stats.get("oss"), dict) else {}
    oss_scene_upserts = int(oss_stats.get("scene_upserts") or 0)
    domain_stats = stats.get("domain") if isinstance(stats.get("domain"), dict) else {}
    weather_upserts = max(
        int(stats.get("weather_upserts") or 0),
        int(domain_stats.get("weather_rows") or 0),
        int(oss_stats.get("weather_upserts") or 0),
    )
    if scene_upserts <= 0 and oss_scene_upserts <= 0 and weather_upserts <= 0:
        extras = (
            envelope.get("extras") if isinstance(envelope.get("extras"), dict) else {}
        )
        if not extras.get("risk_observations") and not envelope.get(
            "risk_observations"
        ):
            return None

    extras = envelope.get("extras") if isinstance(envelope.get("extras"), dict) else {}
    result = envelope.get("result") if isinstance(envelope.get("result"), dict) else {}
    payload = envelope.get("payload") or envelope.get("inline")
    if not isinstance(payload, dict):
        payload = result.get("payload") or result.get("inline") or result
    land_id = (
        extras.get("land_id")
        or result.get("land_id")
        or (payload.get("land_id") if isinstance(payload, dict) else None)
        or envelope.get("land_id")
    )
    land_ids = sorted(
        {str(item) for item in stats.get("scene_land_ids") or [] if item}
        | ({str(land_id)} if land_id else set())
    )
    if not land_ids:
        return None
    sensor = str(
        extras.get("sensor")
        or result.get("sensor")
        or (payload or {}).get("sensor")
        or ""
    ).upper()
    source_type = SOURCE_S2_CLEAR
    if sensor == "S1":
        source_type = SOURCE_S1
    elif extras.get("decloud") or (payload or {}).get("decloud"):
        source_type = SOURCE_S2_DECLOUD
    elif weather_upserts > 0 and scene_upserts <= 0 and oss_scene_upserts <= 0:
        source_type = SOURCE_WEATHER
    source_id = str(
        extras.get("scene_id")
        or result.get("scene_id")
        or (payload or {}).get("scene_id")
        or extras.get("product_id")
        or result.get("date")
        or extras.get("date")
        or "unknown"
    )
    source_version = str(
        extras.get("source_version") or result.get("source_version") or "1"
    )
    available_at = _dt(extras.get("available_at")) or datetime.now(timezone.utc)
    observed_at = _dt(
        extras.get("acquired_at") or extras.get("observed_at") or result.get("date")
    )
    risk_body = extras.get("risk_observations") or envelope.get("risk_observations")
    session = SyncSession()
    try:
        queued = []
        for target in land_ids:
            # 多地块入库只重算各自的数据，结构化证据只能用于报送时声明的地块。
            if not isinstance(risk_body, dict) or target != str(land_id):
                schedule_land_risk(session, target, datetime.now(timezone.utc))
                queued.append(target)
            register_input(
                session,
                land_id=target,
                source_type=source_type,
                source_id=source_id,
                source_version=source_version,
                input_signature=f"{source_type}:{source_id}:{source_version}",
                observed_at=observed_at,
                available_at=available_at,
                payload={"sensor": sensor, "stats_keys": list(stats)[:20]},
            )
        published = None
        if land_id and isinstance(risk_body, dict):
            published = evaluate_and_persist(session, str(land_id), risk_body)
        session.commit()
        return {
            "land_ids": land_ids,
            "registered": True,
            "queued": queued,
            "published": bool(published),
        }
    except Exception as exc:
        session.rollback()
        logger.exception("land_risk_enqueue_failed", land_ids=land_ids, error=str(exc))
        return {"land_ids": land_ids, "registered": False, "error": "enqueue_failed"}
    finally:
        session.close()
