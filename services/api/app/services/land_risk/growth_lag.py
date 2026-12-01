"""能力 01：长势掉队。连续两次独立合格观测才升级；无同作物基线不出排名。"""

from __future__ import annotations

from datetime import date, timedelta
from math import isfinite

from app.services.land_risk.constants import (
    ALGORITHM_VERSION,
    SOURCE_S2_CLEAR,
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


def usable_growth_observation(obs: FieldObservation) -> bool:
    """掉队确认只接受有真实覆盖率和有效 NDVI 的晴空原景。"""
    return (
        obs.source_type == SOURCE_S2_CLEAR
        and not obs.is_decloud
        and obs.qualified
        and obs.median is not None
        and isfinite(obs.median)
        and -1 <= obs.median <= 1
        and obs.valid_fraction is not None
        and MIN_VALID_FRACTION <= obs.valid_fraction <= 1
    )


def independent_observations(
    observations: list[FieldObservation],
) -> list[FieldObservation]:
    """同一过境或同一观测日只计一期，优先使用有效覆盖更充分的景。"""
    ranked = sorted(
        (obs for obs in observations if usable_growth_observation(obs)),
        key=lambda obs: (-(obs.valid_fraction or 0), obs.source_id, obs.source_version),
    )
    selected = []
    dates, acquisitions = set(), set()
    for obs in ranked:
        key = obs.acquisition_id or obs.source_id
        if obs.date in dates or key in acquisitions:
            continue
        selected.append(obs)
        dates.add(obs.date)
        acquisitions.add(key)
    return sorted(selected, key=lambda obs: obs.date)


def _in_season_end(obs: FieldObservation, season_end: date | None) -> bool:
    if season_end is None:
        return False
    return obs.date > season_end - timedelta(days=SEASON_END_EXCLUSION_DAYS)


def _intrafield_lag(obs: FieldObservation) -> bool:
    if obs.p10 is None or not -1 <= obs.p10 <= 1 or obs.median is None:
        return False
    return (obs.median - obs.p10) >= INTRAFIELD_P10_LAG


def _same_crop_lag(obs: FieldObservation) -> bool:
    if (
        not obs.reference_same_crop
        or not obs.reference_sample_n
        or obs.reference_sample_n <= 0
        or obs.reference_median is None
    ):
        return False
    if obs.median is None:
        return False
    return (obs.median - obs.reference_median) <= -SAME_CROP_MEDIAN_LAG


def assess_growth_lag(
    observations: list[FieldObservation],
    *,
    season_end: date | None = None,
    allow_peer: bool = True,
) -> dict:
    """评估田内偏低和同作物对照掉队。2 km 环若非同作物，不参与对照判定。"""
    usable = [
        obs
        for obs in independent_observations(observations)
        if not _in_season_end(obs, season_end)
    ]
    has_same_crop_baseline = allow_peer and any(
        o.reference_same_crop and o.reference_sample_n and o.reference_sample_n > 0
        for o in usable
    )
    flags: list[dict] = []
    streak: list[dict] = []
    last_confirmed_streak: list[dict] = []
    for obs in usable:
        intra = _intrafield_lag(obs)
        peer = _same_crop_lag(obs) if has_same_crop_baseline else False
        if intra or peer:
            flag = {
                "date": obs.date.isoformat(),
                "source_id": obs.source_id,
                "source_version": obs.source_version,
                "intrafield": intra,
                "peer_lag": peer,
                "median": obs.median,
                "p10": obs.p10,
                "patch_area_ha": obs.patch_area_ha,
                "patch_label": obs.patch_label,
                "patch_geojson": obs.patch_geojson,
                "reference_same_crop": obs.reference_same_crop,
            }
            flags.append(flag)
            streak.append(flag)
        else:
            # 有效正常观测中断确认链，单次旧异常不能和新异常拼成告警。
            if len(streak) >= CONFIRMATION_OBS:
                last_confirmed_streak = streak
            streak = []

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

    if not usable:
        qualified_any = any(o.qualified for o in observations)
        status = CARD_WAITING_INPUT if not observations else CARD_INSUFFICIENT_DATA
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

    confirmed = len(streak) >= CONFIRMATION_OBS
    candidate = len(streak) == 1
    recovered = not streak and bool(last_confirmed_streak)
    evidence_flags = streak or last_confirmed_streak
    latest = evidence_flags[-1] if evidence_flags else None
    locatable = bool(
        latest and (latest.get("patch_geojson") or latest.get("patch_label"))
    )
    if confirmed and not recovered:
        card = CARD_OBSERVED_ANOMALY
        judgment = JUDGMENT_OBSERVED
        lifecycle = LIFECYCLE_MONITORING
    elif candidate:
        card = CARD_OBSERVED_ANOMALY
        judgment = JUDGMENT_CANDIDATE
        lifecycle = LIFECYCLE_OPEN
    elif recovered:
        card = CARD_RECOVERED
        judgment = JUDGMENT_OBSERVED
        lifecycle = LIFECYCLE_RECOVERED
    else:
        card = CARD_NO_NEW_RISK
        judgment = JUDGMENT_NONE
        lifecycle = LIFECYCLE_OPEN

    return {
        "card_status": card,
        "judgment_status": judgment,
        "lifecycle": lifecycle,
        "flags": flags,
        "confirmed": confirmed,
        "confirmation_flags": evidence_flags,
        "status_observation_date": usable[-1].date.isoformat(),
        "candidate": candidate,
        "locatable": locatable,
        "latest_flag": latest,
        "ranking": ranking,
        "algorithm_version": ALGORITHM_VERSION,
        "usable_count": len(usable),
    }
