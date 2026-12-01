"""能力 08/09：雨后滞水，退水恢复附在同一暴雨事件上。"""

from __future__ import annotations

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


def assess_ponding(item: PondingInput | None, *, as_of=None) -> dict:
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
    days = item.days_since_rain
    within_7 = item.has_qualified_optical_within_7d
    if within_7 is None:
        if item.optical_date and item.rain_end:
            within_7 = (item.optical_date - item.rain_end).days <= PONDING_OBSERVE_DAYS
        else:
            within_7 = False
    s1_drop = None
    if item.s1_pre_vv_db is not None and item.s1_post_vv_db is not None:
        s1_drop = item.s1_pre_vv_db - item.s1_post_vv_db
    waterish = (
        item.mndwi_median is not None and item.mndwi_median >= MNDWI_WATER
    ) or (
        item.mndwi_water_fraction is not None and item.mndwi_water_fraction > 0.05
    )
    s1_strong = bool(
        item.s1_same_orbit and s1_drop is not None and s1_drop >= S1_PONDING_DROP_DB
    )
    # 只有调用方已确认，或光学明水/同轨雷达下降同时达到筛选线，才算确认受淹。
    confirmed = bool(item.inundation_confirmed) or (waterish and s1_strong)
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
        "has_qualified_optical_within_7d": bool(within_7),
        "optical_date": item.optical_date.isoformat() if item.optical_date else None,
        "mndwi_median": item.mndwi_median,
        "mndwi_water_fraction": item.mndwi_water_fraction,
        "s1_pre_date": item.s1_pre_date.isoformat() if item.s1_pre_date else None,
        "s1_post_date": item.s1_post_date.isoformat() if item.s1_post_date else None,
        "s1_drop_db": s1_drop,
        "s1_same_orbit": item.s1_same_orbit,
        "inundation_confirmed": confirmed,
        "inundation_area_ha": area,
        "inundation_geojson": geojson,
    }
    if not within_7 and not confirmed and not (item.s1_post_date or item.optical_date):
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

    recovery = _assess_recovery(item, confirmed=True)
    result["recovery"] = recovery
    result["recovery_started"] = bool(recovery and recovery.get("started"))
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


def _assess_recovery(item: PondingInput, *, confirmed: bool) -> dict | None:
    if not confirmed:
        return None
    if not item.receding_observed:
        return {"started": False, "recovered": False, "reason": "inundation_still_present"}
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
