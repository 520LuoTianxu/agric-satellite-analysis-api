"""把入库产品算出的结构化观测并入正式 BundleInput。"""

from __future__ import annotations

from dataclasses import replace
from datetime import date, datetime
from typing import Any, Sequence

from agric_satellite_analysis_common.land_risk_stored import (
    build_stored_observation_payload,
)
from app.services.land_risk.crop_context import crop_family
from app.services.land_risk.evaluate import BundleInput, SHANGHAI
from app.services.land_risk.seasons import attribute_seasons, current_season
from app.services.land_risk.types import (
    EmergenceInput,
    FingerprintInput,
    FieldObservation,
    GreenupInput,
    MoistureInput,
    PondingInput,
    OpticalWindow,
    RainWindow,
)


def _day(value: date | datetime | str | None) -> date | None:
    if value is None:
        return None
    if isinstance(value, datetime):
        return value.astimezone(SHANGHAI).date() if value.tzinfo else value.date()
    if isinstance(value, date):
        return value
    return date.fromisoformat(str(value)[:10])


def _iso_date(value: str | date | None) -> date | None:
    return _day(value)


def _greenup(raw: dict[str, Any] | None) -> GreenupInput | None:
    if not raw:
        return None
    return GreenupInput(
        midpoint_date=_iso_date(raw.get("midpoint_date")),
        midpoint_uncertainty_days=raw.get("midpoint_uncertainty_days"),
        winter_platform_date=_iso_date(raw.get("winter_platform_date")),
        winter_platform_value=raw.get("winter_platform_value"),
        spring_obs_count=int(raw.get("spring_obs_count") or 0),
        ring_used_for_timing=bool(raw.get("ring_used_for_timing")),
        crop_label=raw.get("crop_label"),
        season_id=raw.get("season_id"),
    )


def _emergence(raw: dict[str, Any] | None) -> EmergenceInput | None:
    if not raw:
        return None
    return EmergenceInput(
        sow_date=_iso_date(raw.get("sow_date")),
        window_start=_iso_date(raw.get("window_start")),
        window_end=_iso_date(raw.get("window_end")),
        window_estimated=bool(raw.get("window_estimated")),
        field_greened=bool(raw.get("field_greened")),
        field_median=raw.get("field_median"),
        index_name=str(raw.get("index_name") or "savi"),
        patch_area_ha=raw.get("patch_area_ha"),
        patch_geojson=raw.get("patch_geojson"),
        patch_label=raw.get("patch_label"),
        persistent=bool(raw.get("persistent")),
        obs_count=int(raw.get("obs_count") or 0),
        date=_iso_date(raw.get("date")),
    )


def _fingerprint(raw: dict[str, Any] | None) -> FingerprintInput | None:
    if not raw:
        return None
    return FingerprintInput(
        comparable_seasons=int(raw.get("comparable_seasons") or 0),
        ratio_threshold=float(raw.get("ratio_threshold") or 0.75),
        core_area_ha=raw.get("core_area_ha"),
        core_fraction=raw.get("core_fraction"),
        geojson=raw.get("geojson"),
        season_kind=raw.get("season_kind"),
        season_ids=tuple(raw.get("season_ids") or ()),
    )


def _ponding(raw: dict[str, Any] | None) -> PondingInput | None:
    if not raw or not raw.get("rain_start") or not raw.get("rain_end"):
        return None
    start = _iso_date(raw.get("rain_start"))
    end = _iso_date(raw.get("rain_end"))
    if start is None or end is None:
        return None
    return PondingInput(
        rain_start=start,
        rain_end=end,
        amount_mm=raw.get("amount_mm"),
        peak_mm=raw.get("peak_mm"),
        days_since_rain=raw.get("days_since_rain"),
        has_qualified_optical_within_7d=raw.get("has_qualified_optical_within_7d"),
        optical_date=_iso_date(raw.get("optical_date")),
        mndwi_median=raw.get("mndwi_median"),
        mndwi_water_fraction=raw.get("mndwi_water_fraction"),
        s1_pre_date=_iso_date(raw.get("s1_pre_date")),
        s1_post_date=_iso_date(raw.get("s1_post_date")),
        s1_pre_vv_db=raw.get("s1_pre_vv_db"),
        s1_post_vv_db=raw.get("s1_post_vv_db"),
        s1_same_orbit=bool(raw.get("s1_same_orbit")),
        inundation_confirmed=bool(raw.get("inundation_confirmed")),
        inundation_area_ha=raw.get("inundation_area_ha"),
        inundation_geojson=raw.get("inundation_geojson"),
        receding_observed=bool(raw.get("receding_observed")),
        recovery_slope=raw.get("recovery_slope"),
        recovery_date=_iso_date(raw.get("recovery_date")),
        available_at=None,
    )


def _moisture(raw: dict[str, Any] | None) -> MoistureInput | None:
    if not raw or not raw.get("date"):
        return None
    day = _iso_date(raw.get("date"))
    if day is None:
        return None
    return MoistureInput(
        date=day,
        ndmi=raw.get("ndmi"),
        ndvi=raw.get("ndvi"),
        ndmi_residual=raw.get("ndmi_residual"),
        precip_minus_et0_15d=raw.get("precip_minus_et0_15d"),
        independent_obs_count=int(raw.get("independent_obs_count") or 1),
        has_irrigation_record=bool(raw.get("has_irrigation_record")),
    )


def _rain_windows(rows: Sequence[dict] | None) -> list[RainWindow]:
    out: list[RainWindow] = []
    for raw in rows or []:
        start = _iso_date(raw.get("start"))
        end = _iso_date(raw.get("end"))
        if start is None or end is None:
            continue
        out.append(RainWindow(start, end, amount_mm=raw.get("amount_mm")))
    return out


def fingerprint_context(
    attribution: dict,
    active: dict | None,
    optical: Sequence[OpticalWindow],
    as_of: date,
) -> tuple[str | None, list[dict]]:
    # 作物由实绩或明确的单作物计划提供，光学作物猜测不能当作同作物证据。
    if not active or active.get("attribution_source") not in {"record", "plan"}:
        return None, []
    crop = crop_family(active.get("crop_label"))
    if not crop:
        return None, []
    comparable = []
    for season in attribution["windows"]:
        if (season.get("attribution_source") not in {"record", "plan"}
                or crop_family(season.get("crop_label")) != crop):
            continue
        start, end = _day(season["start_date"]), _day(season["end_date"])
        if not (start and end and end <= as_of):
            continue
        # 峰值落在正式作季边界内，优先用与作季重合时间最长的光学窗。
        candidates = [win for win in optical if win.peak and start <= win.peak <= end]
        if candidates:
            selected = max(candidates, key=lambda win: min(end, win.end) - max(start, win.start))
            comparable.append({**season, "start": start, "end": end, "peak": selected.peak, "crop_label": crop})
    return crop, comparable


def _apply_patches(
    observations: list[FieldObservation],
    patches: dict[str, dict],
) -> list[FieldObservation]:
    updated = []
    for obs in observations:
        patch = patches.get(obs.source_id)
        if not patch or patch["observation_date"] != obs.date.isoformat() or obs.patch_area_ha or obs.patch_geojson:
            updated.append(obs)
            continue
        updated.append(
            replace(
                obs,
                patch_area_ha=obs.patch_area_ha or patch.get("patch_area_ha"),
                patch_geojson=obs.patch_geojson or patch.get("patch_geojson"),
                patch_label=obs.patch_label or patch.get("patch_label"),
                stored_patch_mask={key: patch[key] for key in ("low_keys", "clear_keys")},
            )
        )
    return updated


def enrich_bundle_from_products(
    payload: BundleInput,
    *,
    s2_scenes: Sequence[dict[str, Any]],
    s1_scenes: Sequence[dict[str, Any]] | None = None,
    weather: Sequence[dict[str, Any]] | None = None,
    overwrite: bool = False,
    analysis_start: date | None = None,
) -> BundleInput:
    """用入库产品补齐一期/二期观测。调用方已给的字段默认保留。"""
    as_of = payload.as_of
    as_of_date = as_of.astimezone(SHANGHAI).date() if as_of.tzinfo else as_of.date()
    attribution = attribute_seasons(payload.records, payload.plans, payload.optical_windows)
    active = current_season(attribution, as_of_date, payload.season_id)
    crop, comparable = fingerprint_context(attribution, active, payload.optical_windows, as_of_date)
    # 播种证据只取本季，避免回放作季时使用其他季的播种日。
    sow_records = [
        {"sow_date": rec.sow_date}
        for rec in payload.records
        if active and rec.sow_date == _day(active["start_date"])
    ]
    computed = build_stored_observation_payload(
        s2_scenes=s2_scenes,
        s1_scenes=s1_scenes,
        weather=weather,
        records=sow_records,
        optical_windows=comparable,
        as_of=as_of_date,
        season_id=active["season_id"] if active else payload.season_id,
        crop_label=crop or (active["crop_label"] if active else None),
        analysis_start=analysis_start,
    )
    observations = _apply_patches(payload.observations, computed.get("patches") or {})
    rains = payload.rain_windows or _rain_windows(computed.get("rain_windows"))
    if overwrite or not payload.rain_windows:
        rains = _rain_windows(computed.get("rain_windows")) or payload.rain_windows

    def take(existing, built):
        return built if overwrite or existing is None else existing

    # 自动计算只生成事件列表，显式报送与自动事件在评估截面内统一去重。
    built_ponding_events = [
        item
        for item in (_ponding(raw) for raw in computed.get("ponding_events") or [])
        if item
    ]
    ponding_events = (
        payload.ponding_events
        if payload.ponding_events and not overwrite
        else built_ponding_events
    )

    return replace(
        payload,
        observations=observations,
        rain_windows=rains,
        greenup=take(payload.greenup, _greenup(computed.get("greenup"))),
        emergence=take(payload.emergence, _emergence(computed.get("emergence"))),
        fingerprint=take(payload.fingerprint, _fingerprint(computed.get("fingerprint"))),
        ponding=None if overwrite else payload.ponding,
        ponding_events=ponding_events,
        moisture=take(payload.moisture, _moisture(computed.get("moisture"))),
        wind_events=payload.wind_events,
    )


__all__ = ["enrich_bundle_from_products"]


def merge_stored_bundle(payload: BundleInput, stored: BundleInput) -> BundleInput:
    """把入库推算结果并入已有报送，不覆盖调用方已给的字段。"""
    patches = {
        (obs.date, obs.source_type, obs.source_id, obs.source_version): obs
        for obs in stored.observations
        if obs.patch_area_ha or obs.patch_geojson
    }
    observations = list(payload.observations)
    if observations:
        merged = []
        for obs in observations:
            other = patches.get((obs.date, obs.source_type, obs.source_id, obs.source_version))
            if other and not (obs.patch_area_ha or obs.patch_geojson):
                merged.append(
                    replace(
                        obs,
                        patch_area_ha=other.patch_area_ha,
                        patch_geojson=other.patch_geojson,
                        patch_label=other.patch_label,
                        stored_patch_mask=other.stored_patch_mask,
                    )
                )
            else:
                merged.append(obs)
        observations = merged
    else:
        observations = list(stored.observations)

    def take(existing, built):
        return existing if existing is not None else built

    return replace(
        payload,
        observations=observations,
        quality=payload.quality or stored.quality,
        records=payload.records or stored.records,
        plans=payload.plans or stored.plans,
        optical_windows=payload.optical_windows or stored.optical_windows,
        rain_windows=payload.rain_windows or stored.rain_windows,
        greenup=take(payload.greenup, stored.greenup),
        emergence=take(payload.emergence, stored.emergence),
        fingerprint=take(payload.fingerprint, stored.fingerprint),
        ponding_events=[*payload.ponding_events, *stored.ponding_events],
        ponding=take(payload.ponding, None if (payload.ponding_events or stored.ponding_events) else stored.ponding),
        moisture=take(payload.moisture, stored.moisture),
        wind_events=payload.wind_events or stored.wind_events,
    )
