"""已发布风险结果的授权读取。跨租户不得取得摘要、证据或图层。"""

from __future__ import annotations

from datetime import date, datetime, timezone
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
    RISK_STABLE_LOW,
    RISK_GREENUP,
)
from app.services.land_risk.evaluate import SHANGHAI
from app.services.land_risk.seasons import apply_optical_crop_fallback, current_season
from app.services.land_risk.crop_context import alert_is_relevant, build_crop_context







def _season_brief(doc: dict | None) -> dict | None:
    if not doc:
        return None
    return {
        "season_id": doc.get("season_id"),
        "start_date": doc.get("start_date"),
        "end_date": doc.get("end_date"),
        "crop_label": doc.get("crop_label"),
        "crop_confirmed": doc.get("crop_confirmed"),
    }


def _attach_season(items: list[dict], seasons: list[dict]) -> list[dict]:
    by_id = {item["season_id"]: item for item in seasons if item.get("season_id")}
    for item in items:
        brief = _season_brief(by_id.get(item.get("season_id")))
        if brief:
            item["season"] = brief
    return items


def _event_observed_sort_key(item: dict):
    raw = item.get("observed_at") or item.get("as_of") or item.get("first_observed_at")
    if not raw:
        return datetime.min.replace(tzinfo=timezone.utc)
    try:
        value = datetime.fromisoformat(str(raw).replace("Z", "+00:00"))
    except ValueError:
        return datetime.min.replace(tzinfo=timezone.utc)
    if value.tzinfo is None:
        value = value.replace(tzinfo=timezone.utc)
    return value

def _season_doc(row: LandRiskSeasonSnapshot) -> dict:
    extras = {}
    note = None
    for item in row.windows or []:
        if item.get("season_id") == row.season_id:
            extras = item.get("extras") or {}
            note = item.get("note")
            break
    return {
        "season_id": row.season_id,
        "start_date": row.start_date.isoformat(),
        "end_date": row.end_date.isoformat() if row.end_date else None,
        "crop_label": row.crop_label,
        "crop_confirmed": row.crop_confirmed,
        "attribution_source": row.attribution_source,
        "confidence": row.confidence,
        "note": note,
        "extras": extras,
    }


def _as_of_date(event_docs: list[dict]) -> date:
    times = []
    for item in event_docs:
        raw = item.get("as_of") or item.get("published_at")
        if raw:
            try:
                times.append(datetime.fromisoformat(raw.replace("Z", "+00:00")))
            except ValueError:
                continue
    if times:
        return max(times).astimezone(SHANGHAI).date()
    return datetime.now(timezone.utc).astimezone(SHANGHAI).date()


def _fingerprint_layer(event_docs: list[dict]) -> dict | None:
    for item in event_docs:
        if item.get("risk_type") != RISK_STABLE_LOW:
            continue
        fp = (item.get("evidence") or {}).get("fingerprint") or {}
        if fp.get("layer_available"):
            return {
                "layer_id": "stable_low_zone",
                "title": "稳定低位区",
                "risk_id": item.get("risk_id"),
                "core_area_ha": fp.get("core_area_ha"),
                "core_fraction": fp.get("core_fraction"),
                "comparable_seasons": fp.get("comparable_seasons"),
                "geojson": fp.get("geojson"),
                "expanding": False,
                "cause_stated": False,
                "summary": item.get("summary"),
            }
    return None


def _greenup_supplement(event_docs: list[dict]) -> dict | None:
    for item in event_docs:
        if item.get("risk_type") != RISK_GREENUP:
            continue
        return {
            "risk_id": item.get("risk_id"),
            "summary": item.get("summary"),
            "card_status": item.get("card_status"),
            "greenup": (item.get("evidence") or {}).get("greenup"),
            "action_kind": item.get("action_kind"),
            "action_label": item.get("action_label"),
        }
    return None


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
        "alert_eligible": bool((evidence or {}).get("alert_eligible")),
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
        (item for item in items if item.get("risk_type") not in {RISK_GREENUP, RISK_STABLE_LOW}),
        key=lambda item: order.get(item.get("card_status"), 9), default=None
    )


async def risk_summary(
    db: AsyncSession, land_id: str, base_id: str, season_id: str | None
) -> dict:
    await authorized_land(db, land_id, base_id)
    seasons = await _current_seasons(db, land_id)
    season_docs = apply_optical_crop_fallback([_season_doc(row) for row in seasons])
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
    event_docs = _attach_season(event_docs, season_docs)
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
    if attribution.get("windows"):
        attribution = {
            **attribution,
            "windows": apply_optical_crop_fallback(list(attribution["windows"])),
        }
        if chosen:
            chosen = next(
                (
                    item
                    for item in attribution["windows"]
                    if item["season_id"] == chosen["season_id"]
                ),
                chosen,
            )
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
        headline = dict(evidence["headline"])
    elif primary and primary.get("observed_at"):
        observed = (
            datetime.fromisoformat(primary["observed_at"]).astimezone(SHANGHAI).date()
        )
        headline["observed_label"] = f"观测 {observed.isoformat()}"
    # 已发布的「作物待确认」摘要在读时按兜底作物名刷新，不改库存。
    if (headline.get("summary") or "") == "发现两段生长窗口，作物待确认":
        refreshed = risk_copy.season_copy(attribution, chosen)
        if refreshed.get("summary") and "作物待确认" not in refreshed["summary"]:
            headline["summary"] = refreshed["summary"]
            headline["action_kind"] = refreshed.get("action_kind") or headline.get("action_kind")
            headline["action_label"] = refreshed.get("action_label") or headline.get("action_label")
    history = [
        item
        for item in event_docs
        if item["risk_type"] != RISK_SEASON_STATUS
        and (not primary or item["risk_id"] != primary["risk_id"])
    ]
    crop_bundle = build_crop_context(
        season=chosen, attribution=attribution, as_of=_as_of_date(event_docs),
    )
    # 使用同一评估已发布的作季上下文，保留匹配后得到的方案冲突状态。
    crop = evidence.get("crop_context") or crop_bundle["crop"]
    phenology = evidence.get("phenology") or crop_bundle["phenology"]
    headline["greenup_supplement"] = _greenup_supplement(event_docs)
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
        "crop_context": crop,
        "phenology": phenology,
        "layers": {"stable_low_zone": _fingerprint_layer(event_docs)},
        "supplements": {"greenup": _greenup_supplement(event_docs)},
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
            stmt.order_by(
                LandRiskRevision.observed_at.desc().nulls_last(),
                LandRiskRevision.as_of.desc(),
                LandRiskEvent.id,
            )
            .offset(offset)
            .limit(limit)
        )
    ).scalars()
    items = [_event_out(event, await _revision(db, event)) for event in rows]
    season_docs = apply_optical_crop_fallback(
        [_season_doc(row) for row in await _current_seasons(db, land_id)]
    )
    items = _attach_season(items, season_docs)
    items.sort(key=_event_observed_sort_key, reverse=True)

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


async def risk_alerts(
    db: AsyncSession, land_id: str, base_id: str, season_id: str | None
) -> dict:
    """只返回此刻与作物、生育期相关的已发布业务预警。03/06/影像证据不进列表。"""
    summary = await risk_summary(db, land_id, base_id, season_id)
    crop = summary.get("crop_context") or {}
    phenology = summary.get("phenology") or {}
    items = []
    for item in summary.get("events") or []:
        eligible = bool((item.get("evidence") or {}).get("alert_eligible") or item.get("alert_eligible"))
        if alert_is_relevant(
            item.get("risk_type") or "",
            alert_eligible=eligible,
            crop_context=crop,
            phenology=phenology,
        ):
            items.append(item)
    return {
        "land_id": land_id,
        "season_id": (summary.get("season") or {}).get("season_id") if summary.get("season") else season_id,
        "season": summary.get("season"),
        "crop_context": crop,
        "phenology": phenology,
        "items": items,
        "total": len(items),
    }
