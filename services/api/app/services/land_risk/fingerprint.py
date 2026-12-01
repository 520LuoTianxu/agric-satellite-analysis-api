"""能力 06：多年条带指纹。工具图层，不得写成正在扩张，也不断定原因。"""

from __future__ import annotations

from app.services.land_risk.constants import (
    ALGORITHM_VERSION,
    CARD_NO_NEW_RISK,
    CARD_WAITING_INPUT,
    FINGERPRINT_MIN_SEASONS,
    FINGERPRINT_RATIO,
    JUDGMENT_NONE,
    LIFECYCLE_OPEN,
)
from app.services.land_risk.types import FingerprintInput


def assess_fingerprint(item: FingerprintInput | None) -> dict:
    base = {
        "capability": "ev06",
        "algorithm_version": ALGORITHM_VERSION,
        "alert_eligible": False,
        "layer_available": False,
        "expanding": False,
        "cause_stated": False,
        "card_status": CARD_WAITING_INPUT,
        "judgment_status": JUDGMENT_NONE,
        "lifecycle": LIFECYCLE_OPEN,
        "comparable_seasons": 0,
        "ratio_threshold": FINGERPRINT_RATIO,
    }
    if item is None:
        return {**base, "reason": "waiting_for_comparable_seasons"}
    n = int(item.comparable_seasons or 0)
    result = {
        **base,
        "comparable_seasons": n,
        "ratio_threshold": item.ratio_threshold or FINGERPRINT_RATIO,
        "core_area_ha": item.core_area_ha,
        "core_fraction": item.core_fraction,
        "geojson": item.geojson,
        "season_kind": item.season_kind,
        "season_ids": list(item.season_ids or ()),
    }
    if n < FINGERPRINT_MIN_SEASONS:
        result.update(
            {
                "card_status": CARD_WAITING_INPUT,
                "reason": "fewer_than_three_comparable_seasons",
                "layer_available": False,
                "geojson": None,
                "core_area_ha": None,
            }
        )
        return result
    if not item.geojson or not item.core_area_ha:
        result.update(
            {
                "card_status": CARD_NO_NEW_RISK,
                "reason": "no_recurring_core",
                "layer_available": False,
            }
        )
        return result
    result.update(
        {
            "card_status": CARD_NO_NEW_RISK,
            "reason": "stable_low_zone_layer",
            "layer_available": True,
            "expanding": False,
            "cause_stated": False,
        }
    )
    return result
