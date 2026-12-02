"""按已结束的光学作物季回放风险，并补当前季或季间空档截面。"""

from __future__ import annotations

from dataclasses import dataclass, replace
from datetime import date, datetime, timedelta
from hashlib import sha256
from typing import Any

from sqlalchemy import select, text
from sqlalchemy.orm import Session

from agric_satellite_analysis_common.land_risk_stored import PONDING_BASELINE_MAX_DAYS

from app.models.land_risk import LandRiskEvent, LandRiskJob, LandRiskRevision
from uuid import uuid4
from app.models.tables import LandParcel
from app.services.land_risk.constants import (
    ALGORITHM_VERSION,
    CAP_BUNDLE,
)
from app.services.land_risk.crop_context import same_crop_family
from app.services.land_risk.evaluate import evaluate_bundle
from app.services.land_risk.persist import persist_bundle
from app.services.land_risk.seasons import attribute_seasons
from app.services.land_risk.types import OpticalWindow

UNKNOWN_SEASON = "unknown"
SEASON_STAMP_PREFIX = "season-replay:"
SEASON_WINDOW_PREFIX = "stored-products-seasons-window:"


@dataclass(frozen=True)
class ReplayTarget:
    """一次按季评估的目标截面。"""

    season_id: str
    start: date
    end: date | None
    as_of_date: date
    kind: str  # ended | current | gap


def list_replay_targets(windows: list[dict], today: date) -> list[ReplayTarget]:
    """已结束季用季末 as_of；进行中的季用当天；季间空档另留当前截面。"""
    targets: list[ReplayTarget] = []
    in_progress = False
    ordered = sorted(
        (item for item in windows if item.get("start_date") and item.get("season_id")),
        key=lambda item: item["start_date"],
    )
    for item in ordered:
        start = date.fromisoformat(item["start_date"])
        if start > today:
            continue
        end = date.fromisoformat(item["end_date"]) if item.get("end_date") else None
        if end is not None and end <= today:
            targets.append(ReplayTarget(item["season_id"], start, end, end, "ended"))
            continue
        targets.append(ReplayTarget(item["season_id"], start, end, today, "current"))
        in_progress = True
    if in_progress:
        return targets
    if targets:
        last_end = max(
            target.as_of_date for target in targets if target.kind == "ended"
        )
        gap_start = last_end + timedelta(days=1)
        if gap_start <= today:
            targets.append(ReplayTarget(UNKNOWN_SEASON, gap_start, today, today, "gap"))
        return targets
    targets.append(ReplayTarget(UNKNOWN_SEASON, today, today, today, "gap"))
    return targets


def season_stamp_signature(
    season_id: str, start: date, as_of_date: date, stamp: str
) -> str:
    return (
        f"{SEASON_STAMP_PREFIX}{season_id}:{start.isoformat()}:"
        f"{as_of_date.isoformat()}:{stamp}"
    )


def targets_needing_eval(
    targets: list[ReplayTarget],
    stamp_for: dict[tuple[str, date, date], str],
    published: set[str],
    seasons_with_events: set[str],
) -> list[ReplayTarget]:
    """相同哈希且该目标 season_id 下已有可读的已发布结论才跳过。"""
    needed = []
    for target in targets:
        stamp = stamp_for[(target.season_id, target.start, target.as_of_date)]
        signature = season_stamp_signature(
            target.season_id, target.start, target.as_of_date, stamp
        )
        if not target_is_satisfied(signature, published, target.season_id, seasons_with_events):
            needed.append(target)
    return needed


def target_is_satisfied(
    signature: str,
    published_stamps: set[str],
    season_id: str,
    seasons_with_events: set[str],
) -> bool:
    """有戳但该季读路仍空时必须重放，不能把旧戳当成已发布。"""
    return signature in published_stamps and season_id in seasons_with_events


def product_stamp(
    session: Session, land_id: str, start: date, end: date, *,
    previous_seasons: tuple[tuple[date, date], ...] = (),
) -> str:
    """用季内产品及雨前基线生成版本戳，避免补到季前影像后跳过评估。"""
    inputs = session.execute(
        text(
            """
            WITH scenes AS (
                SELECT count(*) AS total, max(ingested_at) AS latest
                FROM agric_satellite.parcel_scene_products
                WHERE land_id = :land AND (
                    (date BETWEEN :radar_start AND :end AND (date >= :start OR sensor = 'S1'))
                    OR (sensor = 'S2' AND EXISTS (
                        SELECT 1 FROM unnest(CAST(:prior_starts AS date[]), CAST(:prior_ends AS date[]))
                            AS prior(start_date, end_date)
                        WHERE parcel_scene_products.date BETWEEN prior.start_date AND prior.end_date
                    ))
                )
            ), weather AS (
                SELECT count(*) AS total, max(updated_at) AS latest
                FROM agric_satellite.weather_daily
                WHERE land_id = :land AND date BETWEEN :weather_start AND :end
            )
            SELECT scenes.total, scenes.latest, weather.total, weather.latest
            FROM scenes CROSS JOIN weather
            """
        ),
        {
            "land": land_id, "start": start, "end": end,
            "radar_start": start - timedelta(days=PONDING_BASELINE_MAX_DAYS),
            "weather_start": start - timedelta(days=14),
            "prior_starts": [first for first, _ in previous_seasons],
            "prior_ends": [last for _, last in previous_seasons],
        },
    ).one()
    return sha256(repr((tuple(inputs), previous_seasons)).encode()).hexdigest()


def season_stamp_published(session: Session, land_id: str, signature: str) -> bool:
    row = session.scalar(
        select(LandRiskJob).where(
            LandRiskJob.land_id == land_id,
            LandRiskJob.capability == CAP_BUNDLE,
            LandRiskJob.algorithm_version == ALGORITHM_VERSION,
            LandRiskJob.input_signature == signature,
            LandRiskJob.status == "completed",
        )
    )
    return row is not None


def season_has_published_events(session: Session, land_id: str, season_id: str) -> bool:
    """该 season_id 下是否已有可读的已发布结论（与 risk-summary 读路一致）。"""
    row = session.scalar(
        select(LandRiskEvent.id)
        .join(LandRiskRevision, LandRiskEvent.current_revision_id == LandRiskRevision.id)
        .where(
            LandRiskEvent.land_id == land_id,
            LandRiskEvent.season_id == season_id,
            LandRiskRevision.published.is_(True),
        )
        .limit(1)
    )
    return row is not None


def target_already_published(
    session: Session, land_id: str, season_id: str, signature: str
) -> bool:
    return season_stamp_published(session, land_id, signature) and season_has_published_events(
        session, land_id, season_id
    )


def register_season_stamp(
    session: Session, land_id: str, season_id: str, signature: str, now: datetime
) -> None:
    from app.services.land_risk.persist import _insert, _on_conflict_do_nothing

    session.execute(
        _on_conflict_do_nothing(
            _insert(LandRiskJob, session).values(
                id=uuid4(),
                land_id=land_id,
                season_id=season_id,
                capability=CAP_BUNDLE,
                algorithm_version=ALGORITHM_VERSION,
                input_signature=signature,
                status="completed",
                available_at=now,
                updated_at=now,
                completed_at=now,
                attempts=1,
            ),
            session,
            constraint="land_risk_jobs_uniq",
            index_elements=[
                "land_id",
                "capability",
                "algorithm_version",
                "input_signature",
            ],
        )
    )


def authorized_replay_window(
    session: Session, land_id: str, today: date, *, history_days: int
) -> tuple[date, date]:
    from app.services.land_risk.worker import manual_risk_windows

    windows = manual_risk_windows(session, land_id)
    if not windows:
        return today - timedelta(days=history_days), today
    start = min(item[0] for item in windows)
    end = min(max(item[1] for item in windows), today)
    if start > end:
        return today, today
    return start, end


def attributed_optical_windows(windows: list[dict]) -> list[OpticalWindow]:
    """把已推断的季窗带回评估，避免按单季切片再推断时丢掉 season_id。"""
    out: list[OpticalWindow] = []
    for item in windows:
        start_raw = item.get("start_date")
        if not start_raw:
            continue
        end_raw = item.get("end_date")
        out.append(
            OpticalWindow(
                date.fromisoformat(start_raw),
                date.fromisoformat(end_raw) if end_raw else date.max,
            )
        )
    return out


def bind_bundle_to_target(
    bundle, target: ReplayTarget, windows: list[dict]
):
    """使用全量季窗和目标 season_id，而不是切片上重新推断的空窗。"""
    return replace(
        bundle,
        season_id=None if target.kind == "gap" else target.season_id,
        optical_windows=attributed_optical_windows(windows),
    )


def infer_replay_windows(
    session: Session,
    land: LandParcel,
    known_at: datetime,
    start: date,
    end: date,
) -> list[dict]:
    """用已入库光学元数据和种植记录推断回放季窗，沿用越冬合并与作物兜底。"""
    from agric_satellite_analysis_common.phenology import infer_phenology
    from app.services.parcel_insights import official_points
    from app.services.land_risk.types import OpticalWindow
    from app.services.land_risk.worker import _METADATA_SQL, _stored_plans

    rows = [
        dict(row)
        for row in session.execute(
            text(_METADATA_SQL),
            {
                "land": land.land_id,
                "start": start,
                "end": end,
                "as_of": known_at,
                "known_at": known_at,
            },
        ).mappings()
    ]
    windows = []
    for win in infer_phenology(
        official_points(rows, include_phenology_candidates=True),
        start=start,
        end=end,
    )["windows"]:
        if not win["start_date"] or not win["end_date"]:
            continue
        windows.append(
            OpticalWindow(
                datetime.fromisoformat(win["start_date"]).date(),
                datetime.fromisoformat(win["end_date"]).date(),
                peak=datetime.fromisoformat(win["peak_date"]).date()
                if win.get("peak_date")
                else None,
            )
        )
    records = []
    sow = land.autumn_sowing_date
    if sow and sow <= end:
        from app.services.land_risk.types import PlantingRecord

        records.append(PlantingRecord("冬小麦", sow, None))
    plans = _stored_plans(session, land.land_id, known_at)
    return attribute_seasons(records, plans, windows)["windows"]


def bind_targets_to_window(
    windows: list[dict], today: date, start: date, end: date
) -> list[ReplayTarget]:
    """把回放目标裁到授权窗内；无光学窗时用整段授权窗作为当前截面。"""
    targets = (
        [ReplayTarget(UNKNOWN_SEASON, start, end, today, "gap")]
        if not windows
        else list_replay_targets(windows, today)
    )
    bound: list[ReplayTarget] = []
    for target in targets:
        interval_start = (
            max(target.start, start) if target.kind == "gap" else target.start
        )
        if interval_start > target.as_of_date:
            continue
        bound.append(
            ReplayTarget(
                target.season_id,
                interval_start,
                target.end,
                target.as_of_date,
                target.kind,
            )
        )
    return bound


def _comparison_seasons(windows: list[dict], target: ReplayTarget) -> tuple[tuple[date, date], ...]:
    # 历史同作物像元可能改变本季的稳定低位结果，因此补录时也要让本季重新评估。
    documented = [win for win in windows if win.get("attribution_source") in {"record", "plan"}]
    crop = next((win.get("crop_label") for win in documented if win["season_id"] == target.season_id), None)
    return tuple(sorted(
        (date.fromisoformat(win["start_date"]), date.fromisoformat(win["end_date"]))
        for win in documented
        if win.get("end_date") and date.fromisoformat(win["end_date"]) < target.start
        and same_crop_family(win.get("crop_label"), crop)
    ))


def seasons_need_replay(
    session: Session,
    land_id: str,
    start: date,
    end: date,
    *,
    now: datetime,
) -> bool:
    land = session.get(LandParcel, land_id)
    if land is None or land.deleted_at is not None:
        return False
    from app.services.land_risk.worker import SHANGHAI

    today = now.astimezone(SHANGHAI).date()
    window_end = min(end, today)
    if start > window_end:
        return False
    windows = infer_replay_windows(session, land, now, start, window_end)
    for target in bind_targets_to_window(windows, today, start, window_end):
        stamp = product_stamp(
            session, land_id, target.start, target.as_of_date,
            previous_seasons=_comparison_seasons(windows, target),
        )
        signature = season_stamp_signature(
            target.season_id, target.start, target.as_of_date, stamp
        )
        if not target_already_published(session, land_id, target.season_id, signature):
            return True
    return False


def replay_seasons_from_stored(
    session: Session,
    land: LandParcel,
    now: datetime,
    *,
    window: tuple[date, date] | None = None,
) -> dict[str, Any]:
    """从已入库产品按季评估并发布，不触发卫星重下。"""
    from app.services.land_risk.worker import (
        SHANGHAI,
        _HISTORY_DAYS,
        load_stored_bundle,
    )

    today = now.astimezone(SHANGHAI).date()
    if window is None:
        start, end = authorized_replay_window(
            session, land.land_id, today, history_days=_HISTORY_DAYS
        )
    else:
        start, end = window[0], min(window[1], today)
    if start > end:
        return {"published": [], "skipped": []}

    windows = infer_replay_windows(session, land, now, start, end)
    adjusted = bind_targets_to_window(windows, today, start, end)

    published: list[dict[str, Any]] = []
    skipped: list[str] = []
    for target in adjusted:
        stamp = product_stamp(
            session, land.land_id, target.start, target.as_of_date,
            previous_seasons=_comparison_seasons(windows, target),
        )
        signature = season_stamp_signature(
            target.season_id, target.start, target.as_of_date, stamp
        )
        if target_already_published(session, land.land_id, target.season_id, signature):
            skipped.append(target.season_id)
            continue
        bundle = load_stored_bundle(
            session, land, now, window=(target.start, target.as_of_date),
            season_id=None if target.kind == "gap" else target.season_id,
        )
        # 切片再推断常得到空窗，会把已结束季发布成 unknown；改用全量已推断季窗。
        bundle = bind_bundle_to_target(bundle, target, windows)
        # load_stored_bundle 已把 as_of 卡到窗末；进行中的季窗末日就是今天。
        result = evaluate_bundle(bundle)
        published_id = result.get("season_id") or UNKNOWN_SEASON
        if published_id != target.season_id:
            # 未按目标季发布时不得打戳，否则会挡住后续补偿。
            published.append(
                {
                    "season_id": published_id,
                    "kind": target.kind,
                    "as_of_date": target.as_of_date.isoformat(),
                    "event_count": 0,
                    "status": "season_mismatch",
                }
            )
            continue
        persisted = persist_bundle(session, result)
        if season_has_published_events(session, land.land_id, target.season_id):
            register_season_stamp(
                session, land.land_id, target.season_id, signature, now
            )
        published.append(
            {
                "season_id": published_id,
                "kind": target.kind,
                "as_of_date": target.as_of_date.isoformat(),
                "event_count": len(result.get("events") or []),
                "persist": persisted.get("status"),
            }
        )
    return {"published": published, "skipped": skipped}
