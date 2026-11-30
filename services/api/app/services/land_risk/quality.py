"""能力 20：影像证据卡。质量问题是证据，不单独作为业务告警。"""

from __future__ import annotations

from datetime import date

from app.services.land_risk.constants import (
    ALGORITHM_VERSION,
    CARD_INSUFFICIENT_DATA,
    CARD_WAITING_INPUT,
    OPTICAL_GAP_AFTER_RAIN_DAYS,
    QUALIFIED_COVERAGE,
    SOURCE_S2_CLEAR,
    SOURCE_S2_DECLOUD,
)
from app.services.land_risk.types import QualityInput, RainWindow


def assess_scene(item: QualityInput) -> dict:
    """评估单景质量，供 01/02/04 作为准入依据。"""
    valid = item.valid_fraction
    cloud = item.cloud_fraction
    qualified = False
    reasons: list[str] = []
    if valid is None:
        reasons.append("missing_coverage")
    elif valid < QUALIFIED_COVERAGE:
        reasons.append("low_coverage")
    if cloud is not None and cloud > (1.0 - QUALIFIED_COVERAGE):
        reasons.append("cloud")
    if item.is_decloud or item.source_type == SOURCE_S2_DECLOUD:
        reasons.append("decloud")
        # 去云单景可作候选证据，不能单独作为正式确认。
        formal = False
    else:
        formal = item.source_type == SOURCE_S2_CLEAR and not reasons
    if valid is not None and valid >= QUALIFIED_COVERAGE and not item.is_decloud:
        if item.source_type == SOURCE_S2_CLEAR and "cloud" not in reasons:
            qualified = True
            formal = True
    return {
        "source_id": item.source_id,
        "source_type": item.source_type,
        "source_version": item.source_version,
        "observed_at": item.observed_at.isoformat() if item.observed_at else None,
        "available_at": item.available_at.isoformat() if item.available_at else None,
        "qualified": qualified,
        "formal_ok": formal,
        "is_decloud": bool(item.is_decloud or item.source_type == SOURCE_S2_DECLOUD),
        "gap_days": item.gap_days,
        "valid_fraction": valid,
        "cloud_fraction": cloud,
        "mixed_pixel_fraction": item.mixed_pixel_fraction,
        "reasons": reasons,
        "algorithm_version": ALGORITHM_VERSION,
        "is_business_alert": False,
    }


def coverage_status(
    last_qualified_date: date | None,
    as_of_date: date,
    *,
    rain_windows: list[RainWindow] | None = None,
    waiting_for: str | None = None,
) -> dict:
    """把缺测写成等待或资料不足，绝不能写成无风险。"""
    rain_windows = rain_windows or []
    gap = None
    if last_qualified_date is not None:
        gap = (as_of_date - last_qualified_date).days
    blocking_rain = None
    for rain in rain_windows:
        after = (as_of_date - rain.end).days
        if after < 0:
            continue
        if last_qualified_date is None or last_qualified_date < rain.end:
            if after >= OPTICAL_GAP_AFTER_RAIN_DAYS:
                blocking_rain = rain
                break
    if blocking_rain is not None:
        return {
            "card_status": CARD_INSUFFICIENT_DATA,
            "reason": "optical_gap_after_rain",
            "last_qualified_date": last_qualified_date.isoformat()
            if last_qualified_date
            else None,
            "gap_days": gap,
            "rain_end": blocking_rain.end.isoformat(),
            "waiting_for": waiting_for or "clear_s2",
        }
    if last_qualified_date is None or (gap is not None and gap >= OPTICAL_GAP_AFTER_RAIN_DAYS):
        return {
            "card_status": CARD_WAITING_INPUT,
            "reason": "waiting_for_imagery" if last_qualified_date else "no_qualified_obs",
            "last_qualified_date": last_qualified_date.isoformat()
            if last_qualified_date
            else None,
            "gap_days": gap,
            "waiting_for": waiting_for or "clear_s2",
        }
    return {
        "card_status": None,
        "reason": None,
        "last_qualified_date": last_qualified_date.isoformat(),
        "gap_days": gap,
        "waiting_for": None,
    }
