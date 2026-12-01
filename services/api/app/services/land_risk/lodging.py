"""能力 13：风后倒伏核查。不能排除物候则保持待核实，风后无影像不得写无倒伏。"""

from __future__ import annotations

from datetime import date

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
    LODGING_RADAR_CHANGE_DB,
    WIND_GUST_SCREEN_MS,
)
from app.services.land_risk.types import WindEventInput


def assess_lodging(item: WindEventInput | None, *, as_of: date | None = None) -> dict:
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
    cutoff = as_of or date.max
    # 风前/风后需来自同一传感器，且仅日期时无法证明当天影像在大风之后。
    post = (
        item.post_date
        if item.post_date and item.wind_date < item.post_date <= cutoff
        else None
    )
    s1_post = (
        item.s1_post_date
        if item.s1_post_date and item.wind_date < item.s1_post_date <= cutoff
        else None
    )
    pre = item.pre_date if item.pre_date and item.pre_date < item.wind_date else None
    s1_pre = (
        item.s1_pre_date
        if item.s1_pre_date and item.s1_pre_date < item.wind_date
        else None
    )
    observed = max(filter(None, (post, s1_post)), default=None)
    optical_delta = item.optical_delta if pre and post else None
    s1_delta = item.s1_delta_db if s1_pre and s1_post and item.s1_same_orbit else None
    event_key = f"wind:{item.wind_date.isoformat()}"
    result = {
        **base,
        "event_key": event_key,
        "wind_date": item.wind_date.isoformat(),
        "gust_ms": item.gust_ms,
        "gust_screen_ms": WIND_GUST_SCREEN_MS,
        "pre_date": pre.isoformat() if pre else None,
        "post_date": post.isoformat() if post else None,
        "optical_delta": optical_delta,
        "s1_pre_date": s1_pre.isoformat() if s1_pre else None,
        "s1_post_date": s1_post.isoformat() if s1_post else None,
        "s1_same_orbit": item.s1_same_orbit,
        "s1_delta_db": s1_delta,
        "phenology_excluded": bool(item.phenology_excluded),
        "in_season": bool(item.in_season),
        "has_post_image": bool(observed),
        "date": observed.isoformat() if observed else None,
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
    if not item.in_season or item.gust_ms is None or item.gust_ms < WIND_GUST_SCREEN_MS:
        return {
            **result,
            "card_status": CARD_INSUFFICIENT_DATA,
            "reason": "missing_qualified_in_season_wind_event",
        }
    if not ((pre and post) or (s1_pre and s1_post and item.s1_same_orbit)):
        return {
            **result,
            "card_status": CARD_INSUFFICIENT_DATA,
            "reason": "missing_comparable_pre_wind_image",
        }
    optical_drop = optical_delta is not None and optical_delta <= -LODGING_OPTICAL_DROP
    # 同轨只代表可对比；仍需有达到试运行筛选线的散射变化。
    radar_ok = s1_delta is not None and abs(s1_delta) >= LODGING_RADAR_CHANGE_DB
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
            "card_status": CARD_OBSERVED_ANOMALY
            if optical_drop or radar_ok
            else CARD_NO_NEW_RISK,
            "reason": "insufficient_to_confirm_lodging",
            "judgment_status": JUDGMENT_NEEDS_REVIEW,
            "lodging_confirmed": False,
            "alert_eligible": False,
            "called_no_lodging": False,
        }
    )
    return result
