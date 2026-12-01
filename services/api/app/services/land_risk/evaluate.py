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
from app.services.land_risk.growth_lag import assess_growth_lag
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

    greenup = assess_greenup(payload.greenup) if payload.greenup is not None else None
    emergence = assess_emergence(payload.emergence) if payload.emergence is not None else None
    fingerprint = assess_fingerprint(payload.fingerprint) if payload.fingerprint is not None else None
    ponding_inputs = list(payload.ponding_events or [])
    if payload.ponding is not None:
        ponding_inputs = [payload.ponding] + [
            item for item in ponding_inputs if item is not payload.ponding
        ]
    ponding_results = [assess_ponding(item) for item in ponding_inputs]
    ponding = _pick_ponding(ponding_results)
    moisture = assess_moisture(payload.moisture) if payload.moisture is not None else None
    lodging_results = [assess_lodging(item) for item in payload.wind_events]
    lodging = _pick_lodging(lodging_results)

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
    # 缺测优先于「未发现新风险」：若覆盖状态是等待/不足，且没有已确认实测异常。
    if coverage.get("card_status") in {CARD_INSUFFICIENT_DATA, CARD_WAITING_INPUT}:
        has_anomaly = any(
            item and item.get("card_status") == "observed_anomaly"
            for item in (lag, emergence, ponding, moisture, lodging)
        )
        if not has_anomaly:
            headline = risk_copy.compose_headline(
                coverage=coverage,
                lag=None,
                replay=None,
                season=attribution,
                greenup=greenup,
                ponding=ponding,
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
        greenup=greenup,
        emergence=emergence,
        fingerprint=fingerprint,
        ponding_results=ponding_results,
        moisture=moisture,
        lodging_results=lodging_results,
        crop_context=crop_context,
        phenology=phenology,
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
        "input_signature": _input_signature(payload),
        "capability": CAP_BUNDLE,
        "observed_at": _latest_observed(payload),
        "available_at": _available_at(payload).isoformat(),
        "evaluated_at": evaluated_at.isoformat(),
        "published_at": evaluated_at.isoformat(),
        "as_of": as_of.isoformat(),
    }


def _pick_ponding(results: list[dict]) -> dict | None:
    if not results:
        return None
    order = {
        "observed_anomaly": 0,
        "recovered": 1,
        "insufficient_data": 2,
        "waiting_input": 3,
        "no_new_risk": 4,
    }
    return sorted(results, key=lambda item: order.get(item.get("card_status"), 9))[0]


def _pick_lodging(results: list[dict]) -> dict | None:
    return _pick_ponding(results)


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
    greenup: dict | None = None,
    emergence: dict | None = None,
    fingerprint: dict | None = None,
    ponding_results: list[dict] | None = None,
    moisture: dict | None = None,
    lodging_results: list[dict] | None = None,
    crop_context: dict | None = None,
    phenology: dict | None = None,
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
            evidence={
                "growth_lag": lag,
                "ranking": lag.get("ranking"),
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
            observed_at=as_of if replay.get("later_date") else None,
            available_at=available_at,
            evaluated_at=evaluated_at,
            as_of=as_of,
            input_version=input_version,
            evidence={
                "patch_replay": replay,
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
                evidence={"coverage": coverage, "alert_eligible": False},
            )
        )
    context_ev = {"crop_context": crop_context, "phenology": phenology}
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
                observed_at=None,
                available_at=available_at,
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
                observed_at=as_of if emergence.get("date") else None,
                available_at=available_at,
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
                observed_at=None,
                available_at=available_at,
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
                observed_at=as_of if ponding.get("inundation_confirmed") else None,
                available_at=available_at,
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
                observed_at=as_of if moisture.get("date") else None,
                available_at=available_at,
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
                observed_at=as_of if lodging.get("wind_date") else None,
                available_at=available_at,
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
