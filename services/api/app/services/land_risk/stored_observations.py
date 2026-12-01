"""把入库产品算出的结构化观测并入正式 BundleInput。"""

from __future__ import annotations

from dataclasses import replace
from datetime import date, datetime
from typing import Any, Sequence

from agric_satellite_analysis_common.land_risk_stored import (
    build_stored_observation_payload,
)
from app.services.land_risk.evaluate import BundleInput, SHANGHAI
from app.services.land_risk.types import (
    EmergenceInput,
    FingerprintInput,
    FieldObservation,
    GreenupInput,
    MoistureInput,
    PondingInput,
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


def _apply_patches(
    observations: list[FieldObservation],
    patches: dict[str, dict],
) -> list[FieldObservation]:
    updated = []
    for obs in observations:
        patch = patches.get(obs.source_id)
        if not patch:
            updated.append(obs)
            continue
        updated.append(
            replace(
                obs,
                patch_area_ha=obs.patch_area_ha or patch.get("patch_area_ha"),
                patch_geojson=obs.patch_geojson or patch.get("patch_geojson"),
                patch_label=obs.patch_label or patch.get("patch_label"),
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
) -> BundleInput:
    """用入库产品补齐一期/二期观测。调用方已给的字段默认保留。"""
    as_of = payload.as_of
    as_of_date = as_of.astimezone(SHANGHAI).date() if as_of.tzinfo else as_of.date()
    computed = build_stored_observation_payload(
        s2_scenes=s2_scenes,
        s1_scenes=s1_scenes,
        weather=weather,
        records=[
            {"sow_date": rec.sow_date, "crop": rec.crop} for rec in payload.records
        ],
        optical_windows=[
            {
                "start": win.start,
                "end": win.end,
                "peak": win.peak,
                "season_id": None,
            }
            for win in payload.optical_windows
        ],
        as_of=as_of_date,
        season_id=payload.season_id,
    )
    observations = _apply_patches(payload.observations, computed.get("patches") or {})
    rains = payload.rain_windows or _rain_windows(computed.get("rain_windows"))
    if overwrite or not payload.rain_windows:
        rains = _rain_windows(computed.get("rain_windows")) or payload.rain_windows

    def take(existing, built):
        return built if overwrite or existing is None else existing

    # evaluate 会把 ponding 与 ponding_events 一并发布；同一场雨只保留列表。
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
    built_ponding = None if ponding_events else _ponding(computed.get("ponding"))

    return replace(
        payload,
        observations=observations,
        rain_windows=rains,
        patch_iou=take(payload.patch_iou, computed.get("patch_iou")),
        common_coverage_fraction=take(
            payload.common_coverage_fraction, computed.get("common_coverage_fraction")
        ),
        greenup=take(payload.greenup, _greenup(computed.get("greenup"))),
        emergence=take(payload.emergence, _emergence(computed.get("emergence"))),
        fingerprint=take(payload.fingerprint, _fingerprint(computed.get("fingerprint"))),
        ponding=take(payload.ponding, built_ponding),
        ponding_events=ponding_events,
        moisture=take(payload.moisture, _moisture(computed.get("moisture"))),
        wind_events=payload.wind_events,
    )


__all__ = ["enrich_bundle_from_products"]


def merge_stored_bundle(payload: BundleInput, stored: BundleInput) -> BundleInput:
    """把入库推算结果并入已有报送，不覆盖调用方已给的字段。"""
    patches = {
        obs.source_id: obs
        for obs in stored.observations
        if obs.patch_area_ha or obs.patch_geojson
    }
    observations = list(payload.observations)
    if observations:
        merged = []
        for obs in observations:
            other = patches.get(obs.source_id)
            if other and not obs.patch_area_ha:
                merged.append(
                    replace(
                        obs,
                        patch_area_ha=other.patch_area_ha,
                        patch_geojson=other.patch_geojson,
                        patch_label=other.patch_label,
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
        patch_iou=take(payload.patch_iou, stored.patch_iou),
        common_coverage_fraction=take(
            payload.common_coverage_fraction, stored.common_coverage_fraction
        ),
        greenup=take(payload.greenup, stored.greenup),
        emergence=take(payload.emergence, stored.emergence),
        fingerprint=take(payload.fingerprint, stored.fingerprint),
        ponding_events=payload.ponding_events or stored.ponding_events,
        ponding=take(payload.ponding, None if (payload.ponding_events or stored.ponding_events) else stored.ponding),
        moisture=take(payload.moisture, stored.moisture),
        wind_events=payload.wind_events or stored.wind_events,
    )
