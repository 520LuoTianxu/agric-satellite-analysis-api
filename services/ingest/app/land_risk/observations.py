"""从已入库或本次报送的产品构造 risk_observations，不再依赖调用方先手算。

完整评估仍以 API 侧 load_stored_bundle 为准；这里把 extras 里已经带上的
S2/S1/天气产品先算成结构化字段一并报送。缺字段不编造。
开关默认打开；显式关闭时不改 extras。
"""

from __future__ import annotations

from datetime import date, datetime
from typing import Any

from agric_satellite_analysis_common.land_risk_stored import (
    build_stored_observation_payload,
)


def land_risk_submit_enabled() -> bool:
    try:
        from app.core.config import settings

        return bool(getattr(settings, "land_risk_submit_enabled", True))
    except Exception:
        return False


def _as_of(source: dict[str, Any]) -> date:
    for key in ("as_of", "date", "acquired_at", "observed_at"):
        raw = source.get(key)
        if not raw:
            continue
        if isinstance(raw, datetime):
            return raw.date()
        if isinstance(raw, date):
            return raw
        text = str(raw).strip()
        if text:
            return date.fromisoformat(text[:10])
    return date.today()


def _compute_from_products(source: dict[str, Any]) -> dict[str, Any] | None:
    s2 = list(source.get("s2_scenes") or source.get("scenes") or [])
    if not s2 and source.get("pixel_data") and str(source.get("sensor") or "S2").upper() != "S1":
        s2 = [
            {
                "date": source.get("date") or source.get("acquired_at"),
                "scene_id": source.get("scene_id"),
                "pixel_data": source.get("pixel_data"),
                "qualified": source.get("qualified", True),
            }
        ]
    s1 = list(source.get("s1_scenes") or [])
    if not s1 and source.get("pixel_data") and str(source.get("sensor") or "").upper() == "S1":
        s1 = [
            {
                "date": source.get("date") or source.get("acquired_at"),
                "scene_id": source.get("scene_id"),
                "pixel_data": source.get("pixel_data"),
                "relative_orbit": source.get("relative_orbit"),
            }
        ]
    weather = list(source.get("weather") or source.get("weather_daily") or [])
    records = list(source.get("records") or source.get("planting_records") or [])
    windows = list(source.get("optical_windows") or [])
    if not s2 and not s1 and not weather:
        return None
    return build_stored_observation_payload(
        s2_scenes=s2,
        s1_scenes=s1,
        weather=weather,
        records=records,
        optical_windows=windows,
        as_of=_as_of(source),
        season_id=source.get("season_id"),
        crop_label=source.get("crop_label"),
    )


def build_risk_observations(source: dict[str, Any] | None) -> dict[str, Any] | None:
    """优先保留已给字段，再用产品计算结果补齐缺失项。"""
    if not isinstance(source, dict):
        return None
    if isinstance(source.get("risk_observations"), dict):
        payload = dict(source["risk_observations"])
    else:
        payload = {}
    for key in (
        "as_of",
        "season_id",
        "input_version",
        "observations",
        "quality",
        "records",
        "plans",
        "optical_windows",
        "rain_windows",
        "patch_iou",
        "common_coverage_fraction",
        "greenup",
        "emergence",
        "fingerprint",
        "ponding",
        "ponding_events",
        "moisture",
        "wind_events",
    ):
        if key in source and key not in payload and source[key] is not None:
            payload[key] = source[key]
    computed = _compute_from_products(source)
    if computed:
        for key in (
            "rain_windows",
            "patch_iou",
            "common_coverage_fraction",
            "greenup",
            "emergence",
            "fingerprint",
            "ponding",
            "ponding_events",
            "moisture",
            "wind_events",
        ):
            if payload.get(key) in (None, [], {}) and computed.get(key) not in (None, [], {}):
                payload[key] = computed[key]
        if computed.get("patches") and "patches" not in payload:
            payload["patches"] = computed["patches"]
    return payload or None


def attach_risk_observations(extras: dict[str, Any] | None, *, enabled: bool | None = None) -> dict[str, Any]:
    """在下载机结果 extras 上附带风险观测。默认打开，可用环境变量显式关闭。"""
    out = dict(extras or {})
    if enabled is None:
        enabled = land_risk_submit_enabled()
    if not enabled:
        return out
    payload = build_risk_observations(out)
    if payload:
        out["risk_observations"] = payload
        out["risk_observations_complete"] = False
        out["risk_observations_note"] = (
            "已从本次报送中的入库产品计算结构化观测；完整跨季评估由 API "
            "按已入库 S1/S2/天气回放。缺字段不得解释成无风险。"
        )
    return out
