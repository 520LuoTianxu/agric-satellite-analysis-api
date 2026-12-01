"""组合 20/04/01/02，生成不可变修订文档。页面只读已发布结果。"""

from __future__ import annotations

from dataclasses import asdict, dataclass, field, replace
from datetime import date, datetime, timedelta, timezone
from hashlib import sha256
import json
from typing import Any
from uuid import uuid4
from zoneinfo import ZoneInfo

from app.services.land_risk import copy as risk_copy
from app.services.land_risk.constants import (
    ALGORITHM_VERSION,
    CARD_NO_NEW_RISK,
    CARD_OBSERVED_ANOMALY,
    SOURCE_S2_DECLOUD,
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
from app.services.land_risk.growth_lag import (
    assess_growth_lag,
    usable_growth_observation,
)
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
    # 所有输入内容都参与去重，避免同一版本号下的新斑块、作季或质量被忽略。
    values = asdict(payload)
    for key in (
        "observations",
        "quality",
        "records",
        "plans",
        "optical_windows",
        "rain_windows",
    ):
        values[key] = sorted(
            values[key],
            key=lambda value: json.dumps(value, sort_keys=True, default=str),
        )
    encoded = json.dumps(values, sort_keys=True, default=str, ensure_ascii=False)
    return sha256(encoded.encode("utf-8")).hexdigest()


def _utc(time: datetime) -> datetime:
    return (
        time.astimezone(timezone.utc)
        if time.tzinfo
        else time.replace(tzinfo=timezone.utc)
    )


def _available(time: datetime | None, as_of: datetime) -> bool:
    return time is None or _utc(time) <= as_of


def _season_interval(
    attribution: dict, season: dict | None, as_of: date
) -> tuple[date, date]:
    windows = attribution["windows"]
    end = as_of
    if season:
        start = date.fromisoformat(season["start_date"])
        if season.get("end_date"):
            end = min(end, date.fromisoformat(season["end_date"]))
        for window in windows:
            next_start = date.fromisoformat(window["start_date"])
            if next_start > start:
                end = min(end, next_start - timedelta(days=1))
                break
        return start, end
    # 换茬空档的地块级证据从上一季收割后开始，不能把前茬异常延续成新报。
    previous_ends = [
        date.fromisoformat(item["end_date"])
        for item in windows
        if item.get("end_date") and item["end_date"] < as_of.isoformat()
    ]
    return max(previous_ends) + timedelta(days=1) if previous_ends else date.min, end


def _flag_obs(observations: list[FieldObservation], flag: dict | None):
    if not flag:
        return None
    for obs in observations:
        if (
            obs.date.isoformat() == flag["date"]
            and obs.source_id == flag["source_id"]
            and obs.source_version == flag["source_version"]
            and usable_growth_observation(obs)
        ):
            return obs
    return None


def evaluate_bundle(payload: BundleInput) -> dict[str, Any]:
    """纯计算：返回可落库的已发布修订文档，不读写数据库。"""
    evaluated_at = _now()
    as_of = _utc(payload.as_of)
    as_of_date = _as_date(as_of)
    attribution = attribute_seasons(
        payload.records,
        payload.plans,
        [win for win in payload.optical_windows if win.end <= as_of_date],
    )
    season = current_season(attribution, as_of_date, payload.season_id)
    season_id = (season or {}).get("season_id") or "unknown"
    start, cutoff = _season_interval(attribution, season, as_of_date)
    # 锁定评估截面及作季后再计数，重放历史时不能引用尚未到达的场景。
    quality = [
        item
        for item in payload.quality
        if _available(item.available_at, as_of)
        and _available(item.observed_at, as_of)
        and (
            (
                item.observed_at is not None
                and start <= _as_date(item.observed_at) <= cutoff
            )
            or (item.observed_at is None and season is None)
        )
    ]
    scenes = [assess_scene(item) for item in quality]
    reported_keys = {
        (item.source_type, item.source_id, item.source_version)
        for item in payload.quality
    }
    scene_quality = {
        (item.source_type, item.source_id, item.source_version): scene
        for item, scene in zip(quality, scenes)
    }
    observations = []
    for obs in payload.observations:
        if (
            not start <= obs.date <= cutoff
            or not _available(obs.observed_at, as_of)
            or not _available(obs.available_at, as_of)
        ):
            continue
        key = (obs.source_type, obs.source_id, obs.source_version)
        scene = scene_quality.get(key)
        if key in reported_keys and scene is None:
            # 影像质量随产品晚到时，不能跳过质检回填历史结论。
            continue
        observations.append(
            replace(
                obs,
                qualified=obs.qualified and (scene is None or scene["qualified"]),
                valid_fraction=scene["valid_fraction"]
                if scene is not None
                else obs.valid_fraction,
                is_decloud=obs.is_decloud or obs.source_type == SOURCE_S2_DECLOUD,
            )
        )
    rains = [rain for rain in payload.rain_windows if start <= rain.end <= cutoff]
    usable_days = {
        _as_date(item.observed_at)
        for item, scene in zip(quality, scenes)
        if item.observed_at and scene["qualified"]
    } | {obs.date for obs in observations if usable_growth_observation(obs)}
    coverage = coverage_status(
        max(usable_days, default=None), cutoff, rain_windows=rains
    )
    season_end = (
        date.fromisoformat(season["end_date"])
        if season and season.get("end_date")
        else None
    )
    lag = assess_growth_lag(
        observations,
        season_end=season_end,
        allow_peer=bool(season and season["crop_confirmed"]),
    )
    if coverage["card_status"] is None and not lag["usable_count"]:
        coverage.update(
            card_status=CARD_INSUFFICIENT_DATA, reason="no_usable_growth_observations"
        )
    if coverage["card_status"] in (
        CARD_INSUFFICIENT_DATA,
        CARD_WAITING_INPUT,
    ) and lag.get("candidate"):
        # 过时的单期候选留在历史证据，缺测时首屏展示等待复核。
        lag = {**lag, "card_status": coverage["card_status"]}

    locatable_flags = [
        flag for flag in lag.get("confirmation_flags", []) if flag.get("patch_area_ha")
    ]
    earlier = later = None
    if len(locatable_flags) >= 2:
        earlier = _flag_obs(observations, locatable_flags[-2])
        later = _flag_obs(observations, locatable_flags[-1])
    replay = assess_patch_replay(
        earlier,
        later,
        iou=payload.patch_iou,
        common_coverage_fraction=payload.common_coverage_fraction,
    )
    usable_latest = next(
        (
            obs
            for obs in observations
            if obs.date.isoformat() == lag.get("status_observation_date")
            and usable_growth_observation(obs)
        ),
        None,
    )
    latest_flag = _flag_obs(observations, lag.get("latest_flag"))
    lag_observed = _observed_time(
        latest_flag if lag["card_status"] == CARD_OBSERVED_ANOMALY else usable_latest
    )
    replay_observed = _observed_time(later)
    available_at = max(
        (
            _utc(item.available_at)
            for item in [*observations, *quality]
            if item.available_at
        ),
        default=as_of,
    )
    snapshot_input = replace(
        payload,
        as_of=as_of,
        observations=observations,
        quality=quality,
        rain_windows=rains,
        optical_windows=[
            win for win in payload.optical_windows if win.end <= as_of_date
        ],
    )
    headline = risk_copy.compose_headline(
        coverage=coverage, lag=lag, replay=replay, season=attribution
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
        scenes=scenes,
        as_of=as_of,
        available_at=available_at,
        lag_observed=lag_observed,
        replay_observed=replay_observed,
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
        "input_signature": _input_signature(snapshot_input),
        "capability": CAP_BUNDLE,
        "observed_at": lag_observed.isoformat() if lag_observed else None,
        "available_at": available_at.isoformat(),
        "evaluated_at": evaluated_at.isoformat(),
        "published_at": evaluated_at.isoformat(),
        "as_of": as_of.isoformat(),
    }


def _observed_time(obs: FieldObservation | None) -> datetime | None:
    # 旧产品可能只有图像日期。用本地日期的零点保留日期粒度，避免变成评估日。
    if obs is None:
        return None
    return (
        _utc(obs.observed_at)
        if obs.observed_at
        else datetime(obs.date.year, obs.date.month, obs.date.day, tzinfo=SHANGHAI)
    )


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
    scenes: list[dict],
    as_of: datetime,
    available_at: datetime,
    lag_observed: datetime | None,
    replay_observed: datetime | None,
    evaluated_at: datetime,
    input_version: str,
) -> list[dict[str, Any]]:
    events: list[dict[str, Any]] = []
    lag_copy = risk_copy.growth_lag_copy(lag)
    lag_sources = {flag["source_id"] for flag in lag.get("confirmation_flags", [])}
    replay_sources = {replay.get("earlier_source_id"), replay.get("later_source_id")}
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
            observed_at=lag_observed,
            available_at=available_at,
            evaluated_at=evaluated_at,
            as_of=as_of,
            input_version=input_version,
            evidence={
                "growth_lag": lag,
                "ranking": lag.get("ranking"),
                "scenes": [
                    scene for scene in scenes if scene["source_id"] in lag_sources
                ],
            },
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
            observed_at=replay_observed,
            available_at=available_at,
            evaluated_at=evaluated_at,
            as_of=as_of,
            input_version=input_version,
            evidence={
                "patch_replay": replay,
                "scenes": [
                    scene for scene in scenes if scene["source_id"] in replay_sources
                ],
            },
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
            card_status=CARD_NO_NEW_RISK,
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
    # 首屏使用发布时已经决策的状态，覆盖恢复也要发布修订以结束旧的等待状态。
    events.append(
        _event(
            land_id=land_id,
            season_id=season_id,
            risk_type=RISK_SEASON_STATUS,
            event_key="coverage",
            lifecycle=LIFECYCLE_OPEN,
            judgment_status=lag.get("judgment_status") or JUDGMENT_NONE,
            card_status=headline["card_status"],
            summary=headline["summary"],
            action_kind=headline["action_kind"],
            action_label=headline.get("action_label"),
            observed_at=replay_observed
            if headline["action_kind"] == "compare_patches"
            else lag_observed,
            available_at=available_at,
            evaluated_at=evaluated_at,
            as_of=as_of,
            input_version=input_version,
            evidence={
                "coverage": coverage,
                "headline": headline,
                "growth_lag": lag,
                "patch_replay": replay,
                "attribution": attribution,
                "scenes": scenes,
            },
        )
    )
    return events
