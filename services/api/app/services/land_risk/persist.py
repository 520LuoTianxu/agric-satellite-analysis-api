"""把已发布结果写入数据库。迟到影像只追加修订，不改已发布审计字段。"""

from __future__ import annotations

from datetime import date, datetime, timezone
from typing import Any
from uuid import UUID, uuid4

from sqlalchemy import select
from sqlalchemy.orm import Session

from app.models.land_risk import (
    LandRiskEvent,
    LandRiskEvidenceScene,
    LandRiskInput,
    LandRiskJob,
    LandRiskRevision,
    LandRiskSeasonSnapshot,
)
from app.models.tables import LandParcel
from app.services.land_risk import copy as risk_copy
from app.services.land_risk.constants import (
    ACTION_COMPARE_PATCHES,
    ACTION_NONE,
    ALGORITHM_VERSION,
    CAP_BUNDLE,
    CARD_WAITING_INPUT,
    RISK_PATCH_EXPANSION,
    RISK_SEASON_STATUS,
)


def parse_time(value: str | datetime | None) -> datetime | None:
    if value is None:
        return None
    if isinstance(value, datetime):
        return value if value.tzinfo else value.replace(tzinfo=timezone.utc)
    text = value.replace("Z", "+00:00")
    parsed = datetime.fromisoformat(text)
    return parsed if parsed.tzinfo else parsed.replace(tzinfo=timezone.utc)


def append_revision(
    existing: list[dict[str, Any]], incoming: dict[str, Any]
) -> tuple[dict[str, Any] | None, list[dict[str, Any]]]:
    """在已发布修订后追加新修订；已发布行的 published_at / as_of 不得改写。

    返回 (新修订或 None, 全部修订的只读视图)。相同输入版本且内容未变则跳过。
    """
    frozen = [dict(row) for row in existing]
    if frozen:
        last = frozen[-1]
        # 采集时间、判断级别和证据都可能变化，即使首屏文案相同也需要新修订。
        fields = (
            "input_version",
            "algorithm_version",
            "judgment_status",
            "card_status",
            "summary_text",
            "action_kind",
            "action_label",
            "observed_at",
            "as_of",
            "evidence",
        )
        if all(last.get(key) == incoming.get(key) for key in fields):
            return None, frozen
        revision_no = int(last["revision_no"]) + 1
    else:
        revision_no = 1
    new_row = dict(incoming)
    new_row["revision_no"] = revision_no
    new_row.setdefault("id", str(uuid4()))
    new_row["published"] = True
    return new_row, frozen + [new_row]



def _insert(model, session: Session):
    """按方言选择 upsert，测试库可用 SQLite，生产仍走 PostgreSQL。"""
    dialect = session.get_bind().dialect.name
    if dialect == "sqlite":
        from sqlalchemy.dialects.sqlite import insert as dialect_insert
    else:
        from sqlalchemy.dialects.postgresql import insert as dialect_insert
    return dialect_insert(model)


def _on_conflict_do_nothing(stmt, session: Session, *, constraint: str, index_elements: list[str]):
    if session.get_bind().dialect.name == "sqlite":
        return stmt.on_conflict_do_nothing(index_elements=index_elements)
    return stmt.on_conflict_do_nothing(constraint=constraint)


def _on_conflict_do_update(
    stmt, session: Session, *, constraint: str, index_elements: list[str], set_: dict
):
    if session.get_bind().dialect.name == "sqlite":
        return stmt.on_conflict_do_update(index_elements=index_elements, set_=set_)
    return stmt.on_conflict_do_update(constraint=constraint, set_=set_)


def _result_has_observation_evidence(result: dict[str, Any]) -> bool:
    if result.get("observed_at") or result.get("evidence_scenes"):
        return True
    for event in result.get("events") or []:
        revision = event.get("revision") or {}
        if revision.get("observed_at"):
            return True
        evidence = revision.get("evidence") or {}
        if evidence.get("scenes"):
            return True
    return False


def _season_has_observation_evidence(
    session: Session, land_id: str, season_id: str
) -> bool:
    rows = session.scalars(
        select(LandRiskRevision)
        .join(LandRiskEvent, LandRiskEvent.current_revision_id == LandRiskRevision.id)
        .where(
            LandRiskEvent.land_id == land_id,
            LandRiskEvent.season_id == season_id,
            LandRiskRevision.published.is_(True),
        )
    ).all()
    for revision in rows:
        if revision.observed_at:
            return True
        evidence = revision.evidence or {}
        if evidence.get("scenes"):
            return True
    return False


def _should_keep_existing_section(session: Session, result: dict[str, Any]) -> bool:
    """空包或没有观测证据的评估，不得覆盖已有观测的已发布截面。"""
    if _result_has_observation_evidence(result):
        return False
    season_id = result.get("season_id") or "unknown"
    return _season_has_observation_evidence(session, result["land_id"], season_id)


def _aware(value: datetime | None) -> datetime | None:
    if value is None:
        return None
    return value if value.tzinfo else value.replace(tzinfo=timezone.utc)


def persist_bundle(session: Session, result: dict[str, Any]) -> dict[str, Any]:
    """幂等写入评估结果。同一事件只追加修订。"""
    land_id = result["land_id"]
    now = datetime.now(timezone.utc)
    # 同地块的常规入库和内部补算共用事务锁，保证快照和事件版本按顺序写入。
    if (
        session.scalar(
            select(LandParcel.land_id)
            .where(LandParcel.land_id == land_id, LandParcel.deleted_at.is_(None))
            .with_for_update()
        )
        is None
    ):
        raise ValueError("地块不存在")
    if _should_keep_existing_section(session, result):
        return {"land_id": land_id, "events": [], "status": "kept_existing"}
    if not _upsert_job(session, result, now):
        return {"land_id": land_id, "events": [], "status": "duplicate"}
    _upsert_scenes(session, land_id, result)
    _upsert_seasons(session, result)
    _retain_last_patch_replay(session, result)
    written = []
    for event_doc in result.get("events") or []:
        written.append(_upsert_event(session, event_doc, now))
    session.flush()
    return {"land_id": land_id, "events": written, "status": "published"}


def _retain_last_patch_replay(session: Session, result: dict[str, Any]) -> None:
    """重算缺少空间对照时，保留同一事件最近一次已发布的有效回放。"""
    replay = result.get("patch_replay")
    if replay is None or replay.get("replay_ok"):
        return
    events = {event["risk_type"]: event for event in result["events"]}
    patch = events.get(RISK_PATCH_EXPANSION)
    if patch is None:
        return
    current = session.scalar(
        select(LandRiskRevision)
        .join(LandRiskEvent, LandRiskEvent.current_revision_id == LandRiskRevision.id)
        .where(
            LandRiskEvent.land_id == patch["land_id"],
            LandRiskEvent.season_id == patch["season_id"],
            LandRiskEvent.risk_type == RISK_PATCH_EXPANSION,
            LandRiskEvent.event_key == patch["event_key"],
            LandRiskRevision.published.is_(True),
            LandRiskRevision.as_of <= parse_time(result["as_of"]),
        )
    )
    # 旧版可能使用了其他影像对的 IoU，不能把旧证据保留为新结论。
    if current is None or current.algorithm_version != result["algorithm_version"]:
        return
    evidence = current.evidence or {}
    previous = evidence.get("patch_replay") or {}
    if not previous.get("replay_ok"):
        return

    # 回放日期、面积和几何仍来自同一版有效证据；新观测只改变等待状态。
    retained = {
        **previous,
        "awaiting_update": True,
        "card_status": CARD_WAITING_INPUT,
        "pending_reason": replay.get("reason"),
        "evidence_as_of": previous.get("evidence_as_of") or current.as_of.isoformat(),
    }
    replay_copy = risk_copy.patch_replay_copy(retained)
    observed_at = current.observed_at.isoformat() if current.observed_at else None
    patch["revision"].update(
        judgment_status=current.judgment_status,
        card_status=CARD_WAITING_INPUT,
        summary_text=replay_copy["summary"],
        action_kind=replay_copy["action_kind"],
        action_label=replay_copy["action_label"],
        observed_at=observed_at,
        evidence={**evidence, "patch_replay": retained},
    )
    result["patch_replay"] = retained
    headline = result["headline"]
    if headline["action_kind"] == ACTION_NONE:
        # 当前有独立动作时留给当前结论；上次回放仍可从历史打开。
        headline.update(
            summary=f"{headline['summary']}。{replay_copy['summary']}",
            action_kind=ACTION_COMPARE_PATCHES,
            action_label=replay_copy["action_label"],
            observed_label=replay_copy["observed_label"],
        )
        revision = events[RISK_SEASON_STATUS]["revision"]
        revision.update(
            summary_text=headline["summary"],
            action_kind=headline["action_kind"],
            action_label=headline["action_label"],
            observed_at=observed_at,
        )
        revision["evidence"].update(headline=headline, patch_replay=retained)


def _upsert_job(session: Session, result: dict[str, Any], now: datetime) -> bool:
    signature = result.get("input_signature") or result["input_version"]
    row = session.scalar(
        select(LandRiskJob).where(
            LandRiskJob.land_id == result["land_id"],
            LandRiskJob.capability == CAP_BUNDLE,
            LandRiskJob.algorithm_version == ALGORITHM_VERSION,
            LandRiskJob.input_signature == signature,
        )
    )
    if row is None:
        row = LandRiskJob(
            id=uuid4(),
            land_id=result["land_id"],
            season_id=result.get("season_id"),
            capability=CAP_BUNDLE,
            algorithm_version=ALGORITHM_VERSION,
            input_signature=signature,
            status="completed",
            available_at=parse_time(result["available_at"]) or now,
            attempts=1,
            completed_at=now,
            updated_at=now,
        )
        session.add(row)
        return True
    return False


def _upsert_scenes(session: Session, land_id: str, result: dict[str, Any]) -> None:
    for scene in result.get("evidence_scenes") or []:
        row = session.scalar(
            select(LandRiskEvidenceScene).where(
                LandRiskEvidenceScene.land_id == land_id,
                LandRiskEvidenceScene.source_type == scene["source_type"],
                LandRiskEvidenceScene.source_id == scene["source_id"],
                LandRiskEvidenceScene.source_version == scene["source_version"],
            )
        )
        values = dict(
            observed_at=parse_time(scene.get("observed_at")),
            available_at=parse_time(scene.get("available_at"))
            or parse_time(result["available_at"]),
            evaluated_at=parse_time(result["evaluated_at"]),
            qualified=bool(scene.get("qualified")),
            is_decloud=bool(scene.get("is_decloud")),
            gap_days=scene.get("gap_days"),
            quality=scene,
        )
        if row is None:
            session.add(
                LandRiskEvidenceScene(
                    land_id=land_id,
                    **values,
                    **{
                        "source_type": scene["source_type"],
                        "source_id": scene["source_id"],
                        "source_version": scene["source_version"],
                    },
                )
            )
        else:
            for key, value in values.items():
                setattr(row, key, value)


def _upsert_seasons(session: Session, result: dict[str, Any]) -> None:
    attribution = result.get("attribution") or {}
    windows = attribution.get("windows") or []
    if not windows:
        return
    as_of = parse_time(result["as_of"])
    land_id = result["land_id"]
    existing = session.scalars(
        select(LandRiskSeasonSnapshot).where(
            LandRiskSeasonSnapshot.land_id == land_id,
            LandRiskSeasonSnapshot.is_current.is_(True),
        )
    ).all()
    latest_cutoff = max((row.as_of for row in existing), default=None)
    is_current = latest_cutoff is None or _aware(as_of) >= _aware(latest_cutoff)
    if is_current:
        for row in existing:
            row.is_current = False
        session.flush()

    for item in windows:
        stmt = _insert(LandRiskSeasonSnapshot, session).values(
            id=uuid4(),
            land_id=land_id,
            season_id=item["season_id"],
            crop_label=item.get("crop_label"),
            crop_confirmed=bool(item.get("crop_confirmed")),
            attribution_source=item["attribution_source"],
            start_date=date.fromisoformat(item["start_date"]),
            end_date=date.fromisoformat(item["end_date"])
            if item.get("end_date")
            else None,
            confidence=item.get("confidence"),
            windows=windows,
            algorithm_version=ALGORITHM_VERSION,
            as_of=as_of,
            is_current=is_current,
        )
        # 相同截止点的迟到资料可刷新作季快照，事件的发布审计仍由独立修订保存。
        session.execute(
            _on_conflict_do_update(
                stmt,
                session,
                constraint="land_risk_season_current_uniq",
                index_elements=["land_id", "season_id", "algorithm_version", "as_of"],
                set_={
                    name: getattr(stmt.excluded, name)
                    for name in (
                        "crop_label",
                        "crop_confirmed",
                        "attribution_source",
                        "start_date",
                        "end_date",
                        "confidence",
                        "windows",
                        "is_current",
                    )
                },
            )
        )


def _upsert_event(session: Session, event_doc: dict[str, Any], now: datetime) -> dict:
    row = session.scalar(
        select(LandRiskEvent).where(
            LandRiskEvent.land_id == event_doc["land_id"],
            LandRiskEvent.season_id == event_doc["season_id"],
            LandRiskEvent.risk_type == event_doc["risk_type"],
            LandRiskEvent.event_key == event_doc["event_key"],
        )
    )
    incoming = event_doc["revision"]
    current = (
        session.get(LandRiskRevision, row.current_revision_id)
        if row and row.current_revision_id
        else None
    )
    if row is None:
        event_id = UUID(event_doc["id"]) if event_doc.get("id") else uuid4()
        row = LandRiskEvent(
            id=event_id,
            land_id=event_doc["land_id"],
            season_id=event_doc["season_id"],
            risk_type=event_doc["risk_type"],
            event_key=event_doc["event_key"],
            lifecycle=event_doc["lifecycle"],
            first_observed_at=parse_time(incoming.get("observed_at")),
            last_observed_at=parse_time(incoming.get("observed_at")),
            created_at=now,
            updated_at=now,
        )
        session.add(row)
        session.flush()
        existing_revs: list[dict[str, Any]] = []
    else:
        existing_revs = [
            {
                "id": str(rev.id),
                "revision_no": rev.revision_no,
                "input_version": rev.input_version,
                "algorithm_version": rev.algorithm_version,
                "card_status": rev.card_status,
                "summary_text": rev.summary_text,
                "published_at": rev.published_at.isoformat()
                if rev.published_at
                else None,
                "as_of": rev.as_of.isoformat() if rev.as_of else None,
                "judgment_status": rev.judgment_status,
                "action_kind": rev.action_kind,
                "action_label": rev.action_label,
                "observed_at": rev.observed_at.isoformat() if rev.observed_at else None,
                "evidence": rev.evidence,
            }
            for rev in session.scalars(
                select(LandRiskRevision)
                .where(LandRiskRevision.event_id == row.id)
                .order_by(LandRiskRevision.revision_no)
            ).all()
        ]
    new_rev, _all = append_revision(existing_revs, incoming)
    if new_rev is None:
        return {"event_id": str(row.id), "revision_appended": False}
    # 已发布审计字段保持 incoming 中的 published_at；旧行不会被更新。
    revision = LandRiskRevision(
        id=UUID(new_rev["id"]) if isinstance(new_rev["id"], str) else new_rev["id"],
        event_id=row.id,
        revision_no=new_rev["revision_no"],
        judgment_status=incoming["judgment_status"],
        card_status=incoming["card_status"],
        summary_text=incoming["summary_text"],
        action_label=incoming.get("action_label"),
        action_kind=incoming.get("action_kind") or "none",
        observed_at=parse_time(incoming.get("observed_at")),
        available_at=parse_time(incoming["available_at"]) or now,
        evaluated_at=parse_time(incoming["evaluated_at"]) or now,
        published_at=parse_time(incoming.get("published_at")) or now,
        as_of=parse_time(incoming["as_of"]) or now,
        algorithm_version=incoming["algorithm_version"],
        input_version=incoming["input_version"],
        evidence=incoming.get("evidence") or {},
        published=True,
    )
    session.add(revision)
    session.flush()
    # 旧截面的回放可以写审计，页面指针只能指向同截面或更新的版本。
    if current is None or _aware(revision.as_of) >= _aware(current.as_of):
        row.current_revision_id = revision.id
        row.lifecycle = event_doc["lifecycle"]
        row.updated_at = now
        if revision.observed_at:
            row.last_observed_at = revision.observed_at
            if (
                row.first_observed_at is None
                or revision.observed_at < row.first_observed_at
            ):
                row.first_observed_at = revision.observed_at
    return {
        "event_id": str(row.id),
        "revision_id": str(revision.id),
        "revision_no": revision.revision_no,
        "revision_appended": True,
    }


def register_input(
    session: Session,
    *,
    land_id: str,
    source_type: str,
    source_id: str,
    source_version: str,
    input_signature: str,
    observed_at: datetime | None,
    available_at: datetime,
    payload: dict[str, Any],
) -> None:
    session.execute(
        _on_conflict_do_nothing(
            _insert(LandRiskInput, session).values(
                id=uuid4(),
                land_id=land_id,
                source_type=source_type,
                source_id=source_id,
                source_version=source_version,
                input_signature=input_signature,
                observed_at=observed_at,
                available_at=available_at,
                payload=payload,
            ),
            session,
            constraint="land_risk_inputs_uniq",
            index_elements=[
                "land_id",
                "source_type",
                "source_id",
                "source_version",
            ],
        )
    )
