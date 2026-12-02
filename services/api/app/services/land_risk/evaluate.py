"""组合 20/04/01/02，生成不可变修订文档。页面只读已发布结果。"""

from __future__ import annotations

from dataclasses import asdict, dataclass, field, replace
from datetime import date, datetime, time, timedelta, timezone
from hashlib import sha256
import json
from typing import Any
from uuid import uuid4
from zoneinfo import ZoneInfo

from agric_satellite_analysis_common.land_risk_stored import common_coverage_and_iou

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
    RISK_CANOPY_MOISTURE,
    RISK_DUAL_SEASON,
    RISK_EMERGENCE_GAP,
    RISK_GREENUP,
    RISK_GROWTH_LAG,
    RISK_LODGING,
    RISK_PATCH_EXPANSION,
    RISK_PONDING,
    RISK_SEASON_STATUS,
    RISK_STABLE_LOW,
)
from app.services.land_risk.crop_context import build_crop_context
from app.services.land_risk.emergence import assess_emergence
from app.services.land_risk.fingerprint import assess_fingerprint
from app.services.land_risk.greenup import assess_greenup
from app.services.land_risk.growth_lag import (
    assess_growth_lag,
    usable_growth_observation,
)
from app.services.land_risk.lodging import assess_lodging
from app.services.land_risk.moisture import assess_moisture
from app.services.land_risk.patch_replay import assess_patch_replay
from app.services.land_risk.ponding import assess_ponding
from app.services.land_risk.quality import assess_scene, coverage_status
from app.services.land_risk.seasons import attribute_seasons, current_season
from app.services.land_risk.types import (
    EmergenceInput,
    FieldObservation,
    FingerprintInput,
    GreenupInput,
    MoistureInput,
    OpticalWindow,
    PlantingRecord,
    PondingInput,
    QualityInput,
    RainWindow,
    WindEventInput,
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
    greenup: GreenupInput | None = None
    emergence: EmergenceInput | None = None
    fingerprint: FingerprintInput | None = None
    ponding: PondingInput | None = None
    ponding_events: list[PondingInput] = field(default_factory=list)
    moisture: MoistureInput | None = None
    wind_events: list[WindEventInput] = field(default_factory=list)
    availability_cutoff: datetime | None = None
    observation_start: date | None = None


def _input_signature(payload: BundleInput) -> str:
    # 所有输入内容都参与去重，避免同一版本号下的新斑块、作季或质量被忽略。
    observations = [
        replace(obs, stored_patch_mask=None) if obs.stored_patch_mask else obs
        for obs in payload.observations
    ]
    values = asdict(replace(payload, observations=observations))
    for obs in values["observations"]:
        obs.pop("stored_patch_mask", None)
    # 同一批产品在不同执行时刻重跑，仍使用相同的评估输入签名。
    values.pop("availability_cutoff", None)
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
    known_at = _utc(payload.availability_cutoff) if payload.availability_cutoff else as_of
    as_of_date = _as_date(as_of)
    attribution = attribute_seasons(
        payload.records,
        payload.plans,
        [win for win in payload.optical_windows if win.start <= as_of_date],
    )
    season = current_season(attribution, as_of_date, payload.season_id)
    if (
        payload.season_id
        and payload.season_id != "unknown"
        and (season is None or season.get("season_id") != payload.season_id)
    ):
        # 调用方已指定要发布的季（按季回放），不能因为切片窗丢失就改写成 unknown。
        start = payload.observation_start or as_of_date
        season = {
            "season_id": payload.season_id,
            "start_date": start.isoformat(),
            "end_date": as_of_date.isoformat(),
            "crop_label": None,
            "crop_confirmed": False,
            "attribution_source": "optical",
            "confidence": None,
            "note": None,
            "extras": {},
        }
        held = list(attribution.get("windows") or [])
        if not any(item.get("season_id") == payload.season_id for item in held):
            attribution = {**attribution, "windows": held + [season]}
    season_id = (season or {}).get("season_id") or "unknown"
    start, cutoff = _season_interval(attribution, season, as_of_date)
    if payload.observation_start is not None:
        start = max(start, payload.observation_start)
    # 锁定评估截面及作季后再计数，重放历史时不能引用尚未到达的场景。
    quality = [
        item
        for item in payload.quality
        if _available(item.available_at, known_at)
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
            or not _available(obs.available_at, known_at)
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
    pair_coverage, iou = payload.common_coverage_fraction, payload.patch_iou
    if earlier and later and earlier.stored_patch_mask and later.stored_patch_mask:
        pair_coverage, iou = common_coverage_and_iou(earlier.stored_patch_mask, later.stored_patch_mask)
    elif (earlier and earlier.stored_patch_mask) or (later and later.stored_patch_mask):
        # 混用报送和入库斑块时，不能把未绑定的重合度套给另一组影像。
        pair_coverage, iou = None, None
    replay = assess_patch_replay(
        earlier,
        later,
        iou=iou,
        common_coverage_fraction=pair_coverage,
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
        patch_iou=iou,
        common_coverage_fraction=pair_coverage,
        optical_windows=[
            win for win in payload.optical_windows if win.start <= as_of_date
        ],
    )

    # 二期观测也必须属于所选作季，并且在历史截面已入库；雨前、风前基线由各规则核对。
    phase2_moments: dict[int, tuple[datetime | None, datetime]] = {}

    def with_moment(result, item, date_key="date"):
        evidence_date = result.get(date_key)
        observed = (
            datetime.combine(date.fromisoformat(evidence_date), time.min, SHANGHAI)
            if evidence_date else None
        )
        phase2_moments[id(result)] = (observed, _utc(item.available_at) if item.available_at else as_of)
        return result

    plan_docs = [
        {
            "crop": rec.crop,
            "crop_label": rec.crop,
            "sow_date": rec.sow_date.isoformat() if rec.sow_date else None,
            "harvest_date": rec.harvest_date.isoformat() if rec.harvest_date else None,
            "season_id": rec.season_id,
            "source": rec.source,
        }
        for rec in payload.plans
    ]
    crop_bundle = build_crop_context(
        season=season, attribution=attribution, plans=plan_docs, as_of=as_of_date
    )
    crop_context = crop_bundle["crop"]
    phenology = crop_bundle["phenology"]

    greenup = None
    item = payload.greenup
    if (item and season and crop_context.get("crop_family") == "winter_wheat"
            and (not item.season_id or item.season_id == season_id)
            and _available(item.available_at, known_at)):
        if item.midpoint_date and not start <= item.midpoint_date <= cutoff:
            item = replace(item, midpoint_date=None)
        item = replace(
            item,
            zone_midpoints=tuple(z for z in item.zone_midpoints if
                                 z.midpoint_date and start <= z.midpoint_date <= cutoff),
            winter_platform_date=item.winter_platform_date
            if item.winter_platform_date and start <= item.winter_platform_date <= cutoff else None,
        )
        greenup = with_moment(assess_greenup(item), item, "midpoint_date")
    emergence = None
    item = payload.emergence
    if (item and season and _available(item.available_at, known_at)
            and (item.sow_date is None or start <= item.sow_date <= cutoff)
            and (item.date is None or start <= item.date <= cutoff)):
        emergence = with_moment(assess_emergence(item), item)
    fingerprint = None
    item = payload.fingerprint
    if item and _available(item.available_at, known_at):
        fingerprint = with_moment(assess_fingerprint(item), item)
    ponding_inputs = {}
    # 同一场雨只发布一次，显式报送的现场证据优先于入库产品推算。
    ordered_ponding = ([payload.ponding] if payload.ponding is not None else []) + list(payload.ponding_events)
    for item in ordered_ponding:
        if (start <= item.rain_start <= item.rain_end <= cutoff
                and _available(item.available_at, known_at)):
            key = (item.rain_start, item.rain_end)
            previous = ponding_inputs.get(key)
            if previous is None or (item.inundation_confirmed and not previous.inundation_confirmed):
                ponding_inputs[key] = item
    ponding_results = [
        with_moment(assess_ponding(item, as_of=cutoff), item)
        for item in ponding_inputs.values()
    ]
    ponding = _pick_weather_result(ponding_results)
    moisture = None
    item = payload.moisture
    if item and season and start <= item.date <= cutoff and _available(item.available_at, known_at):
        moisture = with_moment(assess_moisture(item), item)
    lodging_results = [
        with_moment(assess_lodging(item, as_of=cutoff), item)
        for item in payload.wind_events
        if season and start <= item.wind_date <= cutoff and _available(item.available_at, known_at)
    ]
    lodging = _pick_weather_result(lodging_results)


    headline = risk_copy.compose_headline(
        coverage=coverage,
        lag=lag,
        replay=replay,
        season=attribution,
        emergence=emergence,
        ponding=ponding,
        moisture=moisture,
        lodging=lodging,
        greenup=greenup,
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
        greenup=greenup,
        emergence=emergence,
        fingerprint=fingerprint,
        ponding_results=ponding_results,
        moisture=moisture,
        lodging_results=lodging_results,
        crop_context=crop_context,
        phenology=phenology,
        phase2_moments=phase2_moments,
    )
    return {
        "land_id": payload.land_id,
        "season_id": season_id,
        "season": season,
        "attribution": attribution,
        "crop_context": crop_context,
        "phenology": phenology,
        "headline": headline,
        "coverage": coverage,
        "growth_lag": lag,
        "patch_replay": replay,
        "greenup": greenup,
        "emergence": emergence,
        "fingerprint": fingerprint,
        "ponding": ponding,
        "ponding_events": ponding_results,
        "moisture": moisture,
        "lodging": lodging,
        "lodging_events": lodging_results,
        "layers": {
            "stable_low_zone": fingerprint if fingerprint and fingerprint.get("layer_available") else None
        },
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


def _pick_weather_result(results: list[dict]) -> dict | None:
    if not results:
        return None
    order = {
        "observed_anomaly": 0,
        "recovered": 1,
        "insufficient_data": 2,
        "waiting_input": 3,
        "no_new_risk": 4,
    }
    # 同类并发天气事件中，已有合格证据的结果优先显示。
    return min(results, key=lambda item: (order[item["card_status"]], not item["alert_eligible"]))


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
    greenup: dict | None = None,
    emergence: dict | None = None,
    fingerprint: dict | None = None,
    ponding_results: list[dict] | None = None,
    moisture: dict | None = None,
    lodging_results: list[dict] | None = None,
    crop_context: dict | None = None,
    phenology: dict | None = None,
    phase2_moments: dict[int, tuple[datetime | None, datetime]],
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
                "alert_eligible": bool(
                    lag.get("card_status") == "observed_anomaly" and lag.get("confirmed")
                ),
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
                "alert_eligible": bool(replay.get("expanding") and not replay.get("stable")),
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
    context_ev = {"crop_context": crop_context, "phenology": phenology}
    headline_type = headline.get("headline_risk_type")
    headline_result = {
        RISK_EMERGENCE_GAP: ("emergence", emergence),
        RISK_PONDING: ("ponding", _pick_weather_result(ponding_results or [])),
        RISK_CANOPY_MOISTURE: ("moisture", moisture),
        RISK_LODGING: ("lodging", _pick_weather_result(lodging_results or [])),
    }.get(headline_type)
    headline_moment = (
        phase2_moments[id(headline_result[1])] if headline_result else (
            replay_observed if headline["action_kind"] == "compare_patches" else lag_observed,
            available_at,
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
            judgment_status=(headline_result[1] if headline_result else lag).get("judgment_status") or JUDGMENT_NONE,
            card_status=headline["card_status"],
            summary=headline["summary"],
            action_kind=headline["action_kind"],
            action_label=headline.get("action_label"),
            observed_at=headline_moment[0],
            available_at=headline_moment[1],
            evaluated_at=evaluated_at,
            as_of=as_of,
            input_version=input_version,
            evidence={
                "coverage": coverage,
                "headline": headline,
                **context_ev,
                "headline_risk_type": headline_type,
                **({headline_result[0]: headline_result[1]} if headline_result else {}),
                "growth_lag": lag,
                "patch_replay": replay,
                "attribution": attribution,
                "scenes": scenes,
            },
        )
    )
    if greenup is not None:
        gcopy = risk_copy.greenup_copy(greenup)
        events.append(
            _event(
                land_id=land_id,
                season_id=season_id,
                risk_type=RISK_GREENUP,
                event_key="greenup",
                lifecycle=greenup.get("lifecycle") or LIFECYCLE_OPEN,
                judgment_status=greenup.get("judgment_status") or JUDGMENT_NONE,
                card_status=greenup["card_status"],
                summary=gcopy["summary"],
                action_kind=gcopy["action_kind"],
                action_label=gcopy["action_label"],
                observed_at=phase2_moments[id(greenup)][0],
                available_at=phase2_moments[id(greenup)][1],
                evaluated_at=evaluated_at,
                as_of=as_of,
                input_version=input_version,
                evidence={**context_ev, "greenup": greenup, "alert_eligible": False},
            )
        )
    if emergence is not None:
        ecopy = risk_copy.emergence_copy(emergence)
        events.append(
            _event(
                land_id=land_id,
                season_id=season_id,
                risk_type=RISK_EMERGENCE_GAP,
                event_key="emergence",
                lifecycle=emergence.get("lifecycle") or LIFECYCLE_OPEN,
                judgment_status=emergence.get("judgment_status") or JUDGMENT_NONE,
                card_status=emergence["card_status"],
                summary=ecopy["summary"],
                action_kind=ecopy["action_kind"],
                action_label=ecopy["action_label"],
                observed_at=phase2_moments[id(emergence)][0],
                available_at=phase2_moments[id(emergence)][1],
                evaluated_at=evaluated_at,
                as_of=as_of,
                input_version=input_version,
                evidence={
                    **context_ev,
                    "emergence": emergence,
                    "alert_eligible": bool(emergence.get("alert_eligible")),
                },
            )
        )
    if fingerprint is not None:
        fcopy = risk_copy.fingerprint_copy(fingerprint)
        events.append(
            _event(
                land_id=land_id,
                season_id=season_id,
                risk_type=RISK_STABLE_LOW,
                event_key="fingerprint",
                lifecycle=LIFECYCLE_OPEN,
                judgment_status=JUDGMENT_NONE,
                card_status=fingerprint["card_status"],
                summary=fcopy["summary"],
                action_kind=fcopy["action_kind"],
                action_label=fcopy["action_label"],
                observed_at=phase2_moments[id(fingerprint)][0],
                available_at=phase2_moments[id(fingerprint)][1],
                evaluated_at=evaluated_at,
                as_of=as_of,
                input_version=input_version,
                evidence={
                    **context_ev,
                    "fingerprint": fingerprint,
                    "alert_eligible": False,
                },
            )
        )
    for ponding in ponding_results or []:
        pcopy = risk_copy.ponding_copy(ponding)
        events.append(
            _event(
                land_id=land_id,
                season_id=season_id,
                risk_type=RISK_PONDING,
                event_key=ponding.get("event_key") or "rain",
                lifecycle=ponding.get("lifecycle") or LIFECYCLE_OPEN,
                judgment_status=ponding.get("judgment_status") or JUDGMENT_NONE,
                card_status=ponding["card_status"],
                summary=pcopy["summary"],
                action_kind=pcopy["action_kind"],
                action_label=pcopy["action_label"],
                observed_at=phase2_moments[id(ponding)][0],
                available_at=phase2_moments[id(ponding)][1],
                evaluated_at=evaluated_at,
                as_of=as_of,
                input_version=input_version,
                evidence={
                    **context_ev,
                    "ponding": ponding,
                    "recovery": ponding.get("recovery"),
                    "alert_eligible": bool(ponding.get("alert_eligible")),
                },
            )
        )
    if moisture is not None:
        mcopy = risk_copy.moisture_copy(moisture)
        events.append(
            _event(
                land_id=land_id,
                season_id=season_id,
                risk_type=RISK_CANOPY_MOISTURE,
                event_key="canopy",
                lifecycle=moisture.get("lifecycle") or LIFECYCLE_OPEN,
                judgment_status=moisture.get("judgment_status") or JUDGMENT_NONE,
                card_status=moisture["card_status"],
                summary=mcopy["summary"],
                action_kind=mcopy["action_kind"],
                action_label=mcopy["action_label"],
                observed_at=phase2_moments[id(moisture)][0],
                available_at=phase2_moments[id(moisture)][1],
                evaluated_at=evaluated_at,
                as_of=as_of,
                input_version=input_version,
                evidence={
                    **context_ev,
                    "moisture": moisture,
                    "alert_eligible": bool(moisture.get("alert_eligible")),
                },
            )
        )
    for lodging in lodging_results or []:
        lcopy = risk_copy.lodging_copy(lodging)
        events.append(
            _event(
                land_id=land_id,
                season_id=season_id,
                risk_type=RISK_LODGING,
                event_key=lodging.get("event_key") or "wind",
                lifecycle=lodging.get("lifecycle") or LIFECYCLE_OPEN,
                judgment_status=lodging.get("judgment_status") or JUDGMENT_NONE,
                card_status=lodging["card_status"],
                summary=lcopy["summary"],
                action_kind=lcopy["action_kind"],
                action_label=lcopy["action_label"],
                observed_at=phase2_moments[id(lodging)][0],
                available_at=phase2_moments[id(lodging)][1],
                evaluated_at=evaluated_at,
                as_of=as_of,
                input_version=input_version,
                evidence={
                    **context_ev,
                    "lodging": lodging,
                    "alert_eligible": bool(lodging.get("alert_eligible")),
                },
        )
    )
    return events
