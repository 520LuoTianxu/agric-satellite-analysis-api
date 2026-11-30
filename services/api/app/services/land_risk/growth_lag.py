"""能力 01：长势掉队。连续两次独立合格观测才升级；无同作物基线不出排名。"""

from __future__ import annotations

from datetime import date, timedelta

from app.services.land_risk.constants import (
    ALGORITHM_VERSION,
    CARD_INSUFFICIENT_DATA,
    CARD_NO_NEW_RISK,
    CARD_OBSERVED_ANOMALY,
    CARD_WAITING_INPUT,
    CONFIRMATION_OBS,
    INTRAFIELD_P10_LAG,
    JUDGMENT_CANDIDATE,
    JUDGMENT_NONE,
    JUDGMENT_OBSERVED,
    LIFECYCLE_MONITORING,
    LIFECYCLE_OPEN,
    LIFECYCLE_RECOVERED,
    MIN_VALID_FRACTION,
    SAME_CROP_MEDIAN_LAG,
    SEASON_END_EXCLUSION_DAYS,
    CARD_RECOVERED,
)
from app.services.land_risk.types import FieldObservation


def _usable(obs: FieldObservation) -> bool:
    if not obs.qualified or obs.is_decloud:
        return False
    if obs.median is None:
        return False
    if obs.valid_fraction is not None and obs.valid_fraction < MIN_VALID_FRACTION:
        return False
    return True


def _in_season_end(obs: FieldObservation, season_end: date | None) -> bool:
    if season_end is None:
        return False
    return obs.date > season_end - timedelta(days=SEASON_END_EXCLUSION_DAYS)


def _intrafield_lag(obs: FieldObservation) -> bool:
    if obs.p10 is None or obs.median is None:
        return False
    return (obs.median - obs.p10) >= INTRAFIELD_P10_LAG


def _same_crop_lag(obs: FieldObservation) -> bool:
    if not obs.reference_same_crop or obs.reference_median is None:
        return False
    if obs.median is None:
        return False
    return (obs.median - obs.reference_median) <= -SAME_CROP_MEDIAN_LAG


def assess_growth_lag(
    observations: list[FieldObservation],
    *,
    season_end: date | None = None,
) -> dict:
    """评估田内偏低和同作物对照掉队。2 km 环若非同作物，不参与对照判定。"""
    usable = sorted((o for o in observations if _usable(o)), key=lambda o: o.date)
    has_same_crop_baseline = any(
        o.reference_same_crop and o.reference_sample_n and o.reference_sample_n > 0
        for o in usable
    )
    flags: list[dict] = []
    for obs in usable:
        if _in_season_end(obs, season_end):
            continue
        intra = _intrafield_lag(obs)
        peer = _same_crop_lag(obs) if has_same_crop_baseline else False
        if intra or peer:
            flags.append(
                {
                    "date": obs.date.isoformat(),
                    "source_id": obs.source_id,
                    "intrafield": intra,
                    "peer_lag": peer,
                    "median": obs.median,
                    "p10": obs.p10,
                    "patch_area_ha": obs.patch_area_ha,
                    "patch_label": obs.patch_label,
                    "patch_geojson": obs.patch_geojson,
                    "reference_same_crop": obs.reference_same_crop,
                }
            )

    ranking = None
    if has_same_crop_baseline:
        ranking = {
            "available": True,
            "latest_sample_n": next(
                (
                    o.reference_sample_n
                    for o in reversed(usable)
                    if o.reference_same_crop
                ),
                None,
            ),
        }
    else:
        ranking = {
            "available": False,
            "reason": "no_same_crop_baseline",
        }

    locatable = [f for f in flags if f.get("patch_area_ha") or f.get("patch_geojson")]
    if not usable:
        qualified_any = any(o.qualified for o in observations)
        status = (
            CARD_WAITING_INPUT if not observations else CARD_INSUFFICIENT_DATA
        )
        if observations and not qualified_any:
            status = CARD_INSUFFICIENT_DATA
        return {
            "card_status": status,
            "judgment_status": JUDGMENT_NONE,
            "lifecycle": LIFECYCLE_OPEN,
            "flags": [],
            "confirmed": False,
            "ranking": ranking,
            "algorithm_version": ALGORITHM_VERSION,
            "usable_count": 0,
        }

    confirmed = len(flags) >= CONFIRMATION_OBS
    candidate = len(flags) == 1
    recovered = bool(flags) and not (
        _intrafield_lag(usable[-1])
        or (has_same_crop_baseline and _same_crop_lag(usable[-1]))
    )
    if confirmed and not recovered:
        card = CARD_OBSERVED_ANOMALY
        judgment = JUDGMENT_OBSERVED
        lifecycle = LIFECYCLE_MONITORING
    elif candidate:
        card = CARD_OBSERVED_ANOMALY
        judgment = JUDGMENT_CANDIDATE
        lifecycle = LIFECYCLE_OPEN
    elif recovered and len(flags) >= CONFIRMATION_OBS:
        card = CARD_RECOVERED
        judgment = JUDGMENT_OBSERVED
        lifecycle = LIFECYCLE_RECOVERED
    else:
        card = CARD_NO_NEW_RISK
        judgment = JUDGMENT_NONE
        lifecycle = LIFECYCLE_OPEN

    latest = flags[-1] if flags else None
    return {
        "card_status": card,
        "judgment_status": judgment,
        "lifecycle": lifecycle,
        "flags": flags,
        "confirmed": confirmed and not recovered,
        "candidate": candidate,
        "locatable": bool(locatable),
        "latest_flag": latest,
        "ranking": ranking,
        "algorithm_version": ALGORITHM_VERSION,
        "usable_count": len(usable),
    }
