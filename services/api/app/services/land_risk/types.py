"""第一期规则使用的结构化观测，不绑定数据库。"""

from __future__ import annotations

from dataclasses import dataclass, field
from datetime import date, datetime
from typing import Any


@dataclass(frozen=True)
class QualityInput:
    source_id: str
    source_type: str
    source_version: str = "1"
    observed_at: datetime | None = None
    available_at: datetime | None = None
    valid_fraction: float | None = None
    cloud_fraction: float | None = None
    mixed_pixel_fraction: float | None = None
    is_decloud: bool = False
    gap_days: int | None = None
    has_clear_anchors: bool = False


@dataclass(frozen=True)
class FieldObservation:
    """一次地块级合格或待审观测。"""

    date: date
    source_id: str
    source_type: str
    source_version: str = "1"
    # 同一次卫星过境的不同产品版本只能提供一次独立证据。
    acquisition_id: str | None = None
    observed_at: datetime | None = None
    available_at: datetime | None = None
    median: float | None = None
    p10: float | None = None
    valid_fraction: float | None = None
    valid_area_ha: float | None = None
    is_decloud: bool = False
    qualified: bool = False
    # 对照。same_crop 为假时不得当作同作物基线，也不能用来断言返青早晚。
    reference_median: float | None = None
    reference_same_crop: bool = False
    reference_sample_n: int | None = None
    # 可定位偏低斑块；没有几何就只做地块级结论。
    patch_area_ha: float | None = None
    patch_geojson: dict[str, Any] | None = None
    patch_label: str | None = None
    common_coverage_fraction: float | None = None


@dataclass(frozen=True)
class PlantingRecord:
    crop: str | None
    sow_date: date | None
    harvest_date: date | None
    source: str = "record"
    season_id: str | None = None


@dataclass(frozen=True)
class OpticalWindow:
    start: date
    end: date
    peak: date | None = None
    valley: date | None = None
    amplitude: float | None = None


@dataclass(frozen=True)
class RainWindow:
    start: date
    end: date
    amount_mm: float | None = None


@dataclass
class SeasonWindow:
    season_id: str
    start: date
    end: date | None
    crop_label: str | None
    crop_confirmed: bool
    attribution_source: str
    confidence: str
    note: str | None = None
    extras: dict[str, Any] = field(default_factory=dict)
