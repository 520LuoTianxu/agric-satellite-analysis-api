"""能力 03：返青时差。只展示遥感增绿中点，不得当作农学返青日，也不得用 2 km 环说早晚。"""

from __future__ import annotations

from app.services.land_risk.constants import (
    ALGORITHM_VERSION,
    CARD_INSUFFICIENT_DATA,
    CARD_NO_NEW_RISK,
    CARD_WAITING_INPUT,
    GREENUP_MIN_SPRING_OBS,
    JUDGMENT_NONE,
    LIFECYCLE_OPEN,
)
from app.services.land_risk.types import GreenupInput


def assess_greenup(item: GreenupInput | None) -> dict:
    """监测/物候标记。永远不作为默认业务预警。"""
    base = {
        "capability": "ev03",
        "algorithm_version": ALGORITHM_VERSION,
        "is_agronomic_greenup": False,
        "ring_timing_used": False,
        "alert_eligible": False,
        "lifecycle": LIFECYCLE_OPEN,
        "judgment_status": JUDGMENT_NONE,
        "midpoint_date": None,
        "midpoint_uncertainty_days": None,
        "zone_midpoints": [],
        "spring_obs_count": 0,
        "official_offset_published": False,
    }
    if item is None:
        return {
            **base,
            "card_status": CARD_WAITING_INPUT,
            "reason": "waiting_for_spring_obs",
        }
    zones = [
        {
            "zone": z.zone,
            "midpoint_date": z.midpoint_date.isoformat() if z.midpoint_date else None,
            "delta_days": z.delta_days,
        }
        for z in item.zone_midpoints
    ]
    base.update(
        {
            "midpoint_date": item.midpoint_date.isoformat() if item.midpoint_date else None,
            "midpoint_uncertainty_days": item.midpoint_uncertainty_days,
            "winter_platform_date": item.winter_platform_date.isoformat()
            if item.winter_platform_date
            else None,
            "spring_obs_count": item.spring_obs_count,
            "zone_midpoints": zones,
            "ring_timing_used": bool(item.ring_used_for_timing),
        }
    )
    # 用 2 km 环比较早晚时，一律不发布正式时差。
    if item.ring_used_for_timing:
        return {
            **base,
            "card_status": CARD_NO_NEW_RISK,
            "reason": "ring_not_same_crop_baseline",
            "official_offset_published": False,
        }
    if item.spring_obs_count < GREENUP_MIN_SPRING_OBS or item.midpoint_date is None:
        return {
            **base,
            "card_status": CARD_INSUFFICIENT_DATA
            if item.spring_obs_count > 0
            else CARD_WAITING_INPUT,
            "reason": "insufficient_spring_obs",
            "official_offset_published": False,
        }
    return {
        **base,
        "card_status": CARD_NO_NEW_RISK,
        "reason": "remote_sensing_midpoint_only",
        "official_offset_published": False,
        "available": True,
    }
