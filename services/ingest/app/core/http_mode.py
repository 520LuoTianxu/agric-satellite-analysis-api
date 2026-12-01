"""Download-host HTTP-only helpers (no SyncSession when PG is disabled)."""

from __future__ import annotations

from typing import Any


def ingest_http_only() -> bool:
    """True when download must not open SyncSession (reads or writes)."""
    try:
        from agric_satellite_analysis_common.internal_api import (
            ingest_pg_reads_allowed,
            ingest_pg_writes_enabled,
            internal_api_enabled,
        )
    except ImportError:
        return False

    if not internal_api_enabled():
        return False
    if not ingest_pg_writes_enabled() or not ingest_pg_reads_allowed():
        return True
    return False


def resolve_land_http(land_id: str) -> dict[str, Any]:
    """GET the canonical land parcel metadata without identity translation."""
    from agric_satellite_analysis_common.internal_api import resolve_land

    data = resolve_land(land_id=str(land_id))
    if not isinstance(data, dict):
        raise RuntimeError("lands/resolve returned non-object")
    return data


def land_geom_http(land_id: str, *, include_geojson: bool = True) -> dict[str, Any]:
    from agric_satellite_analysis_common.internal_api import land_geom

    data = land_geom(str(land_id), include_geojson=include_geojson)
    if not isinstance(data, dict):
        raise RuntimeError("lands/geom returned non-object")
    return data


def patch_job_http(job_id: str | None, body: dict[str, Any]) -> None:
    if not job_id:
        return
    from agric_satellite_analysis_common.internal_api import patch_job

    patch_job(str(job_id), body)


def cache_scene_result_http(
    *,
    label: str,
    json_url: str,
    extras: dict[str, Any],
    flush: bool = False,
) -> dict[str, Any]:
    """通过 API HTTP 将 OSS 结果放入 Redis 待入库队列；默认可短缓冲合并握手。"""
    from agric_satellite_analysis_common.internal_api import cache_results
    from app.land_risk.observations import attach_risk_observations

    result = cache_results(
        {
            "status": "success",
            "oss_urls": {label: json_url},
            "extras": attach_risk_observations(extras),
        },
        timeout=30.0,
        flush=flush,
    )
    if result.get("ok") is False:
        raise RuntimeError(f"results/cache rejected scene result: {result}")
    return result


def flush_scene_result_cache_http() -> None:
    """冲刷未发送的 results/cache 缓冲（任务收尾/失败必调）。"""
    from agric_satellite_analysis_common.internal_api import flush_cached_results

    flush_cached_results()


def get_job_http(job_id: str) -> dict[str, Any] | None:
    try:
        from agric_satellite_analysis_common.internal_api import get_job, internal_api_enabled

        if not internal_api_enabled():
            return None
        data = get_job(str(job_id))
        return data if isinstance(data, dict) else None
    except Exception:
        return None
