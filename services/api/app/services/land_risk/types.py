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
    # 仅内存中的入库计算保留像元掩膜，评估选定比较影像后再计算重合度。
    stored_patch_mask: dict[str, Any] | None = None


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


@dataclass(frozen=True)
class ZoneMidpoint:
    zone: str
    midpoint_date: date | None
    delta_days: int | None = None


@dataclass(frozen=True)
class GreenupInput:
    """能力 03：遥感增绿中点，不是农学返青日。"""

    midpoint_date: date | None
    midpoint_uncertainty_days: float | None = None
    winter_platform_date: date | None = None
    winter_platform_value: float | None = None
    spring_obs_count: int = 0
    zone_midpoints: tuple[ZoneMidpoint, ...] = ()
    ring_used_for_timing: bool = False
    crop_label: str | None = None
    season_id: str | None = None
    available_at: datetime | None = None


@dataclass(frozen=True)
class EmergenceInput:
    """能力 05：出苗后缺绿斑。无播种日不得编缺苗面积。"""

    sow_date: date | None = None
    window_start: date | None = None
    window_end: date | None = None
    window_estimated: bool = False
    field_greened: bool = False
    field_median: float | None = None
    index_name: str = "savi"
    patch_area_ha: float | None = None
    patch_geojson: dict[str, Any] | None = None
    patch_label: str | None = None
    persistent: bool = False
    obs_count: int = 0
    date: date | None = None
    available_at: datetime | None = None


@dataclass(frozen=True)
class FingerprintInput:
    """能力 06：多年条带指纹。可比较季不足 3 个时不生成图层。"""

    comparable_seasons: int = 0
    ratio_threshold: float = 0.75
    core_area_ha: float | None = None
    core_fraction: float | None = None
    geojson: dict[str, Any] | None = None
    season_kind: str | None = None
    season_ids: tuple[str, ...] = ()
    available_at: datetime | None = None


@dataclass(frozen=True)
class PondingInput:
    """能力 08/09：雨后滞水及附在同一事件上的退水恢复。"""

    rain_start: date
    rain_end: date
    amount_mm: float | None = None
    peak_mm: float | None = None
    days_since_rain: int | None = None
    has_qualified_optical_within_7d: bool | None = None
    optical_date: date | None = None
    mndwi_median: float | None = None
    mndwi_water_fraction: float | None = None
    s1_pre_date: date | None = None
    s1_post_date: date | None = None
    s1_pre_vv_db: float | None = None
    s1_post_vv_db: float | None = None
    s1_same_orbit: bool = False
    inundation_confirmed: bool = False
    inundation_area_ha: float | None = None
    inundation_geojson: dict[str, Any] | None = None
    receding_observed: bool = False
    recovery_slope: float | None = None
    recovery_date: date | None = None
    available_at: datetime | None = None


@dataclass(frozen=True)
class MoistureInput:
    """能力 11：冠层水分指数偏离，不断言根区缺水。"""

    date: date
    ndmi: float | None = None
    ndvi: float | None = None
    ndmi_residual: float | None = None
    precip_minus_et0_15d: float | None = None
    independent_obs_count: int = 1
    has_irrigation_record: bool = False
    available_at: datetime | None = None


@dataclass(frozen=True)
class WindEventInput:
    """能力 13：风后倒伏核查。不能排除物候则保持待核实。"""

    wind_date: date
    gust_ms: float | None = None
    pre_date: date | None = None
    post_date: date | None = None
    optical_delta: float | None = None
    s1_pre_date: date | None = None
    s1_post_date: date | None = None
    s1_same_orbit: bool = False
    s1_delta_db: float | None = None
    phenology_excluded: bool = False
    in_season: bool = True
    has_post_image: bool = False
    available_at: datetime | None = None
