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
    EmergenceInput,
    FieldObservation,
    FingerprintInput,
    GreenupInput,
    MoistureInput,
    OpticalWindow,
    PlantingRecord,
    PondingInput,
    QualityInput,
    RainWindow,
    WindEventInput,
    ZoneMidpoint,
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
        greenup=_parse_greenup(body.get("greenup")),
        emergence=_parse_emergence(body.get("emergence")),
        fingerprint=_parse_fingerprint(body.get("fingerprint")),
        ponding=_parse_ponding(body.get("ponding")),
        ponding_events=[
            item
            for item in (
                _parse_ponding(raw) for raw in body.get("ponding_events") or []
            )
            if item is not None
        ],
        moisture=_parse_moisture(body.get("moisture")),
        wind_events=[
            item
            for item in (_parse_wind(raw) for raw in body.get("wind_events") or [])
            if item is not None
        ],
    )


def _parse_greenup(raw: dict[str, Any] | None) -> GreenupInput | None:
    if not isinstance(raw, dict):
        return None
    zones = []
    for item in raw.get("zone_midpoints") or []:
        zones.append(
            ZoneMidpoint(
                zone=str(item.get("zone") or "zone"),
                midpoint_date=_day(item.get("midpoint_date") or item.get("date")),
                delta_days=_int(item.get("delta_days")),
            )
        )
    return GreenupInput(
        available_at=_dt(raw.get("available_at")),
        midpoint_date=_day(raw.get("midpoint_date") or raw.get("date")),
        midpoint_uncertainty_days=_float(raw.get("midpoint_uncertainty_days")),
        winter_platform_date=_day(raw.get("winter_platform_date")),
        winter_platform_value=_float(raw.get("winter_platform_value")),
        spring_obs_count=_int(raw.get("spring_obs_count")) or 0,
        zone_midpoints=tuple(zones),
        ring_used_for_timing=bool(raw.get("ring_used_for_timing")),
        crop_label=raw.get("crop_label"),
        season_id=str(raw["season_id"]) if raw.get("season_id") else None,
    )


def _parse_emergence(raw: dict[str, Any] | None) -> EmergenceInput | None:
    if not isinstance(raw, dict):
        return None
    return EmergenceInput(
        available_at=_dt(raw.get("available_at")),
        sow_date=_day(raw.get("sow_date") or raw.get("sowing_date")),
        window_start=_day(raw.get("window_start")),
        window_end=_day(raw.get("window_end")),
        window_estimated=bool(raw.get("window_estimated")),
        field_greened=bool(raw.get("field_greened")),
        field_median=_float(raw.get("field_median")),
        index_name=str(raw.get("index_name") or "savi"),
        patch_area_ha=_float(raw.get("patch_area_ha")),
        patch_geojson=raw.get("patch_geojson")
        if isinstance(raw.get("patch_geojson"), dict)
        else None,
        patch_label=raw.get("patch_label"),
        persistent=bool(raw.get("persistent")),
        obs_count=_int(raw.get("obs_count")) or 0,
        date=_day(raw.get("date")),
    )


def _parse_fingerprint(raw: dict[str, Any] | None) -> FingerprintInput | None:
    if not isinstance(raw, dict):
        return None
    season_ids = tuple(str(item) for item in (raw.get("season_ids") or []) if item)
    return FingerprintInput(
        available_at=_dt(raw.get("available_at")),
        comparable_seasons=_int(raw.get("comparable_seasons")) or 0,
        ratio_threshold=_float(raw.get("ratio_threshold")) or 0.75,
        core_area_ha=_float(raw.get("core_area_ha")),
        core_fraction=_float(raw.get("core_fraction")),
        geojson=raw.get("geojson") if isinstance(raw.get("geojson"), dict) else None,
        season_kind=raw.get("season_kind"),
        season_ids=season_ids,
    )


def _parse_ponding(raw: dict[str, Any] | None) -> PondingInput | None:
    if not isinstance(raw, dict):
        return None
    start = _day(raw.get("rain_start") or raw.get("start") or raw.get("start_date"))
    end = _day(raw.get("rain_end") or raw.get("end") or raw.get("end_date") or start)
    if start is None or end is None:
        return None
    return PondingInput(
        available_at=_dt(raw.get("available_at")),
        rain_start=start,
        rain_end=end,
        amount_mm=_float(raw.get("amount_mm")),
        peak_mm=_float(raw.get("peak_mm")),
        days_since_rain=_int(raw.get("days_since_rain")),
        has_qualified_optical_within_7d=raw.get("has_qualified_optical_within_7d"),
        optical_date=_day(raw.get("optical_date")),
        mndwi_median=_float(raw.get("mndwi_median")),
        mndwi_water_fraction=_float(raw.get("mndwi_water_fraction")),
        s1_pre_date=_day(raw.get("s1_pre_date")),
        s1_post_date=_day(raw.get("s1_post_date")),
        s1_pre_vv_db=_float(raw.get("s1_pre_vv_db")),
        s1_post_vv_db=_float(raw.get("s1_post_vv_db")),
        s1_same_orbit=bool(raw.get("s1_same_orbit")),
        inundation_confirmed=bool(raw.get("inundation_confirmed")),
        inundation_area_ha=_float(raw.get("inundation_area_ha")),
        inundation_geojson=raw.get("inundation_geojson")
        if isinstance(raw.get("inundation_geojson"), dict)
        else None,
        receding_observed=bool(raw.get("receding_observed")),
        recovery_slope=_float(raw.get("recovery_slope")),
        recovery_date=_day(raw.get("recovery_date")),
    )


def _parse_moisture(raw: dict[str, Any] | None) -> MoistureInput | None:
    if not isinstance(raw, dict):
        return None
    day = _day(raw.get("date") or raw.get("observed_at"))
    if day is None:
        return None
    return MoistureInput(
        available_at=_dt(raw.get("available_at")),
        date=day,
        ndmi=_float(raw.get("ndmi")),
        ndvi=_float(raw.get("ndvi")),
        ndmi_residual=_float(raw.get("ndmi_residual")),
        precip_minus_et0_15d=_float(raw.get("precip_minus_et0_15d")),
        independent_obs_count=_int(raw.get("independent_obs_count")) or 1,
        has_irrigation_record=bool(raw.get("has_irrigation_record")),
    )


def _parse_wind(raw: dict[str, Any] | None) -> WindEventInput | None:
    if not isinstance(raw, dict):
        return None
    day = _day(raw.get("wind_date") or raw.get("date"))
    if day is None:
        return None
    return WindEventInput(
        available_at=_dt(raw.get("available_at")),
        wind_date=day,
        gust_ms=_float(raw.get("gust_ms")),
        pre_date=_day(raw.get("pre_date")),
        post_date=_day(raw.get("post_date")),
        optical_delta=_float(raw.get("optical_delta")),
        s1_pre_date=_day(raw.get("s1_pre_date")),
        s1_post_date=_day(raw.get("s1_post_date")),
        s1_same_orbit=bool(raw.get("s1_same_orbit")),
        s1_delta_db=_float(raw.get("s1_delta_db")),
        phenology_excluded=bool(raw.get("phenology_excluded")),
        in_season=bool(raw.get("in_season", True)),
        has_post_image=bool(raw.get("has_post_image")),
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


def evaluate_and_persist(
    session, land_id: str, body: dict[str, Any], *, observation_start: date | None = None,
) -> dict[str, Any]:
    payload = parse_bundle_payload(land_id, body)
    payload.observation_start = observation_start
    from app.models.tables import LandParcel
    from app.services.land_risk.stored_observations import merge_stored_bundle
    from app.services.land_risk.worker import SHANGHAI, load_stored_bundle

    land = session.get(LandParcel, land_id)
    if land is not None and land.deleted_at is None:
        end = payload.as_of
        window = None
        if observation_start is not None:
            end_day = end.astimezone(SHANGHAI).date() if getattr(end, "tzinfo", None) else end.date()
            window = (observation_start, end_day)
        stored = load_stored_bundle(session, land, payload.as_of, window=window, season_id=payload.season_id)
        payload = merge_stored_bundle(payload, stored)
        if payload.observation_start is None:
            payload.observation_start = observation_start
    result = evaluate_bundle(payload)
    persisted = persist_bundle(session, result)
    return {**result, "persist": persisted}


def evaluate_from_envelope(
    envelope: dict[str, Any], stats: dict[str, Any]
) -> dict[str, Any] | None:
    """持久化回执后登记输入。有普通影像时只提交后台任务。"""
    from app.core.config import settings
    from app.core.database_sync import SyncSession
    from app.services.land_risk.worker import (
        SHANGHAI, manual_risk_windows, schedule_land_risk, schedule_manual_risk_window,
    )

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
    observed_at = _dt(
        extras.get("acquired_at") or extras.get("observed_at") or result.get("date")
    )
    auto_eval = getattr(settings, "land_risk_eval_enabled", True)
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
    risk_body = extras.get("risk_observations") or envelope.get("risk_observations")
    session = SyncSession()
    try:
        queued = []
        accepted = []
        structured_start = None
        structured_target = str(land_id) if isinstance(risk_body, dict) else None
        structured_as_of = _dt(risk_body.get("as_of")) if structured_target else None
        structured_day = structured_as_of.astimezone(SHANGHAI).date() if structured_as_of else None
        observed_day = observed_at.astimezone(SHANGHAI).date() if observed_at else None
        for target in land_ids:
            has_structured = target == structured_target
            day = structured_day if has_structured else observed_day
            windows = [
                (start, end) for start, end in manual_risk_windows(session, target)
                if day is None or start <= day <= end
            ]
            if not auto_eval and has_structured:
                if day is None or not windows:
                    continue
                structured_start = min(start for start, _ in windows)
            sent = False
            if not has_structured:
                # 多日期回执不靠单个日期放宽开关，用各请求窗内的真实产品版本去重。
                for start, end in windows:
                    _, reason = schedule_manual_risk_window(session, target, start, end)
                    sent = sent or reason is None
                if auto_eval:
                    schedule_land_risk(session, target, datetime.now(timezone.utc))
                    sent = True
            if not auto_eval and not has_structured and not sent:
                continue
            accepted.append(target)
            if sent:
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
        if not accepted:
            return None
        published = None
        if structured_target in accepted:
            published = evaluate_and_persist(session, structured_target, risk_body, observation_start=structured_start)
        session.commit()
        return {
            "land_ids": accepted,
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
