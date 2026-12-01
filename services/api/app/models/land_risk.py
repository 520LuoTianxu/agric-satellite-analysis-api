"""地块风险第一期表。"""

from __future__ import annotations

import uuid
from datetime import date, datetime

from sqlalchemy import (
    Boolean,
    Date,
    DateTime,
    ForeignKey,
    Integer,
    String,
    Text,
    UniqueConstraint,
    func,
    text,
)
from sqlalchemy.dialects.postgresql import JSONB, UUID
from sqlalchemy.orm import Mapped, mapped_column

from app.models.tables import Base


class LandRiskInput(Base):
    __tablename__ = "land_risk_inputs"
    __table_args__ = (
        UniqueConstraint(
            "land_id",
            "source_type",
            "source_id",
            "source_version",
            name="land_risk_inputs_uniq",
        ),
    )

    id: Mapped[uuid.UUID] = mapped_column(
        UUID(as_uuid=True),
        primary_key=True,
        default=uuid.uuid4,
        server_default=text("uuid_generate_v4()"),
    )
    land_id: Mapped[str] = mapped_column(
        String(64), ForeignKey("land_parcels.land_id"), nullable=False
    )
    source_type: Mapped[str] = mapped_column(String(32), nullable=False)
    source_id: Mapped[str] = mapped_column(Text, nullable=False)
    source_version: Mapped[str] = mapped_column(Text, nullable=False)
    input_signature: Mapped[str] = mapped_column(Text, nullable=False)
    observed_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    available_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), nullable=False)
    payload = mapped_column(JSONB, nullable=False, default=dict)
    created_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), server_default=func.now()
    )


class LandRiskJob(Base):
    __tablename__ = "land_risk_jobs"
    __table_args__ = (
        UniqueConstraint(
            "land_id",
            "capability",
            "algorithm_version",
            "input_signature",
            name="land_risk_jobs_uniq",
        ),
    )

    id: Mapped[uuid.UUID] = mapped_column(
        UUID(as_uuid=True),
        primary_key=True,
        default=uuid.uuid4,
        server_default=text("uuid_generate_v4()"),
    )
    land_id: Mapped[str] = mapped_column(
        String(64), ForeignKey("land_parcels.land_id"), nullable=False
    )
    season_id: Mapped[str | None] = mapped_column(Text)
    capability: Mapped[str] = mapped_column(String(16), nullable=False)
    algorithm_version: Mapped[str] = mapped_column(Text, nullable=False)
    input_signature: Mapped[str] = mapped_column(Text, nullable=False)
    status: Mapped[str] = mapped_column(String(16), nullable=False, default="pending")
    available_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), nullable=False)
    attempts: Mapped[int] = mapped_column(Integer, nullable=False, default=0)
    last_error: Mapped[str | None] = mapped_column(Text)
    created_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), server_default=func.now()
    )
    updated_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), server_default=func.now()
    )
    completed_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))


class LandRiskSeasonSnapshot(Base):
    __tablename__ = "land_risk_season_snapshots"
    __table_args__ = (
        UniqueConstraint(
            "land_id",
            "season_id",
            "algorithm_version",
            "as_of",
            name="land_risk_season_current_uniq",
        ),
    )

    id: Mapped[uuid.UUID] = mapped_column(
        UUID(as_uuid=True),
        primary_key=True,
        default=uuid.uuid4,
        server_default=text("uuid_generate_v4()"),
    )
    land_id: Mapped[str] = mapped_column(
        String(64), ForeignKey("land_parcels.land_id"), nullable=False
    )
    season_id: Mapped[str] = mapped_column(Text, nullable=False)
    crop_label: Mapped[str | None] = mapped_column(Text)
    crop_confirmed: Mapped[bool] = mapped_column(Boolean, nullable=False, default=False)
    attribution_source: Mapped[str] = mapped_column(String(32), nullable=False)
    start_date: Mapped[date] = mapped_column(Date, nullable=False)
    end_date: Mapped[date | None] = mapped_column(Date)
    confidence: Mapped[str | None] = mapped_column(Text)
    windows = mapped_column(JSONB, nullable=False, default=list)
    algorithm_version: Mapped[str] = mapped_column(Text, nullable=False)
    as_of: Mapped[datetime] = mapped_column(DateTime(timezone=True), nullable=False)
    is_current: Mapped[bool] = mapped_column(Boolean, nullable=False, default=True)
    created_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), server_default=func.now()
    )


class LandRiskEvent(Base):
    __tablename__ = "land_risk_events"
    __table_args__ = (
        UniqueConstraint(
            "land_id",
            "season_id",
            "risk_type",
            "event_key",
            name="land_risk_events_uniq",
        ),
    )

    id: Mapped[uuid.UUID] = mapped_column(
        UUID(as_uuid=True),
        primary_key=True,
        default=uuid.uuid4,
        server_default=text("uuid_generate_v4()"),
    )
    land_id: Mapped[str] = mapped_column(
        String(64), ForeignKey("land_parcels.land_id"), nullable=False, index=True
    )
    season_id: Mapped[str] = mapped_column(Text, nullable=False)
    risk_type: Mapped[str] = mapped_column(String(32), nullable=False)
    event_key: Mapped[str] = mapped_column(Text, nullable=False)
    lifecycle: Mapped[str] = mapped_column(String(16), nullable=False)
    current_revision_id: Mapped[uuid.UUID | None] = mapped_column(UUID(as_uuid=True))
    first_observed_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    last_observed_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    created_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), server_default=func.now()
    )
    updated_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), server_default=func.now()
    )


class LandRiskRevision(Base):
    __tablename__ = "land_risk_revisions"
    __table_args__ = (
        UniqueConstraint("event_id", "revision_no", name="land_risk_revisions_uniq"),
    )

    id: Mapped[uuid.UUID] = mapped_column(
        UUID(as_uuid=True),
        primary_key=True,
        default=uuid.uuid4,
        server_default=text("uuid_generate_v4()"),
    )
    event_id: Mapped[uuid.UUID] = mapped_column(
        UUID(as_uuid=True),
        ForeignKey("land_risk_events.id", ondelete="CASCADE"),
        nullable=False,
        index=True,
    )
    revision_no: Mapped[int] = mapped_column(Integer, nullable=False)
    judgment_status: Mapped[str] = mapped_column(String(16), nullable=False)
    card_status: Mapped[str] = mapped_column(String(32), nullable=False)
    summary_text: Mapped[str] = mapped_column(Text, nullable=False)
    action_label: Mapped[str | None] = mapped_column(Text)
    action_kind: Mapped[str] = mapped_column(String(32), nullable=False, default="none")
    observed_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    available_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), nullable=False)
    evaluated_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), nullable=False)
    published_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    as_of: Mapped[datetime] = mapped_column(DateTime(timezone=True), nullable=False)
    algorithm_version: Mapped[str] = mapped_column(Text, nullable=False)
    input_version: Mapped[str] = mapped_column(Text, nullable=False)
    evidence = mapped_column(JSONB, nullable=False, default=dict)
    published: Mapped[bool] = mapped_column(Boolean, nullable=False, default=True)
    created_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), server_default=func.now()
    )


class LandRiskEvidenceScene(Base):
    __tablename__ = "land_risk_evidence_scenes"
    __table_args__ = (
        UniqueConstraint(
            "land_id",
            "source_type",
            "source_id",
            "source_version",
            name="land_risk_evidence_scenes_uniq",
        ),
    )

    id: Mapped[uuid.UUID] = mapped_column(
        UUID(as_uuid=True),
        primary_key=True,
        default=uuid.uuid4,
        server_default=text("uuid_generate_v4()"),
    )
    land_id: Mapped[str] = mapped_column(
        String(64), ForeignKey("land_parcels.land_id"), nullable=False
    )
    source_type: Mapped[str] = mapped_column(String(32), nullable=False)
    source_id: Mapped[str] = mapped_column(Text, nullable=False)
    source_version: Mapped[str] = mapped_column(Text, nullable=False)
    observed_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    available_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), nullable=False)
    evaluated_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), nullable=False)
    qualified: Mapped[bool] = mapped_column(Boolean, nullable=False)
    is_decloud: Mapped[bool] = mapped_column(Boolean, nullable=False, default=False)
    gap_days: Mapped[int | None] = mapped_column(Integer)
    quality = mapped_column(JSONB, nullable=False, default=dict)
    created_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), server_default=func.now()
    )
