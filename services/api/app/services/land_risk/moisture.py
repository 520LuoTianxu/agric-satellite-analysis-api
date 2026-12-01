"""能力 11：冠层水分异常。只展示 NDMI 相对偏离，不断言根区缺水或受旱面积。"""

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
    MOISTURE_MIN_INDEPENDENT_OBS,
)
from app.services.land_risk.types import MoistureInput

# 工作筛选线，不是受旱面积门槛。
RESIDUAL_SCREEN = -0.05


def assess_moisture(item: MoistureInput | None) -> dict:
    base = {
        "capability": "ev11",
        "algorithm_version": ALGORITHM_VERSION,
        "alert_eligible": False,
        "root_zone_claimed": False,
        "drought_area_ha": None,
        "judgment_status": JUDGMENT_NONE,
        "lifecycle": LIFECYCLE_OPEN,
    }
    if item is None:
        return {**base, "card_status": CARD_WAITING_INPUT, "reason": "waiting_for_ndmi"}
    residual = item.ndmi_residual
    result = {
        **base,
        "date": item.date.isoformat(),
        "ndmi": item.ndmi,
        "ndvi": item.ndvi,
        "ndmi_residual": residual,
        "precip_minus_et0_15d": item.precip_minus_et0_15d,
        "independent_obs_count": item.independent_obs_count,
        "has_irrigation_record": item.has_irrigation_record,
    }
    if residual is None or item.ndmi is None:
        # 单次指数无法替代同物候基线，不能用缺失的残差判定没有水分异常。
        result.update(
            {
                "card_status": CARD_INSUFFICIENT_DATA,
                "reason": "missing_ndmi"
                if item.ndmi is None
                else "missing_ndmi_baseline",
            }
        )
        return result
    dryish = residual is not None and residual <= RESIDUAL_SCREEN
    wet_deficit = (
        item.precip_minus_et0_15d is not None and item.precip_minus_et0_15d < 0
    )
    if not dryish:
        result.update(
            {
                "card_status": CARD_NO_NEW_RISK,
                "reason": "no_canopy_moisture_departure",
            }
        )
        return result
    enough = item.independent_obs_count >= MOISTURE_MIN_INDEPENDENT_OBS
    if not enough:
        result.update(
            {
                "card_status": CARD_OBSERVED_ANOMALY,
                "reason": "single_period_departure",
                "judgment_status": JUDGMENT_NEEDS_REVIEW,
                "alert_eligible": False,
            }
        )
        return result
    result.update(
        {
            "card_status": CARD_OBSERVED_ANOMALY,
            "reason": "persistent_canopy_moisture_departure",
            "judgment_status": JUDGMENT_OBSERVED,
            "lifecycle": LIFECYCLE_MONITORING,
            "alert_eligible": True,
            "weather_context": "precip_minus_et0_negative"
            if wet_deficit
            else "indexed_only",
            "root_zone_claimed": False,
        }
    )
    return result
