"""能力 08/09：雨后滞水，退水恢复附在同一暴雨事件上。"""

from __future__ import annotations

from datetime import date, timedelta

from agric_satellite_analysis_common.land_risk_stored import PONDING_BASELINE_MAX_DAYS

from app.services.land_risk.constants import (
    ALGORITHM_VERSION,
    CARD_INSUFFICIENT_DATA,
    CARD_NO_NEW_RISK,
    CARD_OBSERVED_ANOMALY,
    CARD_RECOVERED,
    CARD_WAITING_INPUT,
    JUDGMENT_NEEDS_REVIEW,
    JUDGMENT_NONE,
    JUDGMENT_OBSERVED,
    LIFECYCLE_MONITORING,
    LIFECYCLE_OPEN,
    LIFECYCLE_RECOVERED,
    MNDWI_WATER,
    PONDING_OBSERVE_DAYS,
    S1_PONDING_DROP_DB,
)
from app.services.land_risk.types import PondingInput


def assess_ponding(item: PondingInput | None, *, as_of: date | None = None) -> dict:
    base = {
        "capability": "ev08",
        "algorithm_version": ALGORITHM_VERSION,
        "alert_eligible": False,
        "inundation_confirmed": False,
        "invented_area": False,
        "recovery_started": False,
        "recovery": None,
        "judgment_status": JUDGMENT_NONE,
        "lifecycle": LIFECYCLE_OPEN,
    }
    if item is None:
        return {
            **base,
            "card_status": CARD_WAITING_INPUT,
            "reason": "no_rain_event",
        }
    cutoff = as_of or date.max
    days = (cutoff - item.rain_end).days if as_of else item.days_since_rain
    if item.rain_start > item.rain_end or item.rain_end > cutoff:
        return {**base, "card_status": CARD_WAITING_INPUT, "reason": "no_rain_event"}
    # 日期粒度下无法证明雨停当天的影像晚于降雨，使用雨停后的 7 个自然日。
    last_day = min(cutoff, item.rain_end + timedelta(days=PONDING_OBSERVE_DAYS))
    optical = (
        item.optical_date
        if (
            item.optical_date
            and item.rain_end < item.optical_date <= last_day
            and item.has_qualified_optical_within_7d is not False
        )
        else None
    )
    radar_post = (
        item.s1_post_date
        if (item.s1_post_date and item.rain_end < item.s1_post_date <= last_day)
        else None
    )
    radar_pre = (
        item.s1_pre_date
        if item.s1_pre_date and 0 < (item.rain_start - item.s1_pre_date).days <= PONDING_BASELINE_MAX_DAYS
        else None
    )
    s1_drop = None
    if (
        radar_pre
        and radar_post
        and item.s1_same_orbit
        and (item.s1_pre_vv_db is not None and item.s1_post_vv_db is not None)
    ):
        s1_drop = item.s1_pre_vv_db - item.s1_post_vv_db
    waterish = optical and (
        (item.mndwi_median is not None and item.mndwi_median >= MNDWI_WATER)
        or (item.mndwi_water_fraction is not None and item.mndwi_water_fraction > 0.05)
    )
    s1_strong = s1_drop is not None and s1_drop >= S1_PONDING_DROP_DB
    confirmed = bool(
        (item.inundation_confirmed and (optical or radar_post))
        or (waterish and s1_strong)
    )
    observed = max(filter(None, (optical, radar_post)), default=None)
    # 调用方给了确认但没有范围时，仍不编面积。
    area = item.inundation_area_ha if confirmed else None
    geojson = item.inundation_geojson if confirmed else None
    event_key = f"rain:{item.rain_start.isoformat()}:{item.rain_end.isoformat()}"
    result = {
        **base,
        "event_key": event_key,
        "rain_start": item.rain_start.isoformat(),
        "rain_end": item.rain_end.isoformat(),
        "amount_mm": item.amount_mm,
        "peak_mm": item.peak_mm,
        "days_since_rain": days,
        "has_qualified_optical_within_7d": bool(optical),
        "optical_date": optical.isoformat() if optical else None,
        "mndwi_median": item.mndwi_median if optical else None,
        "mndwi_water_fraction": item.mndwi_water_fraction if optical else None,
        "s1_pre_date": radar_pre.isoformat() if radar_pre else None,
        "date": observed.isoformat() if observed else None,
        "s1_post_date": radar_post.isoformat() if radar_post else None,
        "s1_drop_db": s1_drop,
        "s1_same_orbit": item.s1_same_orbit,
        "inundation_confirmed": confirmed,
        "inundation_area_ha": area,
        "inundation_geojson": geojson,
    }
    if not optical and not confirmed and not s1_strong:
        # 7 天内无合格影像：资料不足，不能解释成无积水。
        observe_elapsed = days is not None and days >= PONDING_OBSERVE_DAYS
        result.update(
            {
                "card_status": CARD_INSUFFICIENT_DATA
                if observe_elapsed
                else CARD_WAITING_INPUT,
                "reason": "no_qualified_image_within_7d",
                "interpreted_as_no_ponding": False,
            }
        )
        return result
    if not confirmed and (waterish or s1_strong):
        # 单一传感器的明水或低散射仅是核查线索，仍可能与土壤或冠层变化混淆。
        return {
            **result,
            "card_status": CARD_OBSERVED_ANOMALY,
            "reason": "unverified_post_rain_water_signal",
            "judgment_status": JUDGMENT_NEEDS_REVIEW,
        }
    if not confirmed:
        result.update(
            {
                "card_status": CARD_NO_NEW_RISK,
                "reason": "inundation_not_confirmed",
                "interpreted_as_no_ponding": False,
                "alert_eligible": False,
            }
        )
        # 08 未确认受淹范围，不启动 09。
        result["recovery"] = None
        result["recovery_started"] = False
        return result

    recovery = _assess_recovery(item, observed=observed, cutoff=cutoff)
    result["recovery"] = recovery
    result["recovery_started"] = bool(recovery and recovery.get("started"))
    if recovery and recovery.get("started"):
        result["date"] = recovery["recovery_date"]
    if recovery and recovery.get("recovered"):
        result.update(
            {
                "card_status": CARD_RECOVERED,
                "reason": "receded_and_recovering",
                "judgment_status": JUDGMENT_OBSERVED,
                "lifecycle": LIFECYCLE_RECOVERED,
                "alert_eligible": False,
            }
        )
        return result
    if recovery and recovery.get("started"):
        result.update(
            {
                "card_status": CARD_OBSERVED_ANOMALY,
                "reason": "receded_awaiting_recovery",
                "judgment_status": JUDGMENT_NEEDS_REVIEW,
                "lifecycle": LIFECYCLE_MONITORING,
                "alert_eligible": True,
            }
        )
        return result
    result.update(
        {
            "card_status": CARD_OBSERVED_ANOMALY,
            "reason": "inundation_confirmed",
            "judgment_status": JUDGMENT_OBSERVED,
            "lifecycle": LIFECYCLE_MONITORING,
            "alert_eligible": True,
        }
    )
    return result


def _assess_recovery(item: PondingInput, *, observed: date, cutoff: date) -> dict:
    if not (
        item.receding_observed
        and item.recovery_date
        and observed < item.recovery_date <= cutoff
    ):
        return {
            "started": False,
            "recovered": False,
            "reason": "inundation_still_present",
        }
    return {
        "started": True,
        "recovered": item.recovery_slope is not None and item.recovery_slope > 0,
        "awaiting": item.recovery_slope is None,
        "slope": item.recovery_slope,
        "recovery_date": item.recovery_date.isoformat() if item.recovery_date else None,
        "reason": "receded_awaiting_recovery"
        if item.recovery_slope is None
        else "recovery_slope_available",
        "invented_area": False,
    }
