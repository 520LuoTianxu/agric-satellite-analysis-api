"""地块评估报告：按评估自己的 NDVI 采用口径排除突降又回升的 NDVI 行。

评估的 NDVI 采用口径（scoring.compute_assessment 与 phenology.infer_index_rows 一致）：
  NDVI 行 official 不为 True 且质量分 < 0.7 时不参与。
评估没有「地块像素晴空 >= 80%」例外，这里也不加。
只删 NDVI 层的行；同一天的 EVI、NDWI 等其他指数行保留。
"""

from __future__ import annotations

from typing import Any

from agric_satellite_analysis_common.ndvi_dip import ndvi_dip_rebound_dates_from_rows

ASSESSMENT_NDVI_QUALITY_MIN = 0.7


def assessment_ndvi_reliable(row: dict[str, Any]) -> bool:
    if str(row.get("layer_type") or row.get("layer") or "").upper() != "NDVI":
        return False
    quality_value = row.get("quality_score")
    if quality_value is None:
        quality_value = row.get("quality")
    if row.get("official") is not True:
        try:
            quality = float(quality_value if quality_value is not None else 0)
        except (TypeError, ValueError):
            quality = 0.0
        if quality < ASSESSMENT_NDVI_QUALITY_MIN:
            return False
    return True


def exclude_ndvi_dip_rows(indices: list[dict[str, Any]] | None) -> tuple[list[dict[str, Any]], list[str]]:
    """Return (indices without dip NDVI rows, sorted excluded dates)."""
    rows = list(indices or [])
    ndvi_rows = [
        row
        for row in rows
        if str(row.get("layer_type") or row.get("layer") or "").upper() == "NDVI"
    ]
    dip_dates = ndvi_dip_rebound_dates_from_rows(
        ndvi_rows, is_reliable=assessment_ndvi_reliable, value_key="mean"
    )
    if not dip_dates:
        return rows, []
    kept = [
        row
        for row in rows
        if not (
            str(row.get("layer_type") or row.get("layer") or "").upper() == "NDVI"
            and str(row.get("date"))[:10] in dip_dates
        )
    ]
    return kept, sorted(dip_dates)
