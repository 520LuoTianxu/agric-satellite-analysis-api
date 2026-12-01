"""Apply download-worker result payloads into PG (jobs + domain upserts).

Shared by:
- ``mq_result_writer`` (CloudAMQP ResultMessage consumer)
- API ``POST /v1/internal/work/{id}/complete`` and ``POST /v1/internal/results/apply``

Download hosts should POST results here instead of writing DATABASE_URL directly
when ``INGEST_PG_WRITES=0`` / claim+HTTP writes are enabled (D3).
"""

from __future__ import annotations

import json
import logging
import uuid
from datetime import datetime
from typing import Any
from urllib.parse import urlparse

import httpx
from agric_satellite_analysis_common.database_sync import SyncSession
from agric_satellite_analysis_common.scene_time import normalize_acquired_at
from agric_satellite_analysis_common.lonlat_pixels import is_lonlat_format
from agric_satellite_analysis_common.settings import settings
from agric_satellite_analysis_common.storage import ObjectTooLargeError, get_storage
from sqlalchemy import text

logger = logging.getLogger(__name__)
RESULT_JSON_MAX_BYTES = 8 * 1024 * 1024


class PermanentResultPayloadError(ValueError):
    """不可通过重试修复的回执地址或对象内容错误。"""

    def __init__(self, reason: str) -> None:
        super().__init__(reason)
        self.reason = reason


__all__ = [
    "UPSERT_SCENE_SQL",
    "UPSERT_WEATHER_SQL",
    "apply_complete_result",
    "apply_domain_from_payload",
    "apply_autumn_emergence_flag",
    "apply_parcel_scene_product",
    "apply_result_envelope",
    "apply_soil_payload",
    "apply_weather_payload",
    "handle_result_message_dict",
]

UPSERT_WEATHER_SQL = """
INSERT INTO weather_daily (
  id, land_id, date, latitude, longitude,
  temperature_2m_min, temperature_2m_max, temperature_2m_mean,
  precipitation_sum, et0_fao_mm,
  soil_temperature_0cm, soil_temperature_6cm,
  soil_temperature_18cm, soil_temperature_54cm,
  soil_moisture_0_1cm, soil_moisture_1_3cm, soil_moisture_3_9cm,
  soil_moisture_9_27cm, soil_moisture_27_81cm,
  vapor_pressure_deficit, shortwave_radiation_sum,
  wind_speed_10m_max, cloud_cover_mean,
  gdd_daily, gdd_cumulative, water_balance_30d_mm, drought_index,
  heat_stress_flag, source, model_used, updated_at
) VALUES (
  :id, :land_id, CAST(:date AS date),
  :latitude, :longitude,
  :temperature_2m_min, :temperature_2m_max, :temperature_2m_mean,
  :precipitation_sum, :et0_fao_mm,
  :soil_temperature_0cm, :soil_temperature_6cm,
  :soil_temperature_18cm, :soil_temperature_54cm,
  :soil_moisture_0_1cm, :soil_moisture_1_3cm, :soil_moisture_3_9cm,
  :soil_moisture_9_27cm, :soil_moisture_27_81cm,
  :vapor_pressure_deficit, :shortwave_radiation_sum,
  :wind_speed_10m_max, :cloud_cover_mean,
  :gdd_daily, :gdd_cumulative, :water_balance_30d_mm, :drought_index,
  :heat_stress_flag, :source, :model_used, now()
)
ON CONFLICT (land_id, date) DO UPDATE SET
  latitude = EXCLUDED.latitude,
  longitude = EXCLUDED.longitude,
  temperature_2m_min = EXCLUDED.temperature_2m_min,
  temperature_2m_max = EXCLUDED.temperature_2m_max,
  temperature_2m_mean = EXCLUDED.temperature_2m_mean,
  precipitation_sum = EXCLUDED.precipitation_sum,
  et0_fao_mm = EXCLUDED.et0_fao_mm,
  soil_temperature_0cm = EXCLUDED.soil_temperature_0cm,
  soil_temperature_6cm = EXCLUDED.soil_temperature_6cm,
  soil_temperature_18cm = EXCLUDED.soil_temperature_18cm,
  soil_temperature_54cm = EXCLUDED.soil_temperature_54cm,
  soil_moisture_0_1cm = EXCLUDED.soil_moisture_0_1cm,
  soil_moisture_1_3cm = EXCLUDED.soil_moisture_1_3cm,
  soil_moisture_3_9cm = EXCLUDED.soil_moisture_3_9cm,
  soil_moisture_9_27cm = EXCLUDED.soil_moisture_9_27cm,
  soil_moisture_27_81cm = EXCLUDED.soil_moisture_27_81cm,
  vapor_pressure_deficit = EXCLUDED.vapor_pressure_deficit,
  shortwave_radiation_sum = EXCLUDED.shortwave_radiation_sum,
  wind_speed_10m_max = EXCLUDED.wind_speed_10m_max,
  cloud_cover_mean = EXCLUDED.cloud_cover_mean,
  gdd_daily = EXCLUDED.gdd_daily,
  gdd_cumulative = EXCLUDED.gdd_cumulative,
  water_balance_30d_mm = EXCLUDED.water_balance_30d_mm,
  drought_index = EXCLUDED.drought_index,
  heat_stress_flag = EXCLUDED.heat_stress_flag,
  source = EXCLUDED.source,
  model_used = EXCLUDED.model_used,
  updated_at = now()
"""

UPSERT_SCENE_SQL = """
INSERT INTO agric_satellite.parcel_scene_products (
  land_id, tile_id, date, sensor, scene_id, land_name, acquired_at,
  cloud_cover, cloud_cover_over_30, parcel_cloud_cover_pct,
  product_source, decloud_quality, parcel_cloud_source,
  json_oss_key, pixel_count, generated_at_shanghai,
  pixel_data_url,
  rgb_url, large_rgb_url, rgb_oss_key,
  ndvi_avg, ndvi_min, ndvi_max,
  evi_avg, evi_min, evi_max,
  ndmi_avg, ndmi_min, ndmi_max,
  ndre_avg, ndre_min, ndre_max,
  cire_avg, cire_min, cire_max,
  mndwi_avg, mndwi_min, mndwi_max,
  ndti_avg, ndti_min, ndti_max,
  vv_avg, vv_min, vv_max,
  vh_avg, vh_min, vh_max,
  pixel_data
) VALUES (
  %(land_id)s, %(tile_id)s, %(date)s, %(sensor)s, %(scene_id)s, %(land_name)s,
  CAST(%(acquired_at)s AS timestamptz),
  %(cloud_cover)s, %(cloud_cover_over_30)s, %(parcel_cloud_cover_pct)s,
  %(product_source)s, %(decloud_quality)s, %(parcel_cloud_source)s,
  %(json_oss_key)s, %(pixel_count)s, %(generated_at_shanghai)s,
  %(pixel_data_url)s,
  %(rgb_url)s, %(large_rgb_url)s, %(rgb_oss_key)s,
  %(ndvi_avg)s, %(ndvi_min)s, %(ndvi_max)s,
  %(evi_avg)s, %(evi_min)s, %(evi_max)s,
  %(ndmi_avg)s, %(ndmi_min)s, %(ndmi_max)s,
  %(ndre_avg)s, %(ndre_min)s, %(ndre_max)s,
  %(cire_avg)s, %(cire_min)s, %(cire_max)s,
  %(mndwi_avg)s, %(mndwi_min)s, %(mndwi_max)s,
  %(ndti_avg)s, %(ndti_min)s, %(ndti_max)s,
  %(vv_avg)s, %(vv_min)s, %(vv_max)s,
  %(vh_avg)s, %(vh_min)s, %(vh_max)s,
  %(pixel_data)s::jsonb
)
ON CONFLICT (land_id, date, sensor, scene_id) DO UPDATE SET
  tile_id = EXCLUDED.tile_id,
  land_name = EXCLUDED.land_name,
  acquired_at = COALESCE(EXCLUDED.acquired_at, agric_satellite.parcel_scene_products.acquired_at),
  cloud_cover = EXCLUDED.cloud_cover,
  cloud_cover_over_30 = EXCLUDED.cloud_cover_over_30,
  parcel_cloud_cover_pct = EXCLUDED.parcel_cloud_cover_pct,
  product_source = EXCLUDED.product_source,
  decloud_quality = EXCLUDED.decloud_quality,
  parcel_cloud_source = EXCLUDED.parcel_cloud_source,
  json_oss_key = COALESCE(EXCLUDED.json_oss_key, agric_satellite.parcel_scene_products.json_oss_key),
  pixel_count = EXCLUDED.pixel_count,
  generated_at_shanghai = EXCLUDED.generated_at_shanghai,
  pixel_data_url = EXCLUDED.pixel_data_url,
  rgb_url = COALESCE(EXCLUDED.rgb_url, agric_satellite.parcel_scene_products.rgb_url),
  large_rgb_url = COALESCE(EXCLUDED.large_rgb_url, agric_satellite.parcel_scene_products.large_rgb_url),
  rgb_oss_key = COALESCE(EXCLUDED.rgb_oss_key, agric_satellite.parcel_scene_products.rgb_oss_key),
  ndvi_avg = EXCLUDED.ndvi_avg,
  ndvi_min = EXCLUDED.ndvi_min,
  ndvi_max = EXCLUDED.ndvi_max,
  evi_avg = EXCLUDED.evi_avg,
  evi_min = EXCLUDED.evi_min,
  evi_max = EXCLUDED.evi_max,
  ndmi_avg = EXCLUDED.ndmi_avg,
  ndmi_min = EXCLUDED.ndmi_min,
  ndmi_max = EXCLUDED.ndmi_max,
  ndre_avg = EXCLUDED.ndre_avg,
  ndre_min = EXCLUDED.ndre_min,
  ndre_max = EXCLUDED.ndre_max,
  cire_avg = EXCLUDED.cire_avg,
  cire_min = EXCLUDED.cire_min,
  cire_max = EXCLUDED.cire_max,
  mndwi_avg = EXCLUDED.mndwi_avg,
  mndwi_min = EXCLUDED.mndwi_min,
  mndwi_max = EXCLUDED.mndwi_max,
  ndti_avg = EXCLUDED.ndti_avg,
  ndti_min = EXCLUDED.ndti_min,
  ndti_max = EXCLUDED.ndti_max,
  vv_avg = COALESCE(EXCLUDED.vv_avg, agric_satellite.parcel_scene_products.vv_avg),
  vv_min = COALESCE(EXCLUDED.vv_min, agric_satellite.parcel_scene_products.vv_min),
  vv_max = COALESCE(EXCLUDED.vv_max, agric_satellite.parcel_scene_products.vv_max),
  vh_avg = COALESCE(EXCLUDED.vh_avg, agric_satellite.parcel_scene_products.vh_avg),
  vh_min = COALESCE(EXCLUDED.vh_min, agric_satellite.parcel_scene_products.vh_min),
  vh_max = COALESCE(EXCLUDED.vh_max, agric_satellite.parcel_scene_products.vh_max),
  pixel_data = EXCLUDED.pixel_data,
  ingested_at = now()
"""


def _download_json(url: str) -> Any | None:
    """有界读取本项目 OSS JSON；拒绝非配置 OSS 主机及跨主机重定向。"""
    if not isinstance(url, str) or len(url) > 8192:
        logger.warning("result_json_url_rejected reason=invalid_length")
        raise PermanentResultPayloadError("invalid_url_length")

    try:
        parsed = urlparse(url)
        endpoint = urlparse(settings.oss_endpoint)
    except ValueError:
        logger.warning("result_json_url_rejected reason=invalid_url")
        raise PermanentResultPayloadError("invalid_url") from None
    endpoint_authority = endpoint.netloc or endpoint.path
    expected_authority = f"{settings.oss_bucket}.{endpoint_authority}".casefold()
    expected_scheme = (endpoint.scheme or "https").casefold()
    # 回执可能跨 HTTP/MQ 到达，只有精确匹配配置存储的地址才允许 API 主机代为下载。
    # 同时拒绝 userinfo 和片段，避免相似前缀域名、凭据混入等歧义。
    if (
        not settings.oss_bucket
        or not endpoint_authority
        or parsed.scheme.casefold() != expected_scheme
        or parsed.netloc.casefold() != expected_authority
        or parsed.username is not None
        or parsed.password is not None
        or parsed.fragment
    ):
        logger.warning(
            "result_json_url_rejected host=%s",
            parsed.hostname,
        )
        raise PermanentResultPayloadError("url_outside_configured_oss")

    key = parsed.path.lstrip("/")
    if not key:
        logger.warning("result_json_url_rejected reason=missing_object_key")
        raise PermanentResultPayloadError("missing_object_key")

    try:
        raw = get_storage().get_bytes(key, max_bytes=RESULT_JSON_MAX_BYTES)
    except ObjectTooLargeError:
        # API 场景读取也限制为8 MiB；在公共结果入口采用同一边界，防止大对象耗尽内存。
        logger.warning("result_json_object_too_large host=%s", parsed.hostname)
        raise PermanentResultPayloadError("object_too_large") from None
    except Exception as exc:
        # 存储凭证/SDK暂不可用时仍可尝试读取公开对象，但不记录签名URL或对象键。
        logger.warning(
            "storage_get_failed host=%s error_type=%s",
            parsed.hostname,
            type(exc).__name__,
        )
    else:
        try:
            return json.loads(raw.decode("utf-8"))
        except (UnicodeDecodeError, json.JSONDecodeError) as exc:
            logger.warning(
                "result_json_invalid host=%s error_type=%s",
                parsed.hostname,
                type(exc).__name__,
            )
            raise PermanentResultPayloadError("invalid_json") from None

    try:
        # HTTP回退也逐块限流；禁止自动跟随重定向，避免OSS之外的二次请求。
        with httpx.Client(timeout=60.0, follow_redirects=False) as client:
            with client.stream("GET", url) as resp:
                if resp.is_redirect:
                    logger.warning(
                        "result_json_redirect_rejected host=%s status=%s",
                        parsed.hostname,
                        resp.status_code,
                    )
                    raise PermanentResultPayloadError("oss_redirect_rejected")
                resp.raise_for_status()
                content_length = resp.headers.get("content-length")
                if (
                    content_length is not None
                    and int(content_length) > RESULT_JSON_MAX_BYTES
                ):
                    logger.warning(
                        "result_json_object_too_large host=%s content_length=%s",
                        parsed.hostname,
                        content_length,
                    )
                    raise PermanentResultPayloadError("object_too_large")
                raw = bytearray()
                for chunk in resp.iter_bytes():
                    if len(raw) + len(chunk) > RESULT_JSON_MAX_BYTES:
                        logger.warning(
                            "result_json_object_too_large host=%s",
                            parsed.hostname,
                        )
                        raise PermanentResultPayloadError("object_too_large")
                    raw.extend(chunk)
            try:
                return json.loads(raw)
            except (UnicodeDecodeError, json.JSONDecodeError):
                raise PermanentResultPayloadError("invalid_json") from None
    except PermanentResultPayloadError:
        raise
    except httpx.HTTPStatusError as exc:
        status_code = exc.response.status_code
        if status_code in {400, 404, 410, 422}:
            # 仅把明确的请求/对象错误隔离；鉴权、限流和服务端错误仍可在环境修复后重试。
            logger.warning(
                "result_json_http_rejected host=%s status=%s",
                parsed.hostname,
                status_code,
            )
            raise PermanentResultPayloadError(
                f"oss_http_status_{status_code}"
            ) from None
        logger.warning(
            "http_get_failed host=%s status=%s",
            parsed.hostname,
            status_code,
        )
        return None
    except Exception as exc:
        logger.warning(
            "http_get_failed host=%s error_type=%s",
            parsed.hostname,
            type(exc).__name__,
        )
        return None


def _is_lonlat_scene_product(obj: Any) -> bool:
    """只接收字段齐全且像元格式为 lonlat_v1 / lonlat_columns_v1 的场景对象进入场景表。"""
    if not isinstance(obj, dict):
        return False
    pixel_data = obj.get("pixel_data")
    if isinstance(pixel_data, str):
        try:
            pixel_data = json.loads(pixel_data)
        except Exception:
            return False
    if not isinstance(pixel_data, dict):
        return False
    if not is_lonlat_format(pixel_data.get("format")):
        return False
    return bool(obj.get("land_id") and obj.get("date") and obj.get("scene_id"))


def apply_parcel_scene_product(
    obj: dict[str, Any], *, json_oss_key: str | None = None
) -> None:
    """解析并幂等写入单景地块产品；高频筛选字段单独入列，像元正文保留为 JSONB。"""
    pixel_data = obj.get("pixel_data")
    pixel_data_obj: dict[str, Any] = {}
    if isinstance(pixel_data, dict):
        pixel_data_obj = pixel_data
        pixel_data_str = json.dumps(pixel_data, separators=(",", ":"))
    else:
        pixel_data_str = pixel_data
        if isinstance(pixel_data, str):
            try:
                parsed = json.loads(pixel_data)
            except json.JSONDecodeError:
                parsed = None
            if isinstance(parsed, dict):
                pixel_data_obj = parsed
    sensor = obj.get("sensor") or "S2"
    # 查询高频筛选字段单独落列，避免每次项目监测请求都解析像元 JSONB。
    params = {
        "land_id": obj["land_id"],
        "tile_id": obj.get("tile_id") or "",
        "date": obj["date"],
        "sensor": sensor,
        "scene_id": obj["scene_id"],
        "land_name": obj.get("land_name"),
        # 新字段：老消息没有该键时写 NULL（upsert 时保留已有值），兼容滚动部署期间的旧下载机。
        "acquired_at": normalize_acquired_at(obj.get("acquired_at")),
        "cloud_cover": obj.get("cloud_cover"),
        "cloud_cover_over_30": obj.get("cloud_cover_over_30"),
        "parcel_cloud_cover_pct": obj.get("parcel_cloud_cover_pct"),
        "product_source": pixel_data_obj.get("source") or obj.get("source"),
        "decloud_quality": (
            pixel_data_obj.get("decloud_quality") or obj.get("decloud_quality")
        ),
        "parcel_cloud_source": (
            pixel_data_obj.get("parcel_cloud_source")
            or obj.get("parcel_cloud_source")
        ),
        "json_oss_key": json_oss_key or obj.get("json_oss_key"),
        "pixel_count": obj.get("pixel_count"),
        "generated_at_shanghai": obj.get("generated_at_shanghai"),
        "pixel_data_url": obj.get("pixel_data_url"),
        "rgb_url": obj.get("rgb_url"),
        "large_rgb_url": obj.get("large_rgb_url"),
        "rgb_oss_key": obj.get("rgb_oss_key"),
        "ndvi_avg": obj.get("ndvi_avg"),
        "ndvi_min": obj.get("ndvi_min"),
        "ndvi_max": obj.get("ndvi_max"),
        "evi_avg": obj.get("evi_avg"),
        "evi_min": obj.get("evi_min"),
        "evi_max": obj.get("evi_max"),
        "ndmi_avg": obj.get("ndmi_avg"),
        "ndmi_min": obj.get("ndmi_min"),
        "ndmi_max": obj.get("ndmi_max"),
        "ndre_avg": obj.get("ndre_avg"),
        "ndre_min": obj.get("ndre_min"),
        "ndre_max": obj.get("ndre_max"),
        "cire_avg": obj.get("cire_avg"),
        "cire_min": obj.get("cire_min"),
        "cire_max": obj.get("cire_max"),
        "mndwi_avg": obj.get("mndwi_avg"),
        "mndwi_min": obj.get("mndwi_min"),
        "mndwi_max": obj.get("mndwi_max"),
        "ndti_avg": obj.get("ndti_avg"),
        "ndti_min": obj.get("ndti_min"),
        "ndti_max": obj.get("ndti_max"),
        "vv_avg": obj.get("vv_avg"),
        "vv_min": obj.get("vv_min"),
        "vv_max": obj.get("vv_max"),
        "vh_avg": obj.get("vh_avg"),
        "vh_min": obj.get("vh_min"),
        "vh_max": obj.get("vh_max"),
        "pixel_data": pixel_data_str,
    }
    session = SyncSession()
    try:
        # SyncSession uses SQLAlchemy; for %-format params use connection.exec_driver_sql
        conn = session.connection()
        conn.exec_driver_sql(UPSERT_SCENE_SQL, params)
        apply_autumn_emergence_flag(conn, obj, pixel_data_obj)
        session.commit()
    except Exception:
        session.rollback()
        raise
    finally:
        session.close()


def apply_autumn_emergence_flag(conn, obj: dict[str, Any], pixel_data_obj: dict[str, Any] | None) -> None:
    """Set the land-level emerged-this-season flag. Never writes crop_type."""
    field = None
    if isinstance(pixel_data_obj, dict):
        field = pixel_data_obj.get("autumn_emergence")
    if not isinstance(field, dict):
        field = obj.get("autumn_emergence") if isinstance(obj, dict) else None
    if not isinstance(field, dict) or not field.get("emerged_flag"):
        return
    land_id = str((obj or {}).get("land_id") or field.get("land_id") or "").strip()
    season = str(field.get("season_key") or "").strip()
    if not land_id or not season:
        return
    emerged_date = field.get("first_emerged_date") or field.get("as_of_date")
    try:
        conn.exec_driver_sql(
            """
            UPDATE agric_satellite.land_parcels
            SET autumn_emerged = true,
                autumn_emerged_season = %(season_key)s,
                autumn_emerged_date = COALESCE(
                    %(emerged_date)s::date,
                    autumn_emerged_date
                ),
                autumn_emerged_at = COALESCE(autumn_emerged_at, now()),
                updated_at = now()
            WHERE land_id = %(land_id)s
              AND deleted_at IS NULL
              AND NOT (
                  COALESCE(autumn_emerged, false)
                  AND autumn_emerged_season IS NOT DISTINCT FROM %(season_key)s
              )
            """,
            {
                "land_id": land_id,
                "season_key": season,
                "emerged_date": str(emerged_date)[:10] if emerged_date else None,
            },
        )
    except Exception:
        # Migration may not be applied yet; product upsert must still succeed.
        logger.exception(
            "autumn_emergence_flag_apply_failed land_id=%s season=%s",
            land_id,
            season,
        )


def apply_weather_payload(payload: dict[str, Any]) -> int:
    """按地块和日期写入天气行，并在回填后重算对应地块的历史滚动水分指标。"""
    rows = payload.get("rows") or []
    if not isinstance(rows, list) or not rows:
        return 0
    session = SyncSession()
    n = 0
    try:
        for row in rows:
            if not isinstance(row, dict):
                continue
            params = {
                "id": str(uuid.uuid4()),
                "land_id": row.get("land_id") or payload.get("land_id"),
                "date": row.get("date"),
                "latitude": row.get("latitude"),
                "longitude": row.get("longitude"),
                "temperature_2m_min": row.get("temperature_2m_min"),
                "temperature_2m_max": row.get("temperature_2m_max"),
                "temperature_2m_mean": row.get("temperature_2m_mean"),
                "precipitation_sum": row.get("precipitation_sum"),
                "et0_fao_mm": row.get("et0_fao_mm"),
                "soil_temperature_0cm": row.get("soil_temperature_0cm"),
                "soil_temperature_6cm": row.get("soil_temperature_6cm"),
                "soil_temperature_18cm": row.get("soil_temperature_18cm"),
                "soil_temperature_54cm": row.get("soil_temperature_54cm"),
                "soil_moisture_0_1cm": row.get("soil_moisture_0_1cm"),
                "soil_moisture_1_3cm": row.get("soil_moisture_1_3cm"),
                "soil_moisture_3_9cm": row.get("soil_moisture_3_9cm"),
                "soil_moisture_9_27cm": row.get("soil_moisture_9_27cm"),
                "soil_moisture_27_81cm": row.get("soil_moisture_27_81cm"),
                "vapor_pressure_deficit": row.get("vapor_pressure_deficit"),
                "shortwave_radiation_sum": row.get("shortwave_radiation_sum"),
                "wind_speed_10m_max": row.get("wind_speed_10m_max"),
                "cloud_cover_mean": row.get("cloud_cover_mean"),
                "gdd_daily": row.get("gdd_daily"),
                "gdd_cumulative": row.get("gdd_cumulative"),
                "water_balance_30d_mm": row.get("water_balance_30d_mm"),
                "drought_index": row.get("drought_index"),
                "heat_stress_flag": row.get("heat_stress_flag"),
                "source": row.get("source") or "open-meteo",
                "model_used": row.get("model_used"),
            }
            if not params["land_id"] or not params["date"]:
                continue
            session.execute(text(UPSERT_WEATHER_SQL), params)
            n += 1
        session.commit()
        # Rolling water balance / drought index (same as ingest worker SQL)
        land_ids = {
            str(r.get("land_id") or payload.get("land_id"))
            for r in rows
            if isinstance(r, dict) and (r.get("land_id") or payload.get("land_id"))
        }
        for lid in land_ids:
            try:
                session.execute(
                    text(
                        """
                        UPDATE weather_daily w
                        SET water_balance_30d_mm = sub.wb,
                            drought_index = CASE
                                WHEN sub.stddev_wb > 0
                                THEN sub.wb / sub.stddev_wb
                                ELSE 0
                            END,
                            updated_at = NOW()
                        FROM (
                            SELECT
                                id,
                                SUM(COALESCE(precipitation_sum, 0) - COALESCE(et0_fao_mm, 0))
                                    OVER (
                                        PARTITION BY land_id
                                        ORDER BY date
                                        ROWS BETWEEN 29 PRECEDING AND CURRENT ROW
                                    ) AS wb,
                                STDDEV(COALESCE(precipitation_sum, 0) - COALESCE(et0_fao_mm, 0))
                                    OVER (
                                        PARTITION BY land_id
                                        ORDER BY date
                                        ROWS BETWEEN 29 PRECEDING AND CURRENT ROW
                                    ) AS stddev_wb
                            FROM weather_daily
                            WHERE land_id = :land_id
                            -- 长时间天气回填后需要为整段历史重算 30 日滚动值，
                            -- 否则前端切换到多年范围时，旧日期仍会缺少水分指标。
                        ) sub
                        WHERE w.id = sub.id
                        """
                    ),
                    {"land_id": lid},
                )
                session.commit()
            except Exception:
                session.rollback()
    except Exception:
        session.rollback()
        raise
    finally:
        session.close()
    return n


def apply_soil_payload(payload: dict[str, Any]) -> None:
    """按地块整体替换土壤剖面、分层和汇总，避免不同采样批次的数据混合。"""
    land_id = payload.get("land_id")
    profile = payload.get("profile") or {}
    layers = payload.get("layers") or []
    summary = payload.get("summary") or {}
    if not land_id:
        raise ValueError("soil_profile payload missing land_id")

    session = SyncSession()
    try:
        # 土壤资料按地块整组替换：先清理旧剖面及其分层，再写入本次采样，避免新旧结果混用。
        old_ids = (
            session.execute(
                text(
                    "SELECT id FROM soil_profiles WHERE land_id = :land_id"
                ),
                {"land_id": land_id},
            )
            .scalars()
            .all()
        )
        for pid in old_ids:
            session.execute(
                text(
                    "DELETE FROM soil_field_summary WHERE profile_id = CAST(:pid AS uuid)"
                ),
                {"pid": str(pid)},
            )
            session.execute(
                text("DELETE FROM soil_profiles WHERE id = CAST(:pid AS uuid)"),
                {"pid": str(pid)},
            )
        session.execute(
            text("DELETE FROM soil_field_summary WHERE land_id = :land_id"),
            {"land_id": land_id},
        )

        profile_id = str(uuid.uuid4())
        fetched_at = profile.get("fetched_at") or datetime.utcnow().isoformat()
        session.execute(
            text(
                """
                INSERT INTO soil_profiles (
                  id, land_id, source, source_resolution_m,
                  fetched_at, metadata_json
                ) VALUES (
                  CAST(:id AS uuid), :land_id,
                  :source, :resolution, CAST(:fetched_at AS timestamptz),
                  CAST(:metadata AS jsonb)
                )
                """
            ),
            {
                "id": profile_id,
                "land_id": land_id,
                "source": profile.get("source") or "soilgrids",
                "resolution": profile.get("source_resolution_m"),
                "fetched_at": fetched_at,
                "metadata": json.dumps(profile.get("metadata_json") or {}),
            },
        )
        for ld in layers:
            if not isinstance(ld, dict):
                continue
            session.execute(
                text(
                    """
                    INSERT INTO soil_layers (
                      id, profile_id, depth_top_cm, depth_bottom_cm,
                      sand_pct, silt_pct, clay_pct, ph, soc_g_kg, bd_kg_dm3,
                      cec_cmol_kg, nitrogen_g_kg, cfvo_pct,
                      fc_vol_pct, wp_vol_pct, awc_mm, ksat_cm_day, texture_class,
                      sand_q05, sand_q95, clay_q05, clay_q95,
                      ph_q05, ph_q95, soc_q05, soc_q95, ksat_q05, ksat_q95
                    ) VALUES (
                      CAST(:id AS uuid), CAST(:profile_id AS uuid),
                      :depth_top_cm, :depth_bottom_cm,
                      :sand_pct, :silt_pct, :clay_pct, :ph, :soc_g_kg, :bd_kg_dm3,
                      :cec_cmol_kg, :nitrogen_g_kg, :cfvo_pct,
                      :fc_vol_pct, :wp_vol_pct, :awc_mm, :ksat_cm_day, :texture_class,
                      :sand_q05, :sand_q95, :clay_q05, :clay_q95,
                      :ph_q05, :ph_q95, :soc_q05, :soc_q95, :ksat_q05, :ksat_q95
                    )
                    """
                ),
                {
                    "id": str(uuid.uuid4()),
                    "profile_id": profile_id,
                    "depth_top_cm": ld.get("depth_top_cm"),
                    "depth_bottom_cm": ld.get("depth_bottom_cm"),
                    "sand_pct": ld.get("sand_pct"),
                    "silt_pct": ld.get("silt_pct"),
                    "clay_pct": ld.get("clay_pct"),
                    "ph": ld.get("ph"),
                    "soc_g_kg": ld.get("soc_g_kg"),
                    "bd_kg_dm3": ld.get("bd_kg_dm3"),
                    "cec_cmol_kg": ld.get("cec_cmol_kg"),
                    "nitrogen_g_kg": ld.get("nitrogen_g_kg"),
                    "cfvo_pct": ld.get("cfvo_pct"),
                    "fc_vol_pct": ld.get("fc_vol_pct"),
                    "wp_vol_pct": ld.get("wp_vol_pct"),
                    "awc_mm": ld.get("awc_mm"),
                    "ksat_cm_day": ld.get("ksat_cm_day"),
                    "texture_class": ld.get("texture_class"),
                    "sand_q05": ld.get("sand_q05"),
                    "sand_q95": ld.get("sand_q95"),
                    "clay_q05": ld.get("clay_q05"),
                    "clay_q95": ld.get("clay_q95"),
                    "ph_q05": ld.get("ph_q05"),
                    "ph_q95": ld.get("ph_q95"),
                    "soc_q05": ld.get("soc_q05"),
                    "soc_q95": ld.get("soc_q95"),
                    "ksat_q05": ld.get("ksat_q05"),
                    "ksat_q95": ld.get("ksat_q95"),
                },
            )
        session.execute(
            text(
                """
                INSERT INTO soil_field_summary (
                  id, land_id, profile_id, dominant_texture, avg_ph,
                  total_soc_stock_t_ha, rootzone_awc_mm, drainage_class,
                  acidification_risk, compaction_risk, leaching_risk,
                  rooting_constraint, waterlogging_risk, topsoil_soc_stock_t_ha,
                  data_quality_score
                ) VALUES (
                  CAST(:id AS uuid), :land_id, CAST(:profile_id AS uuid),
                  :dominant_texture, :avg_ph,
                  :total_soc_stock_t_ha, :rootzone_awc_mm, :drainage_class,
                  :acidification_risk, :compaction_risk, :leaching_risk,
                  :rooting_constraint, :waterlogging_risk, :topsoil_soc_stock_t_ha,
                  :data_quality_score
                )
                """
            ),
            {
                "id": str(uuid.uuid4()),
                "land_id": land_id,
                "profile_id": profile_id,
                "dominant_texture": summary.get("dominant_texture"),
                "avg_ph": summary.get("avg_ph"),
                "total_soc_stock_t_ha": summary.get("total_soc_stock_t_ha"),
                "rootzone_awc_mm": summary.get("rootzone_awc_mm"),
                "drainage_class": summary.get("drainage_class"),
                "acidification_risk": summary.get("acidification_risk"),
                "compaction_risk": summary.get("compaction_risk"),
                "leaching_risk": summary.get("leaching_risk"),
                "rooting_constraint": summary.get("rooting_constraint"),
                "waterlogging_risk": summary.get("waterlogging_risk"),
                "topsoil_soc_stock_t_ha": summary.get("topsoil_soc_stock_t_ha"),
                "data_quality_score": payload.get("data_quality_score"),
            },
        )
        session.commit()
    except Exception:
        session.rollback()
        raise
    finally:
        session.close()


def _apply_assessment_job_progress(
    payload: dict[str, Any],
    *,
    status: str = "success",
) -> bool:
    """将评估报告回执写回 API 作业状态；下载机没有对应作业时返回未更新。"""
    job_id = payload.get("job_id")
    if not job_id:
        return False
    ok = status == "success"
    if not ok:
        session = SyncSession()
        try:
            err = payload.get("error") or "assessment_report failed"
            row = session.execute(
                text(
                    """
                    UPDATE jobs
                    SET status = 'failed',
                        error = :error,
                        finished_at = COALESCE(finished_at, now()),
                        started_at = COALESCE(started_at, now())
                    WHERE id = CAST(:job_id AS uuid)
                    RETURNING id::text
                    """
                ),
                {"job_id": str(job_id), "error": str(err)[:2000]},
            ).first()
            session.commit()
            return bool(row)
        except Exception:
            session.rollback()
            raise
        finally:
            session.close()
    progress = {
        "stage": "done",
        "percent": 100,
        "object_key": payload.get("object_key"),
        "public_url": payload.get("public_url"),
        "filename": payload.get("filename"),
        "score": payload.get("score"),
        "grade": payload.get("grade"),
        "light": payload.get("light"),
        "one_liner": payload.get("one_liner"),
        "area_mu": payload.get("area_mu"),
        "content_type": payload.get("content_type") or "application/pdf",
    }
    for key in ("crop_type", "crop_name_zh"):
        if payload.get(key) is not None:
            progress[key] = payload[key]
    if isinstance(payload.get("scorecard"), dict):
        progress["scorecard"] = payload["scorecard"]
    if payload.get("compensation_attempt") is not None:
        try:
            compensation_attempt = int(payload["compensation_attempt"])
        except (TypeError, ValueError):
            compensation_attempt = 0
        if compensation_attempt > 0:
            # 补偿成功后清除“补偿中”标记，但保留次数供运维审计。
            progress.update(
                {
                    "compensation_attempt": compensation_attempt,
                    "compensation_count": compensation_attempt,
                    "compensation_max": 2,
                    "total_attempt": compensation_attempt + 1,
                    "compensation_active_attempt": None,
                }
            )
    session = SyncSession()
    try:
        row = session.execute(
            text(
                """
                UPDATE jobs
                SET status = 'succeeded',
                    progress_json = CAST(:progress AS jsonb),
                    error = NULL,
                    finished_at = COALESCE(finished_at, now()),
                    started_at = COALESCE(started_at, now())
                WHERE id = CAST(:job_id AS uuid)
                RETURNING id::text
                """
            ),
            {
                "job_id": str(job_id),
                "progress": json.dumps(progress, ensure_ascii=False),
            },
        ).first()
        session.commit()
        if row:
            logger.info(
                "assessment_job_updated job_id=%s object_key=%s",
                job_id,
                payload.get("object_key"),
            )
            return True
        logger.warning("assessment_job_missing_on_writer job_id=%s", job_id)
        return False
    except Exception:
        session.rollback()
        raise
    finally:
        session.close()




def _apply_season_growth_job_progress(
    payload: dict[str, Any],
    *,
    status: str = "success",
) -> bool:
    """将季报回执写回 API 作业状态；下载机没有对应作业时返回未更新。"""
    job_id = payload.get("job_id")
    if not job_id:
        return False
    ok = status == "success"
    if not ok:
        session = SyncSession()
        try:
            err = payload.get("error") or "season_growth_report failed"
            row = session.execute(
                text(
                    """
                    UPDATE jobs
                    SET status = 'failed',
                        error = :error,
                        finished_at = COALESCE(finished_at, now()),
                        started_at = COALESCE(started_at, now())
                    WHERE id = CAST(:job_id AS uuid)
                    RETURNING id::text
                    """
                ),
                {"job_id": str(job_id), "error": str(err)[:2000]},
            ).first()
            session.commit()
            return bool(row)
        except Exception:
            session.rollback()
            raise
        finally:
            session.close()
    progress = {
        "stage": "done",
        "percent": 100,
        "object_key": payload.get("object_key"),
        "public_url": payload.get("public_url"),
        "filename": payload.get("filename"),
        "one_liner": payload.get("one_liner"),
        "llm_configured": payload.get("llm_configured"),
        "scenes": payload.get("scenes"),
        "ndvi_mean": payload.get("ndvi_mean"),
        "ndvi_peak": payload.get("ndvi_peak"),
        "harvest": payload.get("harvest"),
        "window": payload.get("window"),
        "content_type": payload.get("content_type") or "application/pdf",
    }
    session = SyncSession()
    try:
        row = session.execute(
            text(
                """
                UPDATE jobs
                SET status = 'succeeded',
                    progress_json = CAST(:progress AS jsonb),
                    error = NULL,
                    finished_at = COALESCE(finished_at, now()),
                    started_at = COALESCE(started_at, now())
                WHERE id = CAST(:job_id AS uuid)
                RETURNING id::text
                """
            ),
            {
                "job_id": str(job_id),
                "progress": json.dumps(progress, ensure_ascii=False, default=str),
            },
        ).first()
        session.commit()
        if row:
            logger.info(
                "season_growth_job_updated job_id=%s object_key=%s",
                job_id,
                payload.get("object_key"),
            )
            return True
        logger.warning("season_growth_job_missing_on_writer job_id=%s", job_id)
        return False
    except Exception:
        session.rollback()
        raise
    finally:
        session.close()

_PROJECT_SCENE_COG_UPSERT = text(
    """
    INSERT INTO agric_satellite.project_scene_cogs (
        group_id, block_key, obs_date, product, sensor, oss_key, size_bytes, crs,
        transform, width, height, west, south, east, north, bounds_native, bands,
        dtype, nodata, scale, acquired_at, scene_ids, tiles, land_ids, parcel_count,
        valid_pixel_count, mask_pixel_count, mask_buffer_m, format_version, updated_at
    ) VALUES (
        :group_id, :block_key, :obs_date, :product, :sensor, :oss_key, :size_bytes, :crs,
        :transform, :width, :height, :west, :south, :east, :north, :bounds_native, :bands,
        :dtype, :nodata, :scale, :acquired_at, :scene_ids, :tiles, :land_ids, :parcel_count,
        :valid_pixel_count, :mask_pixel_count, :mask_buffer_m, :format_version, now()
    )
    ON CONFLICT (group_id, block_key, obs_date, product) DO UPDATE SET
        sensor = EXCLUDED.sensor, oss_key = EXCLUDED.oss_key, size_bytes = EXCLUDED.size_bytes,
        crs = EXCLUDED.crs, transform = EXCLUDED.transform, width = EXCLUDED.width,
        height = EXCLUDED.height, west = EXCLUDED.west, south = EXCLUDED.south,
        east = EXCLUDED.east, north = EXCLUDED.north, bounds_native = EXCLUDED.bounds_native,
        bands = EXCLUDED.bands, dtype = EXCLUDED.dtype, nodata = EXCLUDED.nodata,
        scale = EXCLUDED.scale, acquired_at = EXCLUDED.acquired_at,
        scene_ids = EXCLUDED.scene_ids, tiles = EXCLUDED.tiles, land_ids = EXCLUDED.land_ids,
        parcel_count = EXCLUDED.parcel_count, valid_pixel_count = EXCLUDED.valid_pixel_count,
        mask_pixel_count = EXCLUDED.mask_pixel_count, mask_buffer_m = EXCLUDED.mask_buffer_m,
        format_version = EXCLUDED.format_version, updated_at = now()
    """
)


def project_scene_cog_params(payload: dict[str, Any]) -> dict[str, Any]:
    """把下载机回执转为 project_scene_cogs 行参数；缺少关键字段时抛 ValueError。"""
    required = ("group_id", "block_key", "obs_date", "oss_key", "crs", "width", "height")
    missing = [k for k in required if payload.get(k) in (None, "")]
    if missing:
        raise ValueError(f"project_scene_cog missing fields: {missing}")
    b4326 = list(payload.get("bounds_4326") or [None] * 4)
    return {
        "group_id": str(payload["group_id"]),
        "block_key": str(payload["block_key"]),
        "obs_date": str(payload["obs_date"])[:10],
        "product": str(payload.get("product") or "s2l2a_v1"),
        "sensor": str(payload.get("sensor") or "S2"),
        "oss_key": str(payload["oss_key"]),
        "size_bytes": payload.get("size_bytes"),
        "crs": str(payload["crs"]),
        "transform": [float(v) for v in (payload.get("transform") or [])],
        "width": int(payload["width"]),
        "height": int(payload["height"]),
        "west": b4326[0],
        "south": b4326[1],
        "east": b4326[2],
        "north": b4326[3],
        "bounds_native": [float(v) for v in (payload.get("bounds") or [])],
        "bands": [str(v) for v in (payload.get("bands") or [])],
        "dtype": str(payload.get("dtype") or "uint16"),
        "nodata": payload.get("nodata", 0),
        "scale": payload.get("scale", 0.0001),
        "acquired_at": normalize_acquired_at(payload.get("acquired_at")) if payload.get("acquired_at") else None,
        "scene_ids": [str(v) for v in (payload.get("scene_ids") or [])],
        "tiles": [str(v) for v in (payload.get("tiles") or [])],
        "land_ids": [str(v) for v in (payload.get("land_ids") or [])],
        "parcel_count": payload.get("parcel_count"),
        "valid_pixel_count": payload.get("valid_pixel_count"),
        "mask_pixel_count": payload.get("mask_pixel_count"),
        "mask_buffer_m": payload.get("mask_buffer_m"),
        "format_version": int(payload.get("format_version") or 1),
    }


def apply_project_scene_cog(payload: dict[str, Any]) -> str:
    """写入项目级 COG 元数据；表尚未创建时记录并跳过（不触发重试）。"""
    params = project_scene_cog_params(payload)
    session = SyncSession()
    try:
        session.execute(_PROJECT_SCENE_COG_UPSERT, params)
        session.commit()
        return "upserted"
    except Exception as exc:
        session.rollback()
        msg = str(exc)
        if "project_scene_cogs" in msg and ("does not exist" in msg or "UndefinedTable" in msg):
            logger.warning("project_scene_cogs_table_missing key=%s", params["oss_key"])
            return "table_missing"
        raise
    finally:
        session.close()



# ---------------------------------------------------------------- project harvest (proj_ts_m1_v1)
_PH_STAT_COLS = (
    "run_id", "land_id", "obs_date", "block_key", "weight_px", "area_mu", "crop_mu", "high_mu",
    "medium_mu", "low_mu", "unharvested_mu", "cloud_mu", "noncrop_mu", "harvested_pct",
    "cloud_pct", "peak_ndvi_median", "is_pick",
)
_PH_SUM_COLS = (
    "run_id", "obs_date", "scope_type", "scope_key", "parcel_count", "area_mu", "crop_mu",
    "high_mu", "medium_mu", "low_mu", "unharvested_mu", "cloud_mu", "noncrop_mu", "harvested_pct",
)
_PH_RASTER_COLS = (
    "run_id", "block_key", "obs_date", "kind", "format", "oss_key", "crs", "width", "height",
    "west", "south", "east", "north",
)


def _insert_sql(table: str, cols: tuple[str, ...]):
    return text(
        f"INSERT INTO agric_satellite.{table} ({', '.join(cols)}) "
        f"VALUES ({', '.join(':' + c for c in cols)})"
    )


def project_harvest_rows(result: dict[str, Any], meta: dict[str, dict[str, Any]]) -> dict[str, list[dict]]:
    """result.json → 三张表的行（纯函数，便于测试与本地模拟）。"""
    from agric_satellite_analysis_common import project_harvest as ph

    run_id = str(result["run_id"])
    stats = []
    for r in result.get("stats") or []:
        stats.append({c: r.get(c) for c in _PH_STAT_COLS if c != "run_id"} | {"run_id": run_id})
    summaries = [
        {c: s.get(c) for c in _PH_SUM_COLS if c != "run_id"} | {"run_id": run_id}
        for s in ph.build_summaries(result.get("stats") or [], meta, str(result["season_to"]))
    ]
    rasters = []
    for r in result.get("rasters") or []:
        w, so, e, n = r["bounds_4326"]
        rasters.append(
            {c: r.get(c) for c in _PH_RASTER_COLS if c in r and c != "run_id"}
            | {"run_id": run_id, "west": w, "south": so, "east": e, "north": n}
        )
    return {"stats": stats, "summaries": summaries, "rasters": rasters}


def _ph_table_missing(exc: Exception) -> bool:
    msg = str(exc)
    return "project_" in msg and ("does not exist" in msg or "UndefinedTable" in msg or "UndefinedColumn" in msg)


def apply_project_harvest_result(payload: dict[str, Any]) -> str:
    """下载机收获分析回执：running/failed 只更新运行状态；succeeded 读 OSS result.json 写统计/汇总/栅格并切换 is_current。"""
    run_id = str(payload.get("run_id") or "")
    if not run_id:
        raise ValueError("project_harvest_result missing run_id")
    status = str(payload.get("status") or "")
    session = SyncSession()
    try:
        if status == "running":
            session.execute(
                text(
                    "UPDATE agric_satellite.project_harvest_runs SET status='running', "
                    "started_at=COALESCE(started_at, now()) WHERE run_id=CAST(:r AS uuid) AND status IN ('queued','running')"
                ),
                {"r": run_id},
            )
            session.commit()
            return "running"
        if status != "succeeded":
            session.execute(
                text(
                    "UPDATE agric_satellite.project_harvest_runs SET status='failed', error=:e, finished_at=now() "
                    "WHERE run_id=CAST(:r AS uuid) AND status <> 'succeeded'"
                ),
                {"r": run_id, "e": str(payload.get("error") or "failed")[:4000]},
            )
            session.commit()
            return "failed"
        key = str(payload.get("result_oss_key") or "")
        result = json.loads(get_storage().get_bytes(key))
        run = session.execute(
            text(
                "SELECT group_id, dedup_hash, method_version FROM agric_satellite.project_harvest_runs "
                "WHERE run_id=CAST(:r AS uuid)"
            ),
            {"r": run_id},
        ).mappings().first()
        if run is None:
            logger.warning("project_harvest_run_unknown run_id=%s", run_id)
            return "unknown_run"
        meta = {
            str(m["land_id"]): dict(m)
            for m in session.execute(
                text(
                    "SELECT land_id, land_status, town_name, village_name FROM agric_satellite.project_parcel_dedup "
                    "WHERE group_id=:g AND dedup_hash=:h"
                ),
                {"g": run["group_id"], "h": run["dedup_hash"]},
            ).mappings()
        }
        rows = project_harvest_rows(result, meta)
        for table in ("project_harvest_parcel_stats", "project_harvest_summaries", "project_harvest_rasters"):
            session.execute(text(f"DELETE FROM agric_satellite.{table} WHERE run_id=CAST(:r AS uuid)"), {"r": run_id})
        if rows["stats"]:
            session.execute(_insert_sql("project_harvest_parcel_stats", _PH_STAT_COLS), rows["stats"])
        if rows["summaries"]:
            session.execute(_insert_sql("project_harvest_summaries", _PH_SUM_COLS), rows["summaries"])
        if rows["rasters"]:
            session.execute(_insert_sql("project_harvest_rasters", _PH_RASTER_COLS), rows["rasters"])
        pick_dates: dict[str, int] = {}
        for r in result.get("stats") or []:
            if r.get("is_pick"):
                pick_dates[str(r["obs_date"])] = pick_dates.get(str(r["obs_date"]), 0) + 1
        session.execute(
            text(
                "UPDATE agric_satellite.project_harvest_runs SET status='succeeded', finished_at=now(), error=NULL, "
                "result_oss_key=:k, valid_dates=CAST(:vd AS date[]), blocks=CAST(:b AS jsonb), "
                "thresholds=CAST(:t AS jsonb), scenes=CAST(:s AS jsonb), extras=CAST(:x AS jsonb) "
                "WHERE run_id=CAST(:r AS uuid)"
            ),
            {
                "r": run_id,
                "k": key,
                "vd": "{" + ",".join(result.get("valid_dates") or []) + "}",
                "b": json.dumps(result.get("blocks") or [], ensure_ascii=False),
                "t": json.dumps(result.get("thresholds") or {}),
                "s": json.dumps(result.get("scenes") or {}, ensure_ascii=False),
                "x": json.dumps(
                    {"pick_dates": pick_dates, "unassigned_land_ids": result.get("unassigned_land_ids") or [],
                     "elapsed_s": result.get("elapsed_s")}
                ),
            },
        )
        session.execute(
            text(
                "UPDATE agric_satellite.project_harvest_runs SET is_current=false "
                "WHERE group_id=:g AND method_version=:m AND is_current AND run_id<>CAST(:r AS uuid)"
            ),
            {"g": run["group_id"], "m": run["method_version"], "r": run_id},
        )
        session.execute(
            text("UPDATE agric_satellite.project_harvest_runs SET is_current=true WHERE run_id=CAST(:r AS uuid)"),
            {"r": run_id},
        )
        session.commit()
        return "succeeded"
    except Exception as exc:
        session.rollback()
        if _ph_table_missing(exc):
            logger.warning("project_harvest_tables_missing run_id=%s", run_id)
            return "table_missing"
        raise
    finally:
        session.close()


def _apply_domain_from_payload(
    payload: dict[str, Any] | None,
    *,
    status: str = "success",
) -> dict[str, Any]:
    """按业务类型分发天气、土壤和报告回执，并跳过不完整的 OSS 占位数据。"""
    stats: dict[str, Any] = {}
    if not payload or not isinstance(payload, dict):
        return stats
    kind = payload.get("kind")
    if kind == "weather_daily":
        if payload.get("oss_fallback") or payload.get("truncated"):
            stats["weather"] = "skipped_fallback_stub"
            return stats
        n = apply_weather_payload(payload)
        stats["weather_rows"] = n
    elif kind == "soil_profile":
        if payload.get("oss_fallback") or payload.get("truncated"):
            stats["soil"] = "skipped_fallback_stub"
            return stats
        apply_soil_payload(payload)
        stats["soil"] = "upserted"
    elif kind == "assessment_report":
        # PDF已存入OSS；作业行只在API侧数据库，因此由跨主机回执携带的job_id回写状态。
        job_updated = _apply_assessment_job_progress(payload, status=status)
        stats["assessment_report"] = {
            "recorded": True,
            "job_id": payload.get("job_id"),
            "job_updated": job_updated,
            "object_key": payload.get("object_key"),
            "public_url": payload.get("public_url"),
            "score": payload.get("score"),
            "grade": payload.get("grade"),
            "filename": payload.get("filename"),
        }
    elif kind == "project_harvest_result":
        stats["project_harvest_result"] = apply_project_harvest_result(payload)
    elif kind == "project_scene_cog":
        stats["project_scene_cog"] = apply_project_scene_cog(payload)
    elif kind == "season_growth_report":
        job_updated = _apply_season_growth_job_progress(payload, status=status)
        stats["season_growth_report"] = {
            "recorded": True,
            "job_id": payload.get("job_id"),
            "job_updated": job_updated,
            "object_key": payload.get("object_key"),
            "public_url": payload.get("public_url"),
            "filename": payload.get("filename"),
            "one_liner": payload.get("one_liner"),
        }
    return stats




def apply_domain_from_payload(
    payload: dict[str, Any] | None,
    *,
    status: str = "success",
) -> dict[str, Any]:
    """公开的业务回执适配入口，统一转交天气、土壤和报告结果分发器。"""
    return _apply_domain_from_payload(payload, status=status)


def _download_and_apply_oss(
    oss_urls: dict[str, Any] | None, *, status: str
) -> tuple[dict[str, Any], int, list[str], dict[str, str]]:
    """逐标签读取OSS JSON，并为队列消费者区分可重试故障和永久拒绝。"""
    downloaded: dict[str, Any] = {}
    scene_upserts = 0
    retryable_failures: list[str] = []
    permanent_rejections: dict[str, str] = {}
    # 单个对象失败不阻断同一回执中的其他场景；最终由消费者统一决定重试或隔离。
    for label, url in (oss_urls or {}).items():
        if not url or not str(url).startswith("http"):
            downloaded[label] = {"permanent_rejection": "invalid_url"}
            permanent_rejections[label] = "invalid_url"
            continue
        url_l = str(url).lower().split("?", 1)[0]
        if label in ("assessment_pdf", "season_growth_pdf") or url_l.endswith(".pdf"):
            downloaded[label] = {
                "link_only": True,
                "url": url,
                "content_type": "application/pdf",
            }
            continue
        try:
            data = _download_json(str(url))
        except PermanentResultPayloadError as exc:
            downloaded[label] = {"permanent_rejection": exc.reason}
            permanent_rejections[label] = exc.reason
            continue
        if data is None:
            downloaded[label] = {"download_failed": True, "url": url}
            retryable_failures.append(label)
            continue
        downloaded[label] = data

        if isinstance(data, dict) and data.get("kind") in (
            "weather_daily",
            "soil_profile",
        ):
            try:
                stats = _apply_domain_from_payload(data, status=status)
                downloaded[label] = {"applied": True, **stats}
            except Exception as exc:
                logger.exception(
                    "domain_apply_from_oss_failed label=%s err=%s", label, exc
                )
                downloaded[label] = {"apply_failed": True, "error": str(exc)[:300]}
                retryable_failures.append(label)
            continue

        if _is_lonlat_scene_product(data):
            try:
                key = data.get("json_oss_key") if isinstance(data, dict) else None
                apply_parcel_scene_product(data, json_oss_key=key)
                scene_upserts += 1
            except Exception as exc:
                logger.exception(
                    "parcel_scene_upsert_failed label=%s err=%s", label, exc
                )
                downloaded[label] = {
                    "download_ok": True,
                    "upsert_failed": True,
                    "error": str(exc)[:300],
                }
                retryable_failures.append(label)
    return downloaded, scene_upserts, retryable_failures, permanent_rejections


def apply_result_envelope(envelope: dict[str, Any]) -> dict[str, Any]:
    """统一解析任务回执并分发场景、天气、土壤及报告结果。

    兼容直接业务对象、MQ外层回执、嵌套apply对象和 lonlat_v1/lonlat_columns_v1 场景列表。
    返回处理统计；仅有派发凭证或没有业务载荷时标记为跳过。
    """
    if not isinstance(envelope, dict):
        return {"skipped": True, "reason": "non_object"}

    # 兼容由apply包裹的历史/内部回执，递归复用同一套类型和状态归一化逻辑。
    if isinstance(envelope.get("apply"), dict) and "kind" not in envelope:
        inner = apply_result_envelope(envelope["apply"])
        return {"apply": inner}

    status = str(envelope.get("status") or "success")
    if status in ("ok", "succeeded", "done"):
        status = "success"
    if status in ("error", "failed", "failure"):
        status = "failed"

    stats: dict[str, Any] = {}
    scene_land_ids: set[str] = set()

    # 直接业务对象无需再解包，按其kind分发后即可结束本次处理。
    if envelope.get("kind") in (
        "weather_daily",
        "soil_profile",
        "assessment_report",
        "season_growth_report",
        "project_scene_cog",
        "project_harvest_result",
    ):
        stats["domain"] = _apply_domain_from_payload(envelope, status=status)
        return stats

    # 内联场景列表只接受格式有效的 lonlat 产品，避免把任意对象写入场景表。
    scenes = envelope.get("scenes")
    if isinstance(scenes, list):
        n = 0
        for obj in scenes:
            if _is_lonlat_scene_product(obj):
                apply_parcel_scene_product(obj)
                if obj.get("land_id"):
                    scene_land_ids.add(str(obj["land_id"]))
                n += 1
        if n:
            stats["scene_upserts"] = n

    oss_urls = envelope.get("oss_urls")
    if isinstance(oss_urls, dict) and oss_urls:
        (
            downloaded,
            scene_n,
            retryable_failures,
            permanent_rejections,
        ) = _download_and_apply_oss(oss_urls, status=status)
        # 返回天气实际入库行数，供 API 在同一结果链路触发干旱预警重算。
        weather_n = sum(
            int(item.get("weather_rows") or 0)
            for item in downloaded.values()
            if isinstance(item, dict)
        )
        stats["oss"] = {
            "labels": list(downloaded.keys()),
            "scene_upserts": scene_n,
            "weather_upserts": weather_n,
        }
        if retryable_failures:
            stats["oss"]["retryable_failures"] = retryable_failures
        if permanent_rejections:
            stats["oss"]["permanent_rejections"] = permanent_rejections
        if scene_n:
            stats["scene_upserts"] = stats.get("scene_upserts", 0) + scene_n
            # 外层回执可能没有地块 ID，保留已经成功写入的场景归属供后台计算。
            scene_land_ids.update(
                str(item["land_id"]) for item in downloaded.values()
                if _is_lonlat_scene_product(item) and item.get("land_id")
            )
        if weather_n:
            stats["weather_upserts"] = weather_n

    inline = envelope.get("payload")
    if inline is None:
        inline = envelope.get("inline")
    if isinstance(inline, dict):
        # 报告载荷未带作业ID时使用外层extras补齐，确保完成回执能更新原作业。
        extras = envelope.get("extras")
        if (
            inline.get("kind") in ("assessment_report", "season_growth_report")
            and not inline.get("job_id")
            and isinstance(extras, dict)
            and extras.get("job_id")
        ):
            inline = {**inline, "job_id": extras.get("job_id")}
        if (
            inline.get("kind") in ("assessment_report", "season_growth_report")
            and status != "success"
            and envelope.get("error")
            and not inline.get("error")
        ):
            inline = {**inline, "error": envelope.get("error")}
        stats["domain"] = _apply_domain_from_payload(inline, status=status)

    if scene_land_ids:
        stats["scene_land_ids"] = sorted(scene_land_ids)

    if not stats:
        # 仅包含派发凭证的消息不是业务结果，不能误当作入库失败或成功回执。
        if envelope.get("dispatched") or envelope.get("celery_id"):
            return {"skipped": True, "reason": "dispatch_ack"}
        return {"skipped": True, "reason": "no_domain_payload"}
    return stats


def apply_complete_result(result: dict[str, Any] | None) -> dict[str, Any]:
    """应用 work_items 的 complete.result；单条回执异常会记录日志并返回错误摘要。"""
    if not result:
        return {"skipped": True, "reason": "empty"}
    try:
        out = apply_result_envelope(result)
        logger.info("complete_result_applied stats=%s", out)
        return out
    except Exception as exc:
        logger.exception("complete_result_apply_failed err=%s", exc)
        return {"error": str(exc)[:500]}


def handle_result_message_dict(payload: dict[str, Any]) -> dict[str, Any]:
    """处理原始 ResultMessage 字典，但不写 mq_task_results 去重记录。"""
    return apply_result_envelope(payload)
