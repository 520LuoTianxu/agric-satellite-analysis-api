"""把已算好的地块级观测装进 results extras.risk_observations。

完整像元管线（缺绿斑掩膜、稳定低位区 n/N、明水范围、倒伏差分）尚未接好。
本模块只转发调用方已经给出的结构化字段，不编造面积、产量或受灾范围。
开关默认关闭：未打开时不改 extras。
"""

from __future__ import annotations

from typing import Any


def land_risk_submit_enabled() -> bool:
    try:
        from app.core.config import settings

        return bool(getattr(settings, "land_risk_submit_enabled", False))
    except Exception:
        return False


def build_risk_observations(source: dict[str, Any] | None) -> dict[str, Any] | None:
    """从已有结构化字段构造报送体。缺字段就省略，不补算像元。"""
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
    return payload or None


def attach_risk_observations(extras: dict[str, Any] | None, *, enabled: bool | None = None) -> dict[str, Any]:
    """在下载机结果 extras 上附带风险观测。默认关闭，避免尚未就绪的像元结论被报送。"""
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
            "仅报送已具备的结构化观测。缺绿斑、稳定低位区、积水范围、"
            "冠层水分和倒伏的完整像元计算尚未接入，不得把缺字段解释成无风险。"
        )
    return out
