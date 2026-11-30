"""组合 20/04/01/02，生成不可变修订文档。页面只读已发布结果。"""

from __future__ import annotations

from dataclasses import dataclass, field
from datetime import date, datetime, timezone
from typing import Any
from uuid import uuid4
from zoneinfo import ZoneInfo

from app.services.land_risk import copy as risk_copy
from app.services.land_risk.constants import (
    ALGORITHM_VERSION,
    ACTION_NONE,
    CAP_BUNDLE,
    CARD_INSUFFICIENT_DATA,
    CARD_WAITING_INPUT,
    JUDGMENT_NONE,
    LIFECYCLE_OPEN,
    RISK_DUAL_SEASON,
    RISK_GROWTH_LAG,
    RISK_PATCH_EXPANSION,
    RISK_SEASON_STATUS,
)
from app.services.land_risk.growth_lag import assess_growth_lag
from app.services.land_risk.patch_replay import assess_patch_replay
from app.services.land_risk.quality import assess_scene, coverage_status
from app.services.land_risk.seasons import attribute_seasons, current_season
from app.services.land_risk.types import (
    FieldObservation,
    OpticalWindow,
    PlantingRecord,
    QualityInput,
    RainWindow,
)

SHANGHAI = ZoneInfo("Asia/Shanghai")


def _now() -> datetime:
    return datetime.now(timezone.utc)


def _as_date(value: datetime | date) -> date:
    if isinstance(value, datetime):
        return value.astimezone(SHANGHAI).date()
    return value


@dataclass
class BundleInput:
    land_id: str
    as_of: datetime
    observations: list[FieldObservation] = field(default_factory=list)
    quality: list[QualityInput] = field(default_factory=list)
    records: list[PlantingRecord] = field(default_factory=list)
    plans: list[PlantingRecord] = field(default_factory=list)
    optical_windows: list[OpticalWindow] = field(default_factory=list)
    rain_windows: list[RainWindow] = field(default_factory=list)
    patch_iou: float | None = None
    common_coverage_fraction: float | None = None
    season_id: str | None = None
    input_version: str = "1"


def _input_signature(payload: BundleInput) -> str:
    parts = [
        payload.land_id,
        payload.input_version,
        payload.as_of.isoformat(),
        str(len(payload.observations)),
        str(len(payload.quality)),
        str(len(payload.records)),
        str(len(payload.plans)),
    ]
    if payload.observations:
        last = payload.observations[-1]
        parts.append(f"{last.source_type}:{last.source_id}:{last.source_version}")
    return "|".join(parts)


def _flag_obs(observations: list[FieldObservation], flag: dict | None):
    if not flag:
        return None
    for obs in observations:
        if obs.date.isoformat() == flag.get("date") and obs.source_id == flag.get(
            "source_id"
        ):
            return obs
    return None


def evaluate_bundle(payload: BundleInput) -> dict[str, Any]:
    """纯计算：返回可落库的已发布修订文档，不读写数据库。"""
    evaluated_at = _now()
    as_of = payload.as_of if payload.as_of.tzinfo else payload.as_of.replace(
        tzinfo=timezone.utc
    )
    as_of_date = _as_date(as_of)
    scenes = [assess_scene(item) for item in payload.quality]
    usable_dates = sorted(
        {
            _as_date(item.observed_at)
            for item in payload.quality
            if item.observed_at and assess_scene(item)["qualified"]
        }
        | {o.date for o in payload.observations if o.qualified and not o.is_decloud}
    )
    last_qualified = usable_dates[-1] if usable_dates else None
    coverage = coverage_status(
        last_qualified, as_of_date, rain_windows=payload.rain_windows
    )
    attribution = attribute_seasons(
        payload.records, payload.plans, payload.optical_windows
    )
    season = current_season(attribution, as_of_date, payload.season_id)
    season_id = (season or {}).get("season_id") or payload.season_id or "unknown"
    season_end = None
    if season and season.get("end_date"):
        season_end = date.fromisoformat(season["end_date"])

    lag = assess_growth_lag(payload.observations, season_end=season_end)
    locatable_flags = [f for f in lag.get("flags") or [] if f.get("patch_area_ha")]
    earlier = later = None
    if len(locatable_flags) >= 2:
        earlier = _flag_obs(payload.observations, locatable_flags[-2])
        later = _flag_obs(payload.observations, locatable_flags[-1])
    replay = assess_patch_replay(
        earlier,
        later,
        iou=payload.patch_iou,
        common_coverage_fraction=payload.common_coverage_fraction,
    )

    headline = risk_copy.compose_headline(
        coverage=coverage, lag=lag, replay=replay, season=attribution
    )
    # 缺测优先于「未发现新风险」：若覆盖状态是等待/不足，且没有已确认实测异常。
    if coverage.get("card_status") in {CARD_INSUFFICIENT_DATA, CARD_WAITING_INPUT}:
        if lag.get("card_status") != "observed_anomaly":
            headline = risk_copy.compose_headline(
                coverage=coverage, lag=None, replay=None, season=attribution
            )

    events = _events_from_results(
        land_id=payload.land_id,
        season_id=season_id,
        lag=lag,
        replay=replay,
        attribution=attribution,
        season=season,
        coverage=coverage,
        headline=headline,
        as_of=as_of,
        available_at=_available_at(payload),
        evaluated_at=evaluated_at,
        input_version=payload.input_version,
    )
    return {
        "land_id": payload.land_id,
        "season_id": season_id,
        "season": season,
        "attribution": attribution,
        "headline": headline,
        "coverage": coverage,
        "growth_lag": lag,
        "patch_replay": replay,
        "evidence_scenes": scenes,
        "events": events,
        "algorithm_version": ALGORITHM_VERSION,
        "input_version": payload.input_version,
        "input_signature": _input_signature(payload),
        "capability": CAP_BUNDLE,
        "observed_at": _latest_observed(payload),
        "available_at": _available_at(payload).isoformat(),
        "evaluated_at": evaluated_at.isoformat(),
        "published_at": evaluated_at.isoformat(),
        "as_of": as_of.isoformat(),
    }


def _available_at(payload: BundleInput) -> datetime:
    times = [payload.as_of]
    for obs in payload.observations:
        if obs.available_at:
            times.append(obs.available_at)
    for item in payload.quality:
        if item.available_at:
            times.append(item.available_at)
    latest = max(times)
    return latest if latest.tzinfo else latest.replace(tzinfo=timezone.utc)


def _latest_observed(payload: BundleInput) -> str | None:
    times = []
    for obs in payload.observations:
        if obs.observed_at:
            times.append(obs.observed_at)
    return max(times).isoformat() if times else None


def _event(
    *,
    land_id: str,
    season_id: str,
    risk_type: str,
    event_key: str,
    lifecycle: str,
    judgment_status: str,
    card_status: str,
    summary: str,
    action_kind: str,
    action_label: str | None,
    observed_at: datetime | None,
    available_at: datetime,
    evaluated_at: datetime,
    as_of: datetime,
    input_version: str,
    evidence: dict[str, Any],
) -> dict[str, Any]:
    revision_id = str(uuid4())
    event_id = str(uuid4())
    return {
        "id": event_id,
        "land_id": land_id,
        "season_id": season_id,
        "risk_type": risk_type,
        "event_key": event_key,
        "lifecycle": lifecycle,
        "revision": {
            "id": revision_id,
            "revision_no": 1,
            "judgment_status": judgment_status,
            "card_status": card_status,
            "summary_text": summary,
            "action_label": action_label,
            "action_kind": action_kind,
            "observed_at": observed_at.isoformat() if observed_at else None,
            "available_at": available_at.isoformat(),
            "evaluated_at": evaluated_at.isoformat(),
            "published_at": evaluated_at.isoformat(),
            "as_of": as_of.isoformat(),
            "algorithm_version": ALGORITHM_VERSION,
            "input_version": input_version,
            "evidence": evidence,
            "published": True,
        },
    }


def _events_from_results(
    *,
    land_id: str,
    season_id: str,
    lag: dict,
    replay: dict,
    attribution: dict,
    season: dict | None,
    coverage: dict,
    headline: dict,
    as_of: datetime,
    available_at: datetime,
    evaluated_at: datetime,
    input_version: str,
) -> list[dict[str, Any]]:
    events: list[dict[str, Any]] = []
    lag_copy = risk_copy.growth_lag_copy(lag)
    events.append(
        _event(
            land_id=land_id,
            season_id=season_id,
            risk_type=RISK_GROWTH_LAG,
            event_key="field",
            lifecycle=lag.get("lifecycle") or LIFECYCLE_OPEN,
            judgment_status=lag.get("judgment_status") or JUDGMENT_NONE,
            card_status=lag["card_status"],
            summary=lag_copy["summary"],
            action_kind=lag_copy["action_kind"],
            action_label=lag_copy["action_label"],
            observed_at=as_of if lag.get("latest_flag") else None,
            available_at=available_at,
            evaluated_at=evaluated_at,
            as_of=as_of,
            input_version=input_version,
            evidence={"growth_lag": lag, "ranking": lag.get("ranking")},
        )
    )
    replay_copy = risk_copy.patch_replay_copy(replay)
    events.append(
        _event(
            land_id=land_id,
            season_id=season_id,
            risk_type=RISK_PATCH_EXPANSION,
            event_key="field",
            lifecycle=LIFECYCLE_OPEN,
            judgment_status=replay.get("judgment_status") or JUDGMENT_NONE,
            card_status=replay["card_status"],
            summary=replay_copy["summary"],
            action_kind=replay_copy["action_kind"],
            action_label=replay_copy["action_label"],
            observed_at=as_of if replay.get("later_date") else None,
            available_at=available_at,
            evaluated_at=evaluated_at,
            as_of=as_of,
            input_version=input_version,
            evidence={"patch_replay": replay},
        )
    )
    season_copy = risk_copy.season_copy(attribution, season)
    events.append(
        _event(
            land_id=land_id,
            season_id=season_id,
            risk_type=RISK_DUAL_SEASON,
            event_key="rotation",
            lifecycle=LIFECYCLE_OPEN,
            judgment_status=JUDGMENT_NONE,
            card_status=headline["card_status"]
            if attribution.get("unconfirmed_dual")
            else "no_new_risk",
            summary=season_copy["summary"],
            action_kind=season_copy["action_kind"],
            action_label=season_copy["action_label"],
            observed_at=None,
            available_at=available_at,
            evaluated_at=evaluated_at,
            as_of=as_of,
            input_version=input_version,
            evidence={"attribution": attribution, "current": season},
        )
    )
    if coverage.get("card_status") in {CARD_INSUFFICIENT_DATA, CARD_WAITING_INPUT}:
        cov_copy = risk_copy.coverage_copy(coverage)
        events.append(
            _event(
                land_id=land_id,
                season_id=season_id,
                risk_type=RISK_SEASON_STATUS,
                event_key="coverage",
                lifecycle=LIFECYCLE_OPEN,
                judgment_status=JUDGMENT_NONE,
                card_status=coverage["card_status"],
                summary=cov_copy["summary"],
                action_kind=ACTION_NONE,
                action_label=None,
                observed_at=None,
                available_at=available_at,
                evaluated_at=evaluated_at,
                as_of=as_of,
                input_version=input_version,
                evidence={"coverage": coverage},
            )
        )
    return events
