"""Weather data tasks - fetch from Open-Meteo (primary) / NASA POWER (fallback).

Daily polling + historical backfill via Celery Beat. When Open-Meteo is
rate-limited, returns HTTP errors, or yields no usable rows, the fetch falls
back to NASA POWER daily point so bootstrap / assessment can still get
``weather_daily`` rows.
"""

from __future__ import annotations

from datetime import date, datetime, timedelta, timezone
from decimal import Decimal
from zoneinfo import ZoneInfo

import httpx
import structlog
from celery import group
from sqlalchemy import select, text
from sqlalchemy.dialects.postgresql import insert as pg_insert

from agric_satellite_analysis_common.scheduled_land_filter import (
    MAX_SCHEDULE_LAND_AREA_MU,
    is_scheduled_land_allowed,
    scheduled_date_window,
    scheduled_land_sql,
)
from agric_satellite_analysis_common.weather_daily_limit import (
    DAILY_API_LIMIT_MESSAGE,
    mark_weather_daily_limit_reached,
    weather_daily_limit_reached,
)
from agric_satellite_analysis_common.weather_window import (
    resolve_historical_weather_window,
)
from app.core.admin_task_tracking import track_admin_task_run
from app.core.config import settings
from app.core.geo import geojson_to_shape
from app.worker import celery_app

logger = structlog.get_logger()

# Open-Meteo daily variables (natively available as daily aggregates)
DAILY_VARIABLES = [
    "temperature_2m_min",
    "temperature_2m_max",
    "temperature_2m_mean",
    "precipitation_sum",
    "et0_fao_evapotranspiration",
    "shortwave_radiation_sum",
    "wind_speed_10m_max",
]

# Open-Meteo hourly variables (soil, VPD, cloud - aggregated to daily by us)
HOURLY_VARIABLES = [
    "soil_temperature_0cm",
    "soil_temperature_6cm",
    "soil_temperature_18cm",
    "soil_temperature_54cm",
    "soil_moisture_0_to_1cm",
    "soil_moisture_1_to_3cm",
    "soil_moisture_3_to_9cm",
    "soil_moisture_9_to_27cm",
    "soil_moisture_27_to_81cm",
    "vapour_pressure_deficit",
    "cloud_cover",
]

# Mapping from Open-Meteo response keys to our DB column names
DAILY_VARIABLE_MAP = {
    "temperature_2m_min": "temperature_2m_min",
    "temperature_2m_max": "temperature_2m_max",
    "temperature_2m_mean": "temperature_2m_mean",
    "precipitation_sum": "precipitation_sum",
    "et0_fao_evapotranspiration": "et0_fao_mm",
    "shortwave_radiation_sum": "shortwave_radiation_sum",
    "wind_speed_10m_max": "wind_speed_10m_max",
}

HOURLY_VARIABLE_MAP = {
    "soil_temperature_0cm": "soil_temperature_0cm",
    "soil_temperature_6cm": "soil_temperature_6cm",
    "soil_temperature_18cm": "soil_temperature_18cm",
    "soil_temperature_54cm": "soil_temperature_54cm",
    "soil_moisture_0_to_1cm": "soil_moisture_0_1cm",
    "soil_moisture_1_to_3cm": "soil_moisture_1_3cm",
    "soil_moisture_3_to_9cm": "soil_moisture_3_9cm",
    "soil_moisture_9_to_27cm": "soil_moisture_9_27cm",
    "soil_moisture_27_to_81cm": "soil_moisture_27_81cm",
    "vapour_pressure_deficit": "vapor_pressure_deficit",
    "cloud_cover": "cloud_cover_mean",
}

# NASA POWER daily point parameters (community=AG). Cap is 20 per request.
# Depths for TSOIL* are approximate vs Open-Meteo soil layers; unmatched
# Open-Meteo fields (FAO ET0, fine soil-moisture layers) stay null.
NASA_POWER_PARAMETERS = [
    "T2M",
    "T2M_MAX",
    "T2M_MIN",
    "PRECTOTCORR",
    "ALLSKY_SFC_SW_DWN",
    "WS10M_MAX",
    "CLOUD_AMT",
    "TS",
    "TSOIL1",
    "TSOIL2",
    "TSOIL3",
    "SFMC",
    "T2MDEW",
    "RH2M",
]

NASA_POWER_FILL_VALUE = -999.0



def _get_db_session():
    from app.core.database_sync import SyncSession

    return SyncSession()


def _http_only_weather() -> bool:
    """True when download must not use SyncSession (reads or writes)."""
    try:
        from agric_satellite_analysis_common.internal_api import (
            ingest_pg_reads_allowed,
            ingest_pg_writes_enabled,
            internal_api_enabled,
        )

        if not internal_api_enabled():
            return False
        if not ingest_pg_writes_enabled() or not ingest_pg_reads_allowed():
            return True
        # Prefer HTTP geom even when PG still allowed — caller decides.
        return False
    except ImportError:
        return False


def _resolve_land_lat_lon(land_id: str, session=None) -> tuple[float, float] | None:
    """Centroid (lat, lon) via internal JSONB boundary API or local data."""
    try:
        from agric_satellite_analysis_common.internal_api import land_geom, internal_api_enabled

        if internal_api_enabled():
            g = land_geom(land_id)
            lat, lon = g.get("centroid_lat"), g.get("centroid_lon")
            if lat is not None and lon is not None:
                return float(lat), float(lon)
    except Exception as exc:
        logger.warning(
            "weather_land_geom_http_failed",
            land_id=land_id,
            error=str(exc),
        )
        try:
            from agric_satellite_analysis_common.internal_api import ingest_pg_reads_allowed

            if not ingest_pg_reads_allowed():
                return None
        except ImportError:
            pass

    if session is None:
        return None
    from app.models.tables import LandParcel

    land = session.get(LandParcel, land_id)
    if not land or land.deleted_at is not None:
        return None
    geom_shape = geojson_to_shape(land.boundary_geojson)
    if geom_shape is None:
        return None
    centroid = geom_shape.centroid
    return float(centroid.y), float(centroid.x)


def _rows_to_weather_payload(land_id: str, records: list[dict]) -> dict:
    """Serialize in-memory weather records for results/apply."""
    rows = []
    for r in records:
        rows.append(
            {
                "land_id": land_id,
                "date": r["date"].isoformat()
                if hasattr(r["date"], "isoformat")
                else str(r["date"])[:10],
                "latitude": float(r["latitude"]) if r.get("latitude") is not None else None,
                "longitude": float(r["longitude"])
                if r.get("longitude") is not None
                else None,
                "temperature_2m_min": r.get("temperature_2m_min"),
                "temperature_2m_max": r.get("temperature_2m_max"),
                "temperature_2m_mean": r.get("temperature_2m_mean"),
                "precipitation_sum": r.get("precipitation_sum"),
                "et0_fao_mm": r.get("et0_fao_mm"),
                "soil_temperature_0cm": r.get("soil_temperature_0cm"),
                "soil_temperature_6cm": r.get("soil_temperature_6cm"),
                "soil_temperature_18cm": r.get("soil_temperature_18cm"),
                "soil_temperature_54cm": r.get("soil_temperature_54cm"),
                "soil_moisture_0_1cm": r.get("soil_moisture_0_1cm"),
                "soil_moisture_1_3cm": r.get("soil_moisture_1_3cm"),
                "soil_moisture_3_9cm": r.get("soil_moisture_3_9cm"),
                "soil_moisture_9_27cm": r.get("soil_moisture_9_27cm"),
                "soil_moisture_27_81cm": r.get("soil_moisture_27_81cm"),
                "vapor_pressure_deficit": r.get("vapor_pressure_deficit"),
                "shortwave_radiation_sum": r.get("shortwave_radiation_sum"),
                "wind_speed_10m_max": r.get("wind_speed_10m_max"),
                "cloud_cover_mean": r.get("cloud_cover_mean"),
                "gdd_daily": r.get("gdd_daily"),
                "gdd_cumulative": r.get("gdd_cumulative"),
                "heat_stress_flag": r.get("heat_stress_flag"),
                "source": r.get("source") or "open-meteo",
                "model_used": r.get("model_used"),
            }
        )
    return {"kind": "weather_daily", "land_id": land_id, "rows": rows}


def _calculate_gdd(
    t_max: float | None, t_min: float | None, base: float = 10.0
) -> float | None:
    """Calculate daily Growing Degree Days."""
    if t_max is None or t_min is None:
        return None
    avg = (float(t_max) + float(t_min)) / 2.0
    return max(0.0, avg - base)


def _is_daily_api_limit_response(response: httpx.Response | None) -> bool:
    """只识别天气供应商明确返回的“当天配额耗尽”响应。"""
    return bool(
        response is not None
        and response.status_code == 429
        and DAILY_API_LIMIT_MESSAGE in response.text
    )


def _fetch_open_meteo(
    latitude: float,
    longitude: float,
    start_date: date,
    end_date: date,
    *,
    use_archive: bool = False) -> dict:
    """Fetch weather data from Open-Meteo API (synchronous for Celery).

    Requests daily variables natively and hourly variables (soil, VPD, cloud)
    separately, then aggregates hourly → daily averages.
    """
    base_url = (
        settings.open_meteo_archive_url
        if use_archive
        else settings.open_meteo_forecast_url
    )

    params: dict = {
        "latitude": latitude,
        "longitude": longitude,
        "start_date": start_date.isoformat(),
        "end_date": end_date.isoformat(),
        "daily": ",".join(DAILY_VARIABLES),
        "hourly": ",".join(HOURLY_VARIABLES),
        "timezone": "UTC",
    }
    if settings.open_meteo_api_key:
        params["apikey"] = settings.open_meteo_api_key

    with httpx.Client(timeout=30.0) as client:
        response = client.get(base_url, params=params)
        response.raise_for_status()
        data = response.json()

    # Aggregate hourly → daily for soil/VPD/cloud variables
    hourly = data.get("hourly", {})
    hourly_times = hourly.get("time", [])
    if hourly_times:
        # Group hourly values by date, compute daily mean
        from collections import defaultdict

        daily_agg: dict[str, dict[str, list[float]]] = defaultdict(
            lambda: defaultdict(list)
        )
        for i, ts in enumerate(hourly_times):
            day = ts[:10]  # "YYYY-MM-DD"
            for var in HOURLY_VARIABLES:
                vals = hourly.get(var)
                if vals and i < len(vals) and vals[i] is not None:
                    daily_agg[day][var].append(vals[i])

        # Inject aggregated hourly data into the daily section
        daily = data.setdefault("daily", {})
        daily_dates = daily.get("time", [])
        for var in HOURLY_VARIABLES:
            daily[var] = [
                round(sum(daily_agg[d][var]) / len(daily_agg[d][var]), 4)
                if daily_agg[d][var]
                else None
                for d in daily_dates
            ]

    return data


def _nasa_power_value(raw: object) -> float | None:
    """Convert a NASA POWER scalar, treating fill_value as missing."""
    if raw is None:
        return None
    try:
        val = float(raw)
    except (TypeError, ValueError):
        return None
    if val == NASA_POWER_FILL_VALUE:
        return None
    return val


def _vapor_pressure_deficit_kpa(
    t_mean_c: float | None, t_dew_c: float | None
) -> float | None:
    """Tetens VPD (kPa) from air temperature and dew point; matches Open-Meteo units."""
    if t_mean_c is None or t_dew_c is None:
        return None
    import math

    def _es(t: float) -> float:
        return 0.6108 * math.exp((17.27 * t) / (t + 237.3))

    return round(max(0.0, _es(float(t_mean_c)) - _es(float(t_dew_c))), 4)


def _fetch_nasa_power(
    latitude: float,
    longitude: float,
    start_date: date,
    end_date: date,
) -> dict:
    """Fetch daily weather from NASA POWER and normalize to Open-Meteo-like daily dict.

    Returns ``{"daily": {"time": [...], <db_or_api_key>: [...]}, "provider": "nasa-power"}``.
    Fields NASA cannot supply (FAO ET0, fine soil-moisture layers) are omitted /
    left null by the caller.
    """
    params = {
        "parameters": ",".join(NASA_POWER_PARAMETERS),
        "community": "AG",
        "longitude": longitude,
        "latitude": latitude,
        "start": start_date.strftime("%Y%m%d"),
        "end": end_date.strftime("%Y%m%d"),
        "format": "JSON",
    }
    url = settings.nasa_power_daily_url
    with httpx.Client(timeout=60.0) as client:
        response = client.get(url, params=params)
        response.raise_for_status()
        payload = response.json()

    parameter = (payload.get("properties") or {}).get("parameter") or {}
    if not parameter:
        messages = payload.get("messages") or payload.get("header") or "empty"
        raise ValueError(f"NASA POWER returned no parameter block: {messages}")

    # Union of YYYYMMDD keys across requested series, sorted chronologically.
    date_keys: set[str] = set()
    for series in parameter.values():
        if isinstance(series, dict):
            date_keys.update(str(k) for k in series.keys())
    if not date_keys:
        raise ValueError("NASA POWER parameter series are empty")

    sorted_keys = sorted(date_keys)
    times = [f"{k[0:4]}-{k[4:6]}-{k[6:8]}" for k in sorted_keys]

    def series_for(name: str) -> list[float | None]:
        raw = parameter.get(name) or {}
        return [_nasa_power_value(raw.get(k)) for k in sorted_keys]

    t_mean = series_for("T2M")
    t_dew = series_for("T2MDEW")
    vpd = [
        _vapor_pressure_deficit_kpa(tm, td) for tm, td in zip(t_mean, t_dew)
    ]

    # Keys match DAILY_VARIABLE_MAP / HOURLY_VARIABLE_MAP API names so the
    # shared upsert loop can treat NASA like post-aggregated Open-Meteo.
    daily = {
        "time": times,
        "temperature_2m_min": series_for("T2M_MIN"),
        "temperature_2m_max": series_for("T2M_MAX"),
        "temperature_2m_mean": t_mean,
        "precipitation_sum": series_for("PRECTOTCORR"),
        # et0_fao_evapotranspiration intentionally omitted (no FAO ET0 in POWER).
        "shortwave_radiation_sum": series_for("ALLSKY_SFC_SW_DWN"),
        "wind_speed_10m_max": series_for("WS10M_MAX"),
        "soil_temperature_0cm": series_for("TS"),
        "soil_temperature_6cm": series_for("TSOIL1"),
        "soil_temperature_18cm": series_for("TSOIL2"),
        "soil_temperature_54cm": series_for("TSOIL3"),
        "soil_moisture_0_to_1cm": series_for("SFMC"),
        # Deeper OM moisture layers have no POWER equivalent → stay null.
        "vapour_pressure_deficit": vpd,
        "cloud_cover": series_for("CLOUD_AMT"),
    }
    return {"daily": daily, "provider": "nasa-power", "raw_header": payload.get("header")}


def _daily_has_usable_rows(daily: dict | None) -> bool:
    """True when daily payload has at least one dated row."""
    return bool(daily and daily.get("time"))


@celery_app.task(
    name="app.tasks.weather.fetch_weather_for_land",
    bind=True,
    max_retries=3,
    default_retry_delay=60)
def fetch_weather_for_land(
    self,
    land_id: str,
    backfill_days: int = 0,
    date_from: str | date | None = None,
    date_to: str | date | None = None,
    bypass_schedule_land_filter: bool = False,
    bootstrap_http: bool = False,
) -> dict:
    """Fetch weather data from Open-Meteo for a single land parcel.

    Args:
        land_id: Canonical ``land_parcels.land_id``.
        backfill_days: If >0, fetch last N days via archive API.
            If 0, fetch yesterday + today via forecast API.
        date_from/date_to: Explicit historical window used by an RS task. When
            either is supplied, the archive API is used for that same window.

    Returns:
        dict with land_id, rows_upserted, status.
    """
    # Open-Meteo 日配额耗尽时不再直接跳过：后面走 NASA POWER 兜底。
    open_meteo_blocked = weather_daily_limit_reached()
    if open_meteo_blocked:
        logger.info(
            "weather_fetch_skipped_daily_api_limit",
            land_id=land_id,
        )

    from app.models.tables import WeatherDaily

    http_only = bootstrap_http or _http_only_weather()
    session = None if http_only else _get_db_session()
    try:
        if http_only:
            from agric_satellite_analysis_common.internal_api import resolve_land

            remote = resolve_land(land_id=land_id)
            if not bypass_schedule_land_filter and not is_scheduled_land_allowed(
                remote.get("base_id"), remote.get("land_area_mu")
            ):
                logger.info(
                    "weather_land_filtered",
                    land_id=land_id,
                    base_id=remote.get("base_id"),
                    land_area_mu=remote.get("land_area_mu"),
                )
                return {
                    "land_id": land_id,
                    "rows_upserted": 0,
                    "status": "skipped",
                    "reason": "land_filtered",
                }
        elif session is not None:
            from app.models.tables import LandParcel

            land = session.get(LandParcel, land_id)
            if not land or (
                not bypass_schedule_land_filter
                and not is_scheduled_land_allowed(land.base_id, land.land_area_mu)
            ):
                logger.info("weather_land_filtered", land_id=land_id)
                return {
                    "land_id": land_id,
                    "rows_upserted": 0,
                    "status": "skipped",
                    "reason": "land_filtered",
                }
        coords = _resolve_land_lat_lon(land_id, session=session)
        if coords is None:
            logger.warning("weather_land_not_found", land_id=land_id)
            return {"land_id": land_id, "rows_upserted": 0, "status": "skipped"}
        lat, lon = coords

        today = datetime.now(ZoneInfo("Asia/Shanghai")).date()
        if backfill_days > 0 or date_from is not None or date_to is not None:
            # 遥感任务传入的日期窗口优先级最高；统一裁剪到昨天，避免把当天
            # 的预报误当成已归档实况，同时保留前端当天预报查询能力。
            window = resolve_historical_weather_window(
                today=today,
                days=backfill_days or None,
                date_from=date_from,
                date_to=date_to,
            )
            start_date = window.start
            end_date = window.end
            use_archive = True
        else:
            window = None
            start_date = today - timedelta(days=1)
            end_date = today
            use_archive = False

        logger.info(
            "weather_fetch_start",
            land_id=land_id,
            lat=lat,
            lon=lon,
            start=start_date.isoformat(),
            end=end_date.isoformat(),
            archive=use_archive)

        source = "open-meteo"
        model_used = "best_match"
        fallback_reason: str | None = None
        data: dict | None = None
        open_meteo_http_error: httpx.HTTPStatusError | None = None

        if open_meteo_blocked:
            fallback_reason = "daily_api_limit_reached"
        else:
            try:
                data = _fetch_open_meteo(
                    lat, lon, start_date, end_date, use_archive=use_archive
                )
                if not _daily_has_usable_rows(data.get("daily")):
                    logger.warning("weather_no_daily_data", land_id=land_id)
                    fallback_reason = "no_data"
                    data = None
            except httpx.HTTPStatusError as e:
                open_meteo_http_error = e
                if _is_daily_api_limit_response(e.response):
                    marked = mark_weather_daily_limit_reached()
                    logger.warning(
                        "weather_daily_api_limit_reached",
                        land_id=land_id,
                        marked=marked,
                        detail=DAILY_API_LIMIT_MESSAGE,
                    )
                    fallback_reason = "daily_api_limit_reached"
                else:
                    logger.error(
                        "weather_api_error",
                        land_id=land_id,
                        status=e.response.status_code,
                        detail=str(e),
                    )
                    fallback_reason = f"http_{e.response.status_code}"
                data = None
            except Exception as e:
                logger.error(
                    "weather_fetch_error",
                    land_id=land_id,
                    error=str(e),
                    exc_info=True,
                )
                fallback_reason = "open_meteo_error"
                data = None

        if data is None:
            reason = fallback_reason or "unknown"
            logger.info(
                "weather_fetch_fallback_nasa_power",
                land_id=land_id,
                reason=reason,
                start=start_date.isoformat(),
                end=end_date.isoformat(),
            )
            try:
                data = _fetch_nasa_power(lat, lon, start_date, end_date)
                source = "nasa-power"
                model_used = "merra2"
            except Exception as nasa_exc:
                logger.error(
                    "weather_nasa_power_fallback_failed",
                    land_id=land_id,
                    reason=reason,
                    error=str(nasa_exc),
                    exc_info=True,
                )
                if session is not None:
                    session.rollback()
                # Preserve Open-Meteo retry behaviour for transient HTTP errors
                # when the fallback also fails.
                if open_meteo_http_error is not None and not _is_daily_api_limit_response(
                    open_meteo_http_error.response
                ):
                    raise self.retry(
                        exc=open_meteo_http_error,
                        countdown=60 * (2**self.request.retries),
                    )
                return {
                    "land_id": land_id,
                    "rows_upserted": 0,
                    "status": "failed" if reason != "no_data" else "no_data",
                    "reason": reason,
                    "error": str(nasa_exc),
                }

        daily = data.get("daily")
        if not _daily_has_usable_rows(daily):
            logger.warning(
                "weather_no_daily_data",
                land_id=land_id,
                source=source,
            )
            return {
                "land_id": land_id,
                "rows_upserted": 0,
                "status": "no_data",
                "source": source,
            }

        # 累计 GDD 必须从窗口起点之前的最后一条记录接续；不能从窗口之后
        # 的最新记录倒推，否则前端选择较早年份时会出现累计值跳变。
        cumulative_gdd = 0.0
        if session is not None:
            last_gdd_row = session.execute(
                select(WeatherDaily.gdd_cumulative, WeatherDaily.date)
                .where(
                    WeatherDaily.land_id == land_id,
                    WeatherDaily.gdd_cumulative.isnot(None),
                    WeatherDaily.date < start_date,
                )
                .order_by(WeatherDaily.date.desc())
                .limit(1)
            ).first()
            cumulative_gdd = float(last_gdd_row[0]) if last_gdd_row else 0.0

        gdd_base = settings.weather_gdd_base_temp
        heat_threshold = settings.weather_heat_stress_threshold
        rows_upserted = 0
        pending_records: list[dict] = []

        for i, date_str in enumerate(daily["time"]):
            row_date = date.fromisoformat(date_str)

            # Extract raw variables from API response
            record: dict = {
                "land_id": land_id,
                "date": row_date,
                "latitude": Decimal(str(round(lat, 8))),
                "longitude": Decimal(str(round(lon, 8))),
                "source": source,
                "model_used": model_used,
                "updated_at": datetime.now(timezone.utc),
            }

            for api_key, db_col in DAILY_VARIABLE_MAP.items():
                values = daily.get(api_key)
                val = values[i] if values and i < len(values) else None
                record[db_col] = val

            for api_key, db_col in HOURLY_VARIABLE_MAP.items():
                values = daily.get(api_key)
                val = values[i] if values and i < len(values) else None
                record[db_col] = val

            # Compute derived indices
            t_max = record.get("temperature_2m_max")
            t_min = record.get("temperature_2m_min")
            gdd = _calculate_gdd(t_max, t_min, gdd_base)
            record["gdd_daily"] = gdd

            if gdd is not None:
                cumulative_gdd += gdd
            record["gdd_cumulative"] = round(cumulative_gdd, 1)

            # Heat stress flag
            if t_max is not None:
                record["heat_stress_flag"] = float(t_max) > heat_threshold
            else:
                record["heat_stress_flag"] = None

            rows_upserted += 1
            pending_records.append(record)

            if session is not None:
                # Upsert via INSERT ... ON CONFLICT DO UPDATE
                stmt = pg_insert(WeatherDaily).values(**record)
                stmt = stmt.on_conflict_do_update(
                    constraint="uq_weather_land_date",
                    set_={
                        k: v
                        for k, v in record.items()
                        if k not in ("land_id", "date")
                    },
                )
                session.execute(stmt)

        if session is not None:
            session.commit()
            _update_water_balance(session, land_id)
        else:
            # HTTP-only: push rows to API (water balance computed server-side)
            try:
                from agric_satellite_analysis_common.internal_api import apply_results, http_writes_enabled

                if pending_records and (bootstrap_http or http_writes_enabled()):
                    receipt = apply_results(_rows_to_weather_payload(land_id, pending_records))
                    if bootstrap_http and not receipt.get("ok"):
                        raise RuntimeError("API 未确认天气结果入库")
            except Exception as e:
                logger.warning(
                    "weather_http_apply_inline_failed",
                    land_id=land_id,
                    error=str(e),
                )
                return {
                    "land_id": land_id,
                    "rows_upserted": 0,
                    "status": "failed",
                    "error": str(e),
                }

        logger.info(
            "weather_fetch_complete",
            land_id=land_id,
            rows_upserted=rows_upserted,
            http_only=http_only,
            source=source,
            fallback_reason=fallback_reason,
        )
        return {
            "land_id": land_id,
            "rows_upserted": rows_upserted,
            "status": "success",
            "source": source,
            "fallback_reason": fallback_reason,
            "date_from": window.start.isoformat() if window else None,
            "date_to": window.end.isoformat() if window else None,
            "days": window.days if window else None,
            "pending_records": pending_records if http_only else None,
        }

    except httpx.HTTPStatusError as e:
        # Open-Meteo / NASA HTTP errors that escaped the inner try (e.g. after
        # fallback retry path). Keep previous retry / rate-limit semantics.
        if _is_daily_api_limit_response(e.response):
            marked = mark_weather_daily_limit_reached()
            logger.warning(
                "weather_daily_api_limit_reached",
                land_id=land_id,
                marked=marked,
                detail=DAILY_API_LIMIT_MESSAGE,
            )
            if session is not None:
                session.rollback()
            return {
                "land_id": land_id,
                "rows_upserted": 0,
                "status": "rate_limited",
                "reason": "daily_api_limit_reached",
                "error": DAILY_API_LIMIT_MESSAGE,
            }
        logger.error(
            "weather_api_error",
            land_id=land_id,
            status=e.response.status_code,
            detail=str(e))
        if session is not None:
            session.rollback()
        raise self.retry(exc=e, countdown=60 * (2**self.request.retries))

    except Exception as e:
        logger.error(
            "weather_fetch_error",
            land_id=land_id,
            error=str(e),
            exc_info=True)
        if session is not None:
            session.rollback()
        return {
            "land_id": land_id,
            "rows_upserted": 0,
            "status": "failed",
            "error": str(e),
        }
    finally:
        if session is not None:
            session.close()


def _update_water_balance(session, land_id: str) -> None:
    """Update rolling water balance for the whole land history.

    长时间天气图表依赖历史每一天的 30 日滚动值，因此不能只重算最近 90
    天；任务通常只回填一个窗口，但计算范围必须覆盖该地块的完整历史。
    """

    # Compute 30-day rolling water balance (precip - ET0)
    session.execute(
        text("""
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
            ) sub
            WHERE w.id = sub.id
        """),
        {"land_id": land_id})
    session.commit()


def _weather_execution_key(_args, _kwargs) -> str:
    return datetime.now(timezone(timedelta(hours=8))).date().isoformat()


@celery_app.task(name="app.tasks.weather.schedule_daily_weather_fetch", bind=True)
@track_admin_task_run(
    task_key="daily-weather",
    task_name="app.tasks.weather.schedule_daily_weather_fetch",
    execution_key=_weather_execution_key,
    params=lambda _args, _kwargs: {
        "as_of": datetime.now(timezone(timedelta(hours=8))).date().isoformat()
    },
)
def schedule_daily_weather_fetch(
    self, admin_task_run_id: str | None = None
) -> dict:
    """每日天气定时任务（Celery Beat，08:00 UTC）。

    配了 API_BASE_URL 时，地块清单走 Internal HTTP，不在下载机查库。
    """
    # Open-Meteo 日配额耗尽时仍派发任务：单地块 fetch 会走 NASA POWER 兜底。
    open_meteo_limited = weather_daily_limit_reached()
    if open_meteo_limited:
        logger.info(
            "weather_schedule_open_meteo_limited_nasa_fallback",
        )

    land_ids: list[str] = []
    date_windows: dict[str, dict[str, str]] = {}
    batch_size = settings.weather_batch_size
    http = False

    try:
        from agric_satellite_analysis_common.internal_api import internal_api_enabled, weather_land_ids

        if internal_api_enabled():
            # 向 API 要 land_id 和过期遥感窗口，不在本机 SELECT land_parcels。
            payload = weather_land_ids()
            items = payload.get("items") or []
            if items:
                for item in items:
                    if not isinstance(item, dict) or not item.get("land_id"):
                        continue
                    land_id = str(item["land_id"])
                    land_ids.append(land_id)
                    if item.get("date_from") and item.get("date_to"):
                        date_windows[land_id] = {
                            "date_from": str(item["date_from"])[:10],
                            "date_to": str(item["date_to"])[:10],
                        }
            else:
                # 兼容尚未升级的 API，旧格式仍执行每日昨日/今日拉取。
                land_ids = [str(x) for x in (payload.get("land_ids") or [])]
            batch_size = int(payload.get("batch_size") or batch_size)
            http = True
    except ImportError:
        pass

    if not http:
        # 未配 Internal HTTP 时才走本机库，仅给本地单机 compose 用
        session = _get_db_session()
        try:
            # 本地单机模式也按最新遥感日期计算增量窗口，确保天气与遥感
            # 任务覆盖同一段历史；Internal HTTP 模式走 API 同样的规则。
            rows = session.execute(
                text(
                    f"""
                    SELECT l.land_id, max(p.date)::date AS latest_date
                    FROM agric_satellite.land_parcels l
                    LEFT JOIN agric_satellite.parcel_scene_products p
                      ON p.land_id = l.land_id
                    WHERE l.deleted_at IS NULL
                      AND {scheduled_land_sql("l")}
                    GROUP BY l.land_id
                    ORDER BY l.land_id
                    """
                ),
                {"max_schedule_area_mu": MAX_SCHEDULE_LAND_AREA_MU},
            ).all()
            today = date.today()
            land_ids = [str(lid) for lid, _latest in rows]
            for land_id, latest in rows:
                window = scheduled_date_window(latest, today=today)
                if window:
                    date_windows[str(land_id)] = {
                        "date_from": window[0].isoformat(),
                        "date_to": window[1].isoformat(),
                    }
        finally:
            session.close()

    if not land_ids:
        logger.info("weather_schedule_no_lands", http=http)
        return {"lands": 0, "batches": 0, "http": http}

    batches = []
    for i in range(0, len(land_ids), batch_size):
        batch = land_ids[i : i + batch_size]
        task_group = group(
            fetch_weather_for_land.s(
                str(land_id), **date_windows.get(str(land_id), {})
            )
            for land_id in batch
        )
        batches.append(task_group)

    for batch in batches:
        batch.apply_async()

    logger.info(
        "weather_schedule_dispatched",
        lands=len(land_ids),
        batches=len(batches),
        http=http,
        open_meteo_limited=open_meteo_limited,
    )
    return {
        "lands": len(land_ids),
        "batches": len(batches),
        "http": http,
        "open_meteo_limited": open_meteo_limited,
    }


def _num(val):
    return float(val) if val is not None else None


def _weather_result_payload(
    land_id: str,
    *,
    days: int | None = None,
    date_from: str | date | None = None,
    date_to: str | date | None = None,
) -> dict:
    """Serialize recent weather_daily rows for inline ResultMessage.payload."""
    from app.models.tables import WeatherDaily

    session = _get_db_session()
    try:
        if date_from is not None:
            start = (
                date_from
                if isinstance(date_from, date)
                else date.fromisoformat(str(date_from)[:10])
            )
            end = (
                date_to
                if isinstance(date_to, date)
                else date.fromisoformat(str(date_to)[:10])
                if date_to is not None
                else date.today() - timedelta(days=1)
            )
        else:
            end = date.today() - timedelta(days=1)
            start = end - timedelta(days=max(days or 1, 1) - 1)
        rows = (
            session.execute(
                select(WeatherDaily)
                .where(
                    WeatherDaily.land_id == land_id,
                    WeatherDaily.date >= start,
                    WeatherDaily.date <= end)
                .order_by(WeatherDaily.date.asc())
            )
            .scalars()
            .all()
        )
        out_rows = []
        for r in rows:
            out_rows.append(
                {
                    "land_id": str(r.land_id),

                    "date": r.date.isoformat(),
                    "latitude": float(r.latitude) if r.latitude is not None else None,
                    "longitude": float(r.longitude)
                    if r.longitude is not None
                    else None,
                    "temperature_2m_min": _num(r.temperature_2m_min),
                    "temperature_2m_max": _num(r.temperature_2m_max),
                    "temperature_2m_mean": _num(r.temperature_2m_mean),
                    "precipitation_sum": _num(r.precipitation_sum),
                    "et0_fao_mm": _num(r.et0_fao_mm),
                    "soil_temperature_0cm": _num(r.soil_temperature_0cm),
                    "soil_temperature_6cm": _num(r.soil_temperature_6cm),
                    "soil_temperature_18cm": _num(r.soil_temperature_18cm),
                    "soil_temperature_54cm": _num(r.soil_temperature_54cm),
                    "soil_moisture_0_1cm": _num(r.soil_moisture_0_1cm),
                    "soil_moisture_1_3cm": _num(r.soil_moisture_1_3cm),
                    "soil_moisture_3_9cm": _num(r.soil_moisture_3_9cm),
                    "soil_moisture_9_27cm": _num(r.soil_moisture_9_27cm),
                    "soil_moisture_27_81cm": _num(r.soil_moisture_27_81cm),
                    "vapor_pressure_deficit": _num(r.vapor_pressure_deficit),
                    "shortwave_radiation_sum": _num(r.shortwave_radiation_sum),
                    "wind_speed_10m_max": _num(r.wind_speed_10m_max),
                    "cloud_cover_mean": r.cloud_cover_mean,
                    "gdd_daily": _num(r.gdd_daily),
                    "gdd_cumulative": _num(r.gdd_cumulative),
                    "water_balance_30d_mm": _num(r.water_balance_30d_mm),
                    "drought_index": _num(r.drought_index),
                    "heat_stress_flag": r.heat_stress_flag,
                    "source": r.source,
                    "model_used": r.model_used,
                }
            )
        return {
            "kind": "weather_daily",
            "land_id": land_id,
            "date_from": start.isoformat(),
            "date_to": end.isoformat(),
            "days": (end - start).days + 1,
            "rows_count": len(out_rows),
            "rows": out_rows,
        }
    finally:
        session.close()


@celery_app.task(name="app.tasks.weather.backfill_weather_for_land")
def backfill_weather_for_land(
    land_id: str,
    days: int | None = None,
    date_from: str | date | None = None,
    date_to: str | date | None = None,
    years: int | None = None,
    mq_task_id: str | None = None,
    bypass_schedule_land_filter: bool = False,
    job_id: str | None = None,
) -> dict:
    """Trigger a historical weather backfill for one land parcel.

    Called on land parcel creation or manually via API / CloudAMQP weather_backfill.
    When ``mq_task_id`` is set, publish a ResultMessage on completion.
    """
    window = resolve_historical_weather_window(
        today=datetime.now(ZoneInfo("Asia/Shanghai")).date(),
        days=days or settings.weather_backfill_days,
        years=years,
        date_from=date_from,
        date_to=date_to,
    )
    backfill = window.days
    logger.info(
        "weather_backfill_start",
        land_id=land_id,
        days=backfill,
        date_from=window.start.isoformat(),
        date_to=window.end.isoformat(),
        mq_task_id=mq_task_id)
    from agric_satellite_analysis_common.internal_api import patch_job

    try:
        if job_id:
            # 一键补数的子 Job 使用下载机 HTTP 回执更新，失败后才能再次补该缺口。
            patch_job(job_id, {"status": "running", "touch_started": True})
        result = fetch_weather_for_land(
            land_id,
            backfill_days=backfill,
            date_from=window.start,
            date_to=window.end,
            bypass_schedule_land_filter=bypass_schedule_land_filter,
            bootstrap_http=job_id is not None,
        )
        if job_id:
            success = isinstance(result, dict) and int(result.get("rows_upserted") or 0) > 0
            patch_job(job_id, {
                "status": "completed" if success else "failed",
                "touch_finished": True,
                "error": None if success else "天气回填没有入库有效资料",
            })
        if mq_task_id:
            try:
                from agric_satellite_analysis_common.mq_results import publish_task_result

                status = "success"
                if isinstance(result, dict) and result.get("status") in (
                    "error",
                    "failed",
                    "rate_limited",
                ):
                    status = "failed"
                payload = None
                if status == "success":
                    pending = (
                        result.get("pending_records")
                        if isinstance(result, dict)
                        else None
                    )
                    if pending:
                        payload = _rows_to_weather_payload(land_id, pending)
                    else:
                        try:
                            payload = _weather_result_payload(
                                land_id,
                                days=backfill,
                                date_from=window.start,
                                date_to=window.end,
                            )
                        except Exception:
                            payload = None
                    try:
                        from agric_satellite_analysis_common.internal_api import (
                            apply_results,
                            http_writes_enabled,
                            ingest_pg_writes_enabled,
                        )

                        # Inline apply already done in http_only fetch; re-apply
                        # only when PG path produced rows and HTTP dual-write on.
                        if (
                            http_writes_enabled()
                            and payload
                            and ingest_pg_writes_enabled()
                        ):
                            apply_results(payload)
                    except Exception as e:
                        logger.warning(
                            "weather_http_apply_failed",
                            land_id=land_id,
                            error=str(e),
                        )
                publish_task_result(
                    task_id=mq_task_id,
                    status=status,
                    land_id=land_id,
                    error=(
                        str(
                            result.get("message")
                            or result.get("detail")
                            or result.get("error")
                            or ""
                        )[:500]
                        if status == "failed" and isinstance(result, dict)
                        else None
                    ),
                    extras={
                        "source": "weather_backfill",
                        "days": backfill,
                        "date_from": window.start.isoformat(),
                        "date_to": window.end.isoformat(),
                        "rows_upserted": (
                            result.get("rows_upserted")
                            if isinstance(result, dict)
                            else None
                        ),
                    },
                    payload=payload,
                    collect_parcel_urls=False,
                    upload_summary_if_empty=False)
            except Exception as e:
                logger.warning(
                    "weather_mq_result_publish_failed",
                    land_id=land_id,
                    mq_task_id=mq_task_id,
                    error=str(e))
        return result
    except Exception as e:
        if job_id:
            try:
                patch_job(job_id, {"status": "failed", "touch_finished": True, "error": str(e)[:500]})
            except Exception:
                logger.exception("bootstrap_weather_job_status_failed", job_id=job_id)
        if mq_task_id:
            try:
                from agric_satellite_analysis_common.mq_results import publish_task_result

                publish_task_result(
                    task_id=mq_task_id,
                    status="failed",
                    land_id=land_id,
                    error=str(e)[:500],
                    extras={
                        "source": "weather_backfill",
                        "days": backfill,
                        "date_from": window.start.isoformat(),
                        "date_to": window.end.isoformat(),
                    },
                    collect_parcel_urls=False,
                    upload_summary_if_empty=False)
            except Exception:
                pass
        raise
