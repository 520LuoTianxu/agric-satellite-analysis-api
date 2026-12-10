"""Pydantic schemas - monitoring, alerts, scouting, jobs, share links."""

from __future__ import annotations

import uuid
from datetime import date, datetime
from typing import Any, Literal

from pydantic import BaseModel, field_validator


# ── Index Type ───────────────────────────────────────────────────────

IndexType = Literal["ndvi", "evi", "savi", "ndwi", "ndmi", "ndre", "cire", "mndwi"]


# ── Raster / NDVI Layers ─────────────────────────────────────────────


class RasterLayerOut(BaseModel):
    id: uuid.UUID
    land_id: str
    layer_type: str
    satellite: str
    date: date
    cog_uri: str
    tile_url: str | None = None
    min: float | None = None
    max: float | None = None
    params_json: dict[str, Any] | None = None
    provenance_json: dict[str, Any] | None = None
    created_at: datetime

    model_config = {"from_attributes": True}


# ── Field Stats ──────────────────────────────────────────────────────


class FieldStatOut(BaseModel):
    id: uuid.UUID
    land_id: str
    date: date
    mean: float | None = None
    median: float | None = None
    min: float | None = None
    max: float | None = None
    p10: float | None = None
    p90: float | None = None
    stddev: float | None = None
    quality_score: float | None = None
    quality_score_method: str | None = None
    created_at: datetime
    cloud_cover: float | None = None
    decloud_quality: str | None = None
    decloud_reasons: list[str] | None = None
    product_source: str | None = None
    scene_id: str | None = None

    model_config = {"from_attributes": True}


# ── Jobs ─────────────────────────────────────────────────────────────


class JobCreateNDVI(BaseModel):
    date_from: date
    date_to: date


class JobCreateIndex(BaseModel):
    """Generalized job creation for any vegetation index."""

    index_type: IndexType
    date_from: date
    date_to: date
    savi_l: float | None = None  # only for SAVI, default 0.5

    @field_validator("savi_l")
    @classmethod
    def validate_savi_l(cls, v, info):
        if v is not None and info.data.get("index_type") != "savi":
            raise ValueError("savi_l is only valid when index_type is 'savi'")
        if v is not None and not (0.0 <= v <= 1.0):
            raise ValueError("savi_l must be between 0.0 and 1.0")
        return v


class JobOut(BaseModel):
    id: uuid.UUID
    land_id: str | None = None
    type: str
    status: str
    progress_json: dict[str, Any] | None = None
    error: str | None = None
    created_at: datetime
    started_at: datetime | None = None
    finished_at: datetime | None = None

    model_config = {"from_attributes": True}


# ── Alerts ───────────────────────────────────────────────────────────


class AlertSummaryOut(BaseModel):
    """当前基地未关闭统计及本人未读统计，均不受列表分页、筛选影响。"""

    open_total: int = 0
    unread_total: int = 0
    high: int = 0
    medium: int = 0
    low: int = 0


class AlertOut(BaseModel):
    id: uuid.UUID
    land_id: str
    date: date
    severity: str
    rule_name: str
    rule_params_json: dict[str, Any] | None = None
    index_type: str | None = None
    message: str
    status: str
    weather_context: dict[str, Any] | None = None
    soil_context: dict[str, Any] | None = None
    created_at: datetime
    # 只在提供基地和账号上下文的预警接口填充；公开分享不暴露个人阅读状态。
    is_read: bool | None = None
    read_at: datetime | None = None

    # Resolved by an outer join at query time, never stored on the alert row.
    # The canonical parcel name is read directly from land_parcels.
    land_name: str | None = None
    farm_id: str | None = None
    farm_name: str | None = None
    # 风险事件深链，来自 rule_params_json，不是 alerts 表新列。
    season_id: str | None = None
    risk_id: str | None = None

    model_config = {"from_attributes": True}


class AlertUpdate(BaseModel):
    status: str  # open | closed


class AlertReadResult(BaseModel):
    marked_count: int


# ── Scouting ─────────────────────────────────────────────────────────


class ScoutingCreate(BaseModel):
    geom_point: dict[str, Any]  # GeoJSON Point
    title: str
    note: str | None = None
    tags: list[str] | None = None
    photo_uri: str | None = None
    alert_id: uuid.UUID | None = None


class ScoutingUpdate(BaseModel):
    title: str | None = None
    note: str | None = None
    tags: list[str] | None = None


class ScoutingOut(BaseModel):
    id: uuid.UUID
    land_id: str
    alert_id: uuid.UUID | None = None
    geom_point: dict[str, Any] | None = None
    title: str
    note: str | None = None
    tags: list[str] | None = None
    photo_uri: str | None = None
    weather_snapshot: dict[str, Any] | None = None
    created_by: uuid.UUID | None = None
    created_at: datetime

    model_config = {"from_attributes": True}


# ── Share Links ──────────────────────────────────────────────────────


class ShareCreate(BaseModel):
    scope: str = "field_report"
    expires_in_days: int | None = 30  # 7, 30, or None (never)


class ShareOut(BaseModel):
    id: uuid.UUID
    land_id: str
    token: str
    scope: str
    expires_at: datetime | None = None
    created_at: datetime

    model_config = {"from_attributes": True}


class ShareStatPoint(BaseModel):
    """Time-series point for share charts (classic FieldStat or agri averages)."""

    date: date
    mean: float | None = None
    median: float | None = None
    min: float | None = None
    max: float | None = None
    p10: float | None = None
    p90: float | None = None
    stddev: float | None = None
    quality_score: float | None = None
    quality_score_method: str | None = None
    id: uuid.UUID | None = None
    land_id: str | None = None
    created_at: datetime | None = None
    cloud_cover: float | None = None
    decloud_quality: str | None = None
    decloud_reasons: list[str] | None = None
    product_source: str | None = None
    scene_id: str | None = None
    clear_frac: float | None = None

    model_config = {"from_attributes": True}


class ShareReportOut(BaseModel):
    """Public share link data - no auth required."""

    field: dict[str, Any]
    latest_layer: RasterLayerOut | None = None
    layers_by_type: dict[str, RasterLayerOut] = {}
    available_index_types: list[str] = []
    stats: list[ShareStatPoint] = []
    stats_by_type: dict[str, list[ShareStatPoint]] = {}
    alerts: list[AlertOut] = []
    scouting: list[ScoutingOut] = []
    weather_summary: dict[str, Any] | None = None
    weather_data: list[dict[str, Any]] = []
    soil_summary: dict[str, Any] | None = None
    # 遥感统计与图层都属于同一张规范地块表，不再区分旧字段链路。
    rs_source: Literal["agri"] | None = None
    agri_heatmap_available: bool = False


# ── Presigned Upload ─────────────────────────────────────────────────


class PresignedUploadRequest(BaseModel):
    filename: str
    content_type: str = "image/jpeg"


class PresignedUploadOut(BaseModel):
    upload_url: str
    object_key: str


# ── Audit Events ─────────────────────────────────────────────────────


class AuditEventOut(BaseModel):
    id: uuid.UUID
    user_id: uuid.UUID | None = None
    event_type: str
    metadata_json: dict[str, Any] | None = None
    created_at: datetime

    model_config = {"from_attributes": True}
