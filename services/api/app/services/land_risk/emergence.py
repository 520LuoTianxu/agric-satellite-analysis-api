"""能力 05：出苗后缺绿斑。整田未见绿不得称缺苗，无播种日不编缺苗面积。"""

from __future__ import annotations

from app.services.land_risk.constants import (
    ALGORITHM_VERSION,
    CARD_INSUFFICIENT_DATA,
    CARD_NO_NEW_RISK,
    CARD_OBSERVED_ANOMALY,
    CARD_WAITING_INPUT,
    CONFIRMATION_OBS,
    EMERGENCE_WINDOW_END_DAYS,
    EMERGENCE_WINDOW_START_DAYS,
    FIELD_GREENED_SAVI,
    JUDGMENT_CANDIDATE,
    JUDGMENT_NONE,
    JUDGMENT_OBSERVED,
    LIFECYCLE_MONITORING,
    LIFECYCLE_OPEN,
)
from app.services.land_risk.types import EmergenceInput


def assess_emergence(item: EmergenceInput | None) -> dict:
    base = {
        "capability": "ev05",
        "algorithm_version": ALGORITHM_VERSION,
        "alert_eligible": False,
        "emergence_rate": None,
        "called_missing_seedlings": False,
        "invented_area": False,
        "judgment_status": JUDGMENT_NONE,
        "lifecycle": LIFECYCLE_OPEN,
    }
    if item is None:
        return {
            **base,
            "card_status": CARD_WAITING_INPUT,
            "reason": "waiting_for_sowing_or_window",
        }
    window_estimated = bool(item.window_estimated or item.sow_date is None)
    result = {
        **base,
        "sow_date": item.sow_date.isoformat() if item.sow_date else None,
        "window_start": item.window_start.isoformat() if item.window_start else None,
        "window_end": item.window_end.isoformat() if item.window_end else None,
        "window_estimated": window_estimated,
        "field_greened": bool(item.field_greened),
        "field_median": item.field_median,
        "index_name": item.index_name,
        "patch_area_ha": item.patch_area_ha if item.field_greened else None,
        "patch_geojson": item.patch_geojson if item.field_greened else None,
        "patch_label": item.patch_label,
        "persistent": bool(item.persistent),
        "obs_count": item.obs_count,
        "date": item.date.isoformat() if item.date else None,
        "estimated_window_days": [EMERGENCE_WINDOW_START_DAYS, EMERGENCE_WINDOW_END_DAYS]
        if window_estimated
        else None,
    }
    if item.sow_date is None and item.window_start is None:
        result.update(
            {
                "card_status": CARD_WAITING_INPUT,
                "reason": "waiting_for_sowing_record",
                "patch_area_ha": None,
                "patch_geojson": None,
            }
        )
        return result
    greened = item.field_greened
    if item.field_median is not None and item.field_median < FIELD_GREENED_SAVI:
        greened = False
        result["field_greened"] = False
    if not greened:
        result.update(
            {
                "card_status": CARD_NO_NEW_RISK,
                "reason": "field_not_generally_greened",
                "called_missing_seedlings": False,
                "patch_area_ha": None,
                "patch_geojson": None,
                "scout_clue": bool(item.patch_area_ha),
            }
        )
        return result
    if not item.patch_area_ha:
        result.update(
            {
                "card_status": CARD_NO_NEW_RISK,
                "reason": "no_low_green_patch",
            }
        )
        return result
    confirmed = item.persistent and item.obs_count >= CONFIRMATION_OBS
    result.update(
        {
            "card_status": CARD_OBSERVED_ANOMALY,
            "reason": "low_green_patch_scout_clue",
            "called_missing_seedlings": False,
            "judgment_status": JUDGMENT_OBSERVED if confirmed else JUDGMENT_CANDIDATE,
            "lifecycle": LIFECYCLE_MONITORING if confirmed else LIFECYCLE_OPEN,
            "alert_eligible": confirmed,
            "scout_clue": True,
        }
    )
    return result
