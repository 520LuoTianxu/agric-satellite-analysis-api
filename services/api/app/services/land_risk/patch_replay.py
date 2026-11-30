"""能力 02：异常扩张回放。两期共同覆盖不足时明确无法回放，不虚构扩张。"""

from __future__ import annotations

from app.services.land_risk.constants import (
    ALGORITHM_VERSION,
    CARD_INSUFFICIENT_DATA,
    CARD_NO_NEW_RISK,
    CARD_OBSERVED_ANOMALY,
    JUDGMENT_NONE,
    JUDGMENT_OBSERVED,
    MATCH_IOU,
    MIN_COMMON_COVERAGE,
    STABLE_AREA_CHANGE_FRAC,
    STABLE_IOU,
)
from app.services.land_risk.types import FieldObservation


def _area(obs: FieldObservation) -> float | None:
    return obs.patch_area_ha


def assess_patch_replay(
    earlier: FieldObservation | None,
    later: FieldObservation | None,
    *,
    iou: float | None = None,
    common_coverage_fraction: float | None = None,
) -> dict:
    """比较两期可定位斑块。稳定条带不得说成正在扩张的灾斑。"""
    if earlier is None or later is None:
        return {
            "card_status": CARD_INSUFFICIENT_DATA,
            "judgment_status": JUDGMENT_NONE,
            "replay_ok": False,
            "reason": "need_two_dates",
            "expanding": False,
            "stable": False,
            "algorithm_version": ALGORITHM_VERSION,
        }
    coverage = common_coverage_fraction
    if coverage is None:
        coverage = later.common_coverage_fraction
    if coverage is None:
        coverage = earlier.common_coverage_fraction
    if coverage is None or coverage < MIN_COMMON_COVERAGE:
        return {
            "card_status": CARD_INSUFFICIENT_DATA,
            "judgment_status": JUDGMENT_NONE,
            "replay_ok": False,
            "reason": "insufficient_common_coverage",
            "expanding": False,
            "stable": False,
            "common_coverage_fraction": coverage,
            "earlier_date": earlier.date.isoformat(),
            "later_date": later.date.isoformat(),
            "algorithm_version": ALGORITHM_VERSION,
        }
    a0, a1 = _area(earlier), _area(later)
    if a0 is None or a1 is None or a0 <= 0:
        return {
            "card_status": CARD_INSUFFICIENT_DATA,
            "judgment_status": JUDGMENT_NONE,
            "replay_ok": False,
            "reason": "missing_patch_area",
            "expanding": False,
            "stable": False,
            "common_coverage_fraction": coverage,
            "earlier_date": earlier.date.isoformat(),
            "later_date": later.date.isoformat(),
            "algorithm_version": ALGORITHM_VERSION,
        }
    area_change_frac = (a1 - a0) / a0
    matched = iou is not None and iou >= MATCH_IOU
    stable = bool(
        matched and iou is not None and iou >= STABLE_IOU
        and abs(area_change_frac) <= STABLE_AREA_CHANGE_FRAC
    )
    expanding = bool(
        matched and area_change_frac > STABLE_AREA_CHANGE_FRAC
    )
    if not matched:
        return {
            "card_status": CARD_INSUFFICIENT_DATA,
            "judgment_status": JUDGMENT_NONE,
            "replay_ok": False,
            "reason": "patches_not_matched",
            "expanding": False,
            "stable": False,
            "iou": iou,
            "area_change_frac": area_change_frac,
            "earlier_area_ha": a0,
            "later_area_ha": a1,
            "earlier_date": earlier.date.isoformat(),
            "later_date": later.date.isoformat(),
            "common_coverage_fraction": coverage,
            "algorithm_version": ALGORITHM_VERSION,
        }
    return {
        "card_status": CARD_OBSERVED_ANOMALY if expanding else CARD_NO_NEW_RISK,
        "judgment_status": JUDGMENT_OBSERVED if matched else JUDGMENT_NONE,
        "replay_ok": True,
        "reason": "expanding" if expanding else ("stable" if stable else "matched"),
        "expanding": expanding,
        "stable": stable,
        "iou": iou,
        "area_change_frac": area_change_frac,
        "earlier_area_ha": a0,
        "later_area_ha": a1,
        "earlier_date": earlier.date.isoformat(),
        "later_date": later.date.isoformat(),
        "earlier_source_id": earlier.source_id,
        "later_source_id": later.source_id,
        "earlier_label": earlier.patch_label,
        "later_label": later.patch_label,
        "earlier_geojson": earlier.patch_geojson,
        "later_geojson": later.patch_geojson,
        "common_coverage_fraction": coverage,
        "algorithm_version": ALGORITHM_VERSION,
        "cause_stated": False,
    }
