"""能力 13：风后倒伏核查。不能排除物候则保持待核实，风后无影像不得写无倒伏。"""

from __future__ import annotations

from app.services.land_risk.constants import (
    ALGORITHM_VERSION,
    CARD_INSUFFICIENT_DATA,
    CARD_NO_NEW_RISK,
    CARD_OBSERVED_ANOMALY,
    CARD_WAITING_INPUT,
    JUDGMENT_NEEDS_REVIEW,
    JUDGMENT_NONE,
    JUDGMENT_OBSERVED,
    LIFECYCLE_MONITORING,
    LIFECYCLE_OPEN,
    LODGING_OPTICAL_DROP,
    WIND_GUST_SCREEN_MS,
)
from app.services.land_risk.types import WindEventInput


def assess_lodging(item: WindEventInput | None) -> dict:
    base = {
        "capability": "ev13",
        "algorithm_version": ALGORITHM_VERSION,
        "alert_eligible": False,
        "lodging_confirmed": False,
        "called_no_lodging": False,
        "gust_threshold_calibrated": False,
        "judgment_status": JUDGMENT_NONE,
        "lifecycle": LIFECYCLE_OPEN,
    }
    if item is None:
        return {**base, "card_status": CARD_WAITING_INPUT, "reason": "no_wind_event"}
    event_key = f"wind:{item.wind_date.isoformat()}"
    result = {
        **base,
        "event_key": event_key,
        "wind_date": item.wind_date.isoformat(),
        "gust_ms": item.gust_ms,
        "gust_screen_ms": WIND_GUST_SCREEN_MS,
        "pre_date": item.pre_date.isoformat() if item.pre_date else None,
        "post_date": item.post_date.isoformat() if item.post_date else None,
        "optical_delta": item.optical_delta,
        "s1_pre_date": item.s1_pre_date.isoformat() if item.s1_pre_date else None,
        "s1_post_date": item.s1_post_date.isoformat() if item.s1_post_date else None,
        "s1_same_orbit": item.s1_same_orbit,
        "s1_delta_db": item.s1_delta_db,
        "phenology_excluded": bool(item.phenology_excluded),
        "in_season": bool(item.in_season),
        "has_post_image": bool(item.has_post_image or item.post_date or item.s1_post_date),
    }
    if not result["has_post_image"]:
        result.update(
            {
                "card_status": CARD_INSUFFICIENT_DATA,
                "reason": "no_post_wind_image",
                "called_no_lodging": False,
                "judgment_status": JUDGMENT_NEEDS_REVIEW,
            }
        )
        return result
    optical_drop = item.optical_delta is not None and item.optical_delta <= -LODGING_OPTICAL_DROP
    radar_ok = bool(item.s1_same_orbit and item.s1_delta_db is not None)
    if not item.phenology_excluded:
        result.update(
            {
                "card_status": CARD_OBSERVED_ANOMALY
                if optical_drop or radar_ok
                else CARD_NO_NEW_RISK,
                "reason": "phenology_not_excluded",
                "judgment_status": JUDGMENT_NEEDS_REVIEW,
                "lodging_confirmed": False,
                "alert_eligible": False,
            }
        )
        # 若只是风后继续增绿或变化不大，保持待核实而不是「无倒伏」。
        if not optical_drop:
            result["card_status"] = CARD_NO_NEW_RISK
            result["called_no_lodging"] = False
        return result
    if optical_drop and radar_ok:
        result.update(
            {
                "card_status": CARD_OBSERVED_ANOMALY,
                "reason": "optical_and_radar_consistent",
                "judgment_status": JUDGMENT_OBSERVED,
                "lifecycle": LIFECYCLE_MONITORING,
                "lodging_confirmed": True,
                "alert_eligible": True,
            }
        )
        return result
    result.update(
        {
            "card_status": CARD_OBSERVED_ANOMALY if optical_drop or radar_ok else CARD_NO_NEW_RISK,
            "reason": "insufficient_to_confirm_lodging",
            "judgment_status": JUDGMENT_NEEDS_REVIEW,
            "lodging_confirmed": False,
            "alert_eligible": False,
            "called_no_lodging": False,
        }
    )
    return result
