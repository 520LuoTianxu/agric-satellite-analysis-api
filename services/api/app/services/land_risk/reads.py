"""已发布风险结果的授权读取。跨租户不得取得摘要、证据或图层。"""

from __future__ import annotations

from datetime import date, datetime
from uuid import UUID

from fastapi import HTTPException
from sqlalchemy import Date, func, select
from sqlalchemy.ext.asyncio import AsyncSession

from app.models.land_risk import (
    LandRiskEvent,
    LandRiskEvidenceScene,
    LandRiskRevision,
    LandRiskSeasonSnapshot,
)
from app.models.tables import LandParcel
from app.services.land_risk import copy as risk_copy
from app.services.land_risk.constants import (
    CARD_INSUFFICIENT_DATA,
    CARD_NO_NEW_RISK,
    CARD_OBSERVED_ANOMALY,
    CARD_RECOVERED,
    CARD_WAITING_INPUT,
    RISK_DUAL_SEASON,
    RISK_GROWTH_LAG,
    RISK_PATCH_EXPANSION,
    RISK_SEASON_STATUS,
)
from app.services.land_risk.evaluate import SHANGHAI
from app.services.land_risk.seasons import current_season


async def authorized_land(db: AsyncSession, land_id: str, base_id: str) -> LandParcel:
    land = await db.get(LandParcel, land_id)
    if not land or land.deleted_at is not None or land.base_id != base_id:
        raise HTTPException(404, "地块不存在")
    return land


async def _current_seasons(
    db: AsyncSession, land_id: str
) -> list[LandRiskSeasonSnapshot]:
    result = await db.execute(
        select(LandRiskSeasonSnapshot)
        .where(
            LandRiskSeasonSnapshot.land_id == land_id,
            LandRiskSeasonSnapshot.is_current.is_(True),
        )
        .order_by(LandRiskSeasonSnapshot.start_date)
    )
    # 同一 season_id 可能因重复评估留下多条 is_current，取最新 as_of。
    latest: dict[str, LandRiskSeasonSnapshot] = {}
    for row in result.scalars():
        prev = latest.get(row.season_id)
        if prev is None or row.as_of >= prev.as_of:
            latest[row.season_id] = row
    return list(latest.values())


async def _events_for_season(db: AsyncSession, land_id: str, season_id: str):
    result = await db.execute(
        select(LandRiskEvent).where(
            LandRiskEvent.land_id == land_id,
            LandRiskEvent.season_id == season_id,
        )
    )
    return list(result.scalars())


async def _revision(db: AsyncSession, event: LandRiskEvent) -> LandRiskRevision | None:
    if event.current_revision_id:
        return await db.get(LandRiskRevision, event.current_revision_id)
    result = await db.execute(
        select(LandRiskRevision)
        .where(
            LandRiskRevision.event_id == event.id, LandRiskRevision.published.is_(True)
        )
        .order_by(LandRiskRevision.revision_no.desc())
        .limit(1)
    )
    return result.scalar_one_or_none()


def _event_out(event: LandRiskEvent, revision: LandRiskRevision | None) -> dict:
    if revision is None:
        return {
            "risk_id": str(event.id),
            "season_id": event.season_id,
            "risk_type": event.risk_type,
            "lifecycle": event.lifecycle,
            "summary": None,
        }
    evidence = revision.evidence or {}
    return {
        "risk_id": str(event.id),
        "season_id": event.season_id,
        "risk_type": event.risk_type,
        "event_key": event.event_key,
        "lifecycle": event.lifecycle,
        "judgment_status": revision.judgment_status,
        "card_status": revision.card_status,
        "card_status_label": risk_copy.card_status_label(revision.card_status),
        "summary": revision.summary_text,
        "action_kind": revision.action_kind,
        "action_label": revision.action_label,
        "observed_at": revision.observed_at.isoformat()
        if revision.observed_at
        else None,
        "available_at": revision.available_at.isoformat(),
        "evaluated_at": revision.evaluated_at.isoformat(),
        "published_at": revision.published_at.isoformat()
        if revision.published_at
        else None,
        "as_of": revision.as_of.isoformat(),
        "algorithm_version": revision.algorithm_version,
        "input_version": revision.input_version,
        "revision_no": revision.revision_no,
        "evidence": evidence,
        "first_observed_at": event.first_observed_at.isoformat()
        if event.first_observed_at
        else None,
        "last_observed_at": event.last_observed_at.isoformat()
        if event.last_observed_at
        else None,
    }


def _pick_primary(items: list[dict]) -> dict | None:
    order = {
        CARD_OBSERVED_ANOMALY: 0,
        CARD_INSUFFICIENT_DATA: 1,
        CARD_WAITING_INPUT: 2,
        CARD_RECOVERED: 3,
        CARD_NO_NEW_RISK: 4,
    }
    for item in items:
        if item["risk_type"] == RISK_SEASON_STATUS and (item.get("evidence") or {}).get(
            "headline"
        ):
            return item
    # 兼容已经写过的旧版事件。
    return min(
        items, key=lambda item: order.get(item.get("card_status"), 9), default=None
    )


async def risk_summary(
    db: AsyncSession, land_id: str, base_id: str, season_id: str | None
) -> dict:
    await authorized_land(db, land_id, base_id)
    seasons = await _current_seasons(db, land_id)
    season_docs = [
        {
            "season_id": row.season_id,
            "start_date": row.start_date.isoformat(),
            "end_date": row.end_date.isoformat() if row.end_date else None,
            "crop_label": row.crop_label,
            "crop_confirmed": row.crop_confirmed,
            "attribution_source": row.attribution_source,
            "confidence": row.confidence,
        }
        for row in seasons
    ]
    today = datetime.now(SHANGHAI).date()
    if season_id and season_id != "unknown":
        chosen = next((s for s in season_docs if s["season_id"] == season_id), None)
        if chosen is None:
            raise HTTPException(404, "种植季不存在")
    else:
        chosen = (
            current_season({"windows": season_docs}, today) if not season_id else None
        )
    next_season = next(
        (s for s in season_docs if s["start_date"] > today.isoformat()), None
    )
    current_id = chosen["season_id"] if chosen else "unknown"
    event_docs = [
        _event_out(event, await _revision(db, event))
        for event in await _events_for_season(db, land_id, current_id)
    ]
    # 上一轮换茬的地块级结果不应出现在本轮空档。
    if current_id == "unknown" and not season_id:
        previous_end = max(
            (
                s["end_date"]
                for s in season_docs
                if s["end_date"] and s["end_date"] < today.isoformat()
            ),
            default=None,
        )
        if previous_end:
            event_docs = [
                item
                for item in event_docs
                if item.get("as_of")
                and datetime.fromisoformat(item["as_of"])
                .astimezone(SHANGHAI)
                .date()
                .isoformat()
                > previous_end
            ]
    primary = _pick_primary(event_docs)
    evidence = (primary or {}).get("evidence") or {}
    if "scenes" in evidence:
        evidence_scenes = sorted(
            evidence["scenes"],
            key=lambda row: row.get("observed_at") or "",
            reverse=True,
        )[:12]
    else:
        # 旧修订没有保存这份证据，按所选作季裁剪存量场景。
        query = select(LandRiskEvidenceScene).where(
            LandRiskEvidenceScene.land_id == land_id
        )
        if chosen:
            query = query.where(
                func.timezone("Asia/Shanghai", LandRiskEvidenceScene.observed_at).cast(
                    Date
                )
                >= date.fromisoformat(chosen["start_date"])
            )
            if chosen["end_date"]:
                query = query.where(
                    func.timezone(
                        "Asia/Shanghai", LandRiskEvidenceScene.observed_at
                    ).cast(Date)
                    <= date.fromisoformat(chosen["end_date"])
                )
        rows = await db.execute(
            query.order_by(LandRiskEvidenceScene.observed_at.desc().nulls_last()).limit(
                12
            )
        )
        evidence_scenes = [
            {
                "source_id": row.source_id,
                "source_type": row.source_type,
                "observed_at": row.observed_at.isoformat() if row.observed_at else None,
                "available_at": row.available_at.isoformat(),
                "qualified": row.qualified,
                "is_decloud": row.is_decloud,
                "gap_days": row.gap_days,
                "quality": row.quality,
            }
            for row in rows.scalars()
        ]
    attribution = evidence.get("attribution") or {
        "windows": season_docs,
        "unconfirmed_dual": sum(1 for s in season_docs if not s["crop_confirmed"]) >= 2,
        "crop_confirmed": all(s["crop_confirmed"] for s in season_docs)
        if season_docs
        else False,
        "attribution_source": chosen["attribution_source"] if chosen else None,
    }
    headline = {
        "card_status": (primary or {}).get("card_status") or CARD_WAITING_INPUT,
        "card_status_label": risk_copy.card_status_label(
            (primary or {}).get("card_status") or CARD_WAITING_INPUT
        ),
        "summary": (primary or {}).get("summary") or "还没有已发布的本季风险结果",
        "observed_label": None,
        "action_kind": (primary or {}).get("action_kind") or "none",
        "action_label": (primary or {}).get("action_label"),
    }
    if evidence.get("headline"):
        headline = evidence["headline"]
    elif primary and primary.get("observed_at"):
        observed = (
            datetime.fromisoformat(primary["observed_at"]).astimezone(SHANGHAI).date()
        )
        headline["observed_label"] = f"观测 {observed.isoformat()}"
    history = [
        item
        for item in event_docs
        if item["risk_type"] != RISK_SEASON_STATUS
        and (not primary or item["risk_id"] != primary["risk_id"])
    ]
    return {
        "land_id": land_id,
        "season": chosen,
        "seasons": season_docs,
        "next_season": next_season,
        "headline": headline,
        "primary": primary,
        "events": event_docs,
        "other_event_count": max(0, len(event_docs) - (1 if primary else 0)),
        "history": history,
        "evidence_scenes": evidence_scenes,
        "attribution": attribution,
    }


async def risk_detail(
    db: AsyncSession, land_id: str, base_id: str, risk_id: str
) -> dict:
    await authorized_land(db, land_id, base_id)
    try:
        event_uuid = UUID(risk_id)
    except ValueError as exc:
        raise HTTPException(404, "风险事件不存在") from exc
    event = await db.get(LandRiskEvent, event_uuid)
    if not event or event.land_id != land_id:
        raise HTTPException(404, "风险事件不存在")
    result = await db.execute(
        select(LandRiskRevision)
        .where(LandRiskRevision.event_id == event.id)
        .order_by(LandRiskRevision.revision_no)
    )
    revisions = list(result.scalars())
    current = None
    if event.current_revision_id:
        current = next(
            (r for r in revisions if r.id == event.current_revision_id), None
        )
    if current is None and revisions:
        current = revisions[-1]
    out = _event_out(event, current)
    out["revisions"] = [
        {
            "revision_no": row.revision_no,
            "card_status": row.card_status,
            "summary": row.summary_text,
            "as_of": row.as_of.isoformat(),
            "published_at": row.published_at.isoformat() if row.published_at else None,
            "available_at": row.available_at.isoformat(),
            "observed_at": row.observed_at.isoformat() if row.observed_at else None,
            "input_version": row.input_version,
            "algorithm_version": row.algorithm_version,
        }
        for row in revisions
    ]
    return out


async def risk_history(
    db: AsyncSession,
    land_id: str,
    base_id: str,
    *,
    season_id: str | None = None,
    limit: int = 50,
    offset: int = 0,
) -> dict:
    await authorized_land(db, land_id, base_id)
    stmt = select(LandRiskEvent).where(LandRiskEvent.land_id == land_id)
    if season_id:
        stmt = stmt.where(LandRiskEvent.season_id == season_id)
    # 首屏状态由摘要读取，历史只列出有结论的业务事件。
    stmt = stmt.join(
        LandRiskRevision, LandRiskEvent.current_revision_id == LandRiskRevision.id
    ).where(
        LandRiskEvent.risk_type != RISK_SEASON_STATUS,
        LandRiskRevision.judgment_status != "none",
        LandRiskRevision.published.is_(True),
    )
    count = (
        await db.execute(select(func.count()).select_from(stmt.subquery()))
    ).scalar_one()
    rows = (
        await db.execute(
            stmt.order_by(LandRiskEvent.updated_at.desc(), LandRiskEvent.id)
            .offset(offset)
            .limit(limit)
        )
    ).scalars()
    items = [_event_out(event, await _revision(db, event)) for event in rows]

    comparable = sum(
        1
        for item in items
        if item.get("card_status") == CARD_OBSERVED_ANOMALY
        and (item.get("evidence") or {}).get("growth_lag", {}).get("confirmed")
    )
    return {
        "land_id": land_id,
        "season_id": season_id,
        "items": items,
        "total": count,
        "limit": limit,
        "offset": offset,
        "recurrence": {
            "recorded": comparable,
            "comparable_sample_n": sum(
                1
                for item in items
                if ((item.get("evidence") or {}).get("growth_lag") or {}).get(
                    "usable_count", 0
                )
                >= 2
            ),
            "note": "当前页内具备两期独立观测的长势证据。",
        },
    }


# 类型常量导出，便于测试对照。
PRIMARY_TYPES = (
    RISK_GROWTH_LAG,
    RISK_PATCH_EXPANSION,
    RISK_DUAL_SEASON,
    RISK_SEASON_STATUS,
)
