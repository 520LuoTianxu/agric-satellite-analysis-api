"""Turn stored scene and weather rows into biweekly report inputs.

Pure mapping: no database, no network. The API applies it to rows read from
``agric_satellite.parcel_scene_products`` and ``agric_satellite.weather_daily``;
offline tooling applies it to exported rows, so both mark the same scenes as
usable and give the same exclusion reason.

光学观测采用规则：哨兵二号、地块云量（缺失时用整景云量）不超过 30%、至少有一个指数值。
缺测保持 None，不写成 0。
"""

from __future__ import annotations

from typing import Any

OPTICAL_CLOUD_LIMIT_PCT = 30.0
OPTICAL_INDEX_COLUMNS = ("ndvi_avg", "evi_avg", "ndre_avg", "ndmi_avg")
# NDVI 突降又回升规则找窗口外邻居时，本期窗口前后各延伸的天数（接口机与离线出报一致）。
OPTICAL_NEIGHBOR_CONTEXT_DAYS = 60


def as_day(value: Any) -> str:
    raw = value.isoformat() if hasattr(value, "isoformat") else str(value)
    return raw[:10]


def as_sensor(value: Any) -> str:
    return str(value or "").strip().upper()


def as_float(value: Any) -> float | None:
    if value is None:
        return None
    try:
        return float(value)
    except (TypeError, ValueError):
        return None


def eligible_optical(row: dict[str, Any]) -> bool:
    if as_sensor(row.get("sensor")) != "S2":
        return False
    cloud = row.get("parcel_cloud_cover_pct")
    if cloud is None:
        cloud = row.get("cloud_cover")
    try:
        if cloud is not None and float(cloud) > OPTICAL_CLOUD_LIMIT_PCT:
            return False
    except (TypeError, ValueError):
        return False
    return any(row.get(key) is not None for key in OPTICAL_INDEX_COLUMNS)


def exclusion_reason(row: dict[str, Any]) -> str | None:
    """为什么一景光学影像未被采用；雷达景不属于光学剔除，返回None。"""
    if as_sensor(row.get("sensor")) != "S2":
        return None
    cloud = row.get("parcel_cloud_cover_pct")
    if cloud is None:
        cloud = row.get("cloud_cover")
    try:
        if cloud is not None and float(cloud) > OPTICAL_CLOUD_LIMIT_PCT:
            return "cloud_over_limit"
    except (TypeError, ValueError):
        return "cloud_unreadable"
    return "no_index_values"


def to_observation(
    row: dict[str, Any], *, source: str = "parcel_scene_products"
) -> dict[str, Any]:
    date_s = as_day(row["date"])
    sensor = as_sensor(row.get("sensor"))
    eligible = eligible_optical({**row, "sensor": sensor})
    ndvi = as_float(row.get("ndvi_avg"))
    evi = as_float(row.get("evi_avg"))
    ndre = as_float(row.get("ndre_avg"))
    ndmi = as_float(row.get("ndmi_avg"))
    return {
        "date": date_s,
        "sensor": sensor,
        "scene_id": row.get("scene_id"),
        "quality_status": "eligible_descriptive" if eligible else "excluded",
        "exclusion_reason": None if eligible else exclusion_reason({**row, "sensor": sensor}),
        # 云量随观测一并下发，报告据此说明数据质量；缺测保持None，不写成0。
        "cloud_cover": as_float(row.get("cloud_cover")),
        "parcel_cloud_cover_pct": as_float(row.get("parcel_cloud_cover_pct")),
        "ndvi_avg": ndvi,
        "evi_avg": evi,
        "ndre_avg": ndre,
        "ndmi_avg": ndmi,
        "metrics": {
            "ndvi": ndvi,
            "evi": evi,
            "ndre": ndre,
            "ndmi": ndmi,
            "vv": as_float(row.get("vv_avg")),
            "vh": as_float(row.get("vh_avg")),
        },
        "source": source,
    }


def eligible_observations(rows: list[dict] | None) -> list[dict]:
    if not rows:
        return []
    return [row for row in rows if row.get("quality_status") == "eligible_descriptive"]


def radar_count(rows: list[dict] | None) -> int:
    if not rows:
        return 0
    return sum(1 for row in rows if as_sensor(row.get("sensor")) == "S1")


def to_radar_observation(row: dict[str, Any]) -> dict[str, Any] | None:
    """把一景哨兵一号收成积水规则要的回波和定标字段，不带像元。

    相对轨道优先用已写入的值，缺了再从产品号解析，避免升降轨被当成同一组。
    """
    sensor = as_sensor(row.get("sensor"))
    if sensor and sensor != "S1":
        return None
    if not row.get("date"):
        return None
    day = as_day(row["date"])
    if len(day) < 10:
        return None
    from agric_satellite_analysis_common.agri_classify import parse_s1_relative_orbit

    scene_id = row.get("scene_id")
    metrics = row.get("metrics") if isinstance(row.get("metrics"), dict) else {}
    vv = as_float(row.get("vv"))
    if vv is None:
        vv = as_float(row.get("vv_avg"))
    if vv is None:
        vv = as_float(metrics.get("vv"))
    vh = as_float(row.get("vh"))
    if vh is None:
        vh = as_float(row.get("vh_avg"))
    if vh is None:
        vh = as_float(metrics.get("vh"))
    platform = str(row.get("platform") or "").strip() or None
    return {
        "date": day,
        "scene_id": scene_id,
        "stac_item_id": row.get("stac_item_id"),
        "relative_orbit": parse_s1_relative_orbit(scene_id, row.get("relative_orbit")),
        "platform": platform,
        "vv": vv,
        "vh": vh,
        "processing_version": str(row.get("processing_version") or "").strip() or None,
        "calibration_epoch": str(row.get("calibration_epoch") or "").strip() or None,
        "calibration_method": str(row.get("calibration_method") or "").strip() or None,
        "calibration_scale": as_float(row.get("calibration_scale")),
        "acquisition_datetime": row.get("acquisition_datetime") or None,
    }


def weather_row(row: dict[str, Any]) -> dict[str, Any]:
    """One ``weather_daily`` row in the shape the report reads."""

    def num(key: str):
        return as_float(row.get(key))

    return {
        "date": as_day(row["date"]),
        "min_c": num("temperature_2m_min"),
        "max_c": num("temperature_2m_max"),
        "precipitation_mm": num("precipitation_sum"),
        "et0_mm": num("et0_fao_mm"),
    }


def biweekly_ndvi_reliable(row: dict[str, Any]) -> bool:
    """双周报口径下可作 NDVI 可靠邻居的光学观测。

    与报告采用规则一致：已换算的观测看 quality_status == eligible_descriptive；
    原始景行用 eligible_optical（哨兵二号、地块云量缺失时用整景云量、不超过 30%、有指数值）。
    双周报没有「地块像素晴空 >= 80%」例外，这里也不加。
    """
    status = row.get("quality_status")
    if status is not None:
        if status != "eligible_descriptive":
            return False
        sensor = as_sensor(row.get("sensor"))
        return sensor in ("", "S2")
    return eligible_optical(row)


def biweekly_ndvi_dip_dates(
    *row_groups: list[dict[str, Any]] | None,
) -> set[str]:
    """NDVI 突降又回升日期，邻居可来自本期窗口之外。

    各组按时间合并；同一天的采用判断见 ndvi_dip.daily_ndvi_series。
    """
    from agric_satellite_analysis_common.ndvi_dip import (
        ndvi_dip_rebound_dates_from_rows,
    )

    rows: list[dict[str, Any]] = []
    for group in row_groups:
        for row in group or []:
            if isinstance(row, dict):
                rows.append(row)
    rows.sort(key=lambda row: (as_day(row.get("date")), str(row.get("scene_id") or "")))
    return ndvi_dip_rebound_dates_from_rows(rows, is_reliable=biweekly_ndvi_reliable)
