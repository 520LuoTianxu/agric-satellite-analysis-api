"""从已入库 S2/S1/天气像元构造第一期、第二期风险观测，不编造缺失指标。

只使用已写入算法版本的工作口径（与 API constants 保持一致）。缺字段就省略
或标明资料不足所需的空输入，不用 10m 环、不把风速代替阵风、不把 NDVI
代替 SAVI、不编造返青中点或 NDMI 残差。
"""

from __future__ import annotations

from collections import defaultdict
from datetime import date, datetime, timedelta
from math import isfinite
from typing import Any, Iterable, Mapping, Sequence

from agric_satellite_analysis_common.agri_classify import parse_s1_relative_orbit
from agric_satellite_analysis_common.lonlat_pixels import extract_pixels
from agric_satellite_analysis_common.phenology import number

# 与 API land_risk.constants 中 phase2-v1 工作口径对齐，测试会核对。
INTRAFIELD_P10_LAG = 0.15
MIN_COMMON_COVERAGE = 0.50
PONDING_OBSERVE_DAYS = 7
PONDING_RAIN_DAILY_MM = 25.0
PONDING_RAIN_3DAY_MM = 40.0
MNDWI_WATER = 0.20
GREENUP_MIN_SPRING_OBS = 2
EMERGENCE_WINDOW_START_DAYS = 25
EMERGENCE_WINDOW_END_DAYS = 35
FINGERPRINT_MIN_SEASONS = 3
FINGERPRINT_RATIO = 0.75
# ADR-0030 标称分析格网；若产品带 analysis_grid.cell_size_m 则用实际间距。
NOMINAL_CELL_M = 10.0


def _as_date(value: date | datetime | str | None) -> date | None:
    if value is None:
        return None
    if isinstance(value, datetime):
        return value.date()
    if isinstance(value, date):
        return value
    text = str(value).strip()
    if not text:
        return None
    return date.fromisoformat(text[:10])


def _as_iso(value: date | datetime | str | None) -> str | None:
    day = _as_date(value)
    return day.isoformat() if day else None


def cell_area_ha(pixel_data: Mapping[str, Any] | None) -> float:
    """按产品分析格网计算单格面积；缺元数据时用 ADR-0030 的 10 m 标称格。"""
    grid = pixel_data.get("analysis_grid") if isinstance(pixel_data, Mapping) else None
    size = grid.get("cell_size_m") if isinstance(grid, Mapping) else None
    if isinstance(size, Mapping):
        try:
            x = float(size.get("x") or 0)
            y = float(size.get("y") or 0)
        except (TypeError, ValueError):
            x = y = 0.0
        if x > 0 and y > 0 and isfinite(x) and isfinite(y):
            return (x * y) / 10000.0
    return (NOMINAL_CELL_M * NOMINAL_CELL_M) / 10000.0


def clear_index_values(pixels: Sequence[Mapping[str, Any]], key: str) -> list[float]:
    values: list[float] = []
    for pixel in pixels:
        if pixel.get("clear") not in (1, "1", True):
            continue
        value = number(pixel.get(key) if key in pixel else pixel.get(key.lower()))
        if value is None or not isfinite(value) or not -1 <= value <= 1:
            continue
        values.append(float(value))
    return values


def _median(values: Sequence[float]) -> float | None:
    if not values:
        return None
    ordered = sorted(values)
    mid = len(ordered) // 2
    if len(ordered) % 2:
        return ordered[mid]
    return (ordered[mid - 1] + ordered[mid]) / 2


def _p10(values: Sequence[float]) -> float | None:
    if not values:
        return None
    ordered = sorted(values)
    if len(ordered) == 1:
        return ordered[0]
    rank = 0.1 * (len(ordered) - 1)
    lo = int(rank)
    hi = min(lo + 1, len(ordered) - 1)
    frac = rank - lo
    return ordered[lo] * (1 - frac) + ordered[hi] * frac


def _pixel_key(pixel: Mapping[str, Any]) -> tuple[float, float] | None:
    lon = number(pixel.get("lon"))
    lat = number(pixel.get("lat"))
    if lon is None or lat is None:
        return None
    return (round(float(lon), 7), round(float(lat), 7))


def _low_pixels(
    pixels: Sequence[Mapping[str, Any]],
    *,
    key: str,
    median: float,
    lag: float = INTRAFIELD_P10_LAG,
) -> list[Mapping[str, Any]]:
    low: list[Mapping[str, Any]] = []
    for pixel in pixels:
        if pixel.get("clear") not in (1, "1", True):
            continue
        if _pixel_key(pixel) is None:
            continue
        value = number(pixel.get(key) if key in pixel else pixel.get(key.lower()))
        if value is None or not isfinite(value):
            continue
        if median - float(value) >= lag:
            low.append(pixel)
    return low


def _connected_largest(pixels: Sequence[Mapping[str, Any]]) -> list[Mapping[str, Any]]:
    keys = [_pixel_key(p) for p in pixels]
    points = [(p, k) for p, k in zip(pixels, keys) if k is not None]
    if not points:
        return []
    lons = sorted({k[0] for _, k in points})
    lats = sorted({k[1] for _, k in points})
    lon_i = {v: i for i, v in enumerate(lons)}
    lat_i = {v: i for i, v in enumerate(lats)}
    lookup = {(lon_i[k[0]], lat_i[k[1]]): p for p, k in points}
    seen: set[tuple[int, int]] = set()
    best: list[Mapping[str, Any]] = []
    for start in list(lookup):
        if start in seen:
            continue
        stack = [start]
        component: list[Mapping[str, Any]] = []
        seen.add(start)
        while stack:
            x, y = stack.pop()
            component.append(lookup[(x, y)])
            for dx in (-1, 0, 1):
                for dy in (-1, 0, 1):
                    if dx == 0 and dy == 0:
                        continue
                    nxt = (x + dx, y + dy)
                    if nxt in lookup and nxt not in seen:
                        seen.add(nxt)
                        stack.append(nxt)
        if len(component) > len(best):
            best = component
    return best


def patch_from_pixels(
    pixels: Sequence[Mapping[str, Any]],
    pixel_data: Mapping[str, Any] | None,
    *,
    key: str = "NDVI",
    median: float | None = None,
    label: str = "intrafield_low",
) -> dict[str, Any] | None:
    values = clear_index_values(pixels, key)
    med = median if median is not None else _median(values)
    if med is None:
        return None
    low = _low_pixels(pixels, key=key, median=med)
    if not low:
        return None
    core = _connected_largest(low) or list(low)
    area = len(core) * cell_area_ha(pixel_data)
    coords = []
    for pixel in core:
        item = _pixel_key(pixel)
        if item:
            coords.append([item[0], item[1]])
    if not coords:
        return None
    return {
        "patch_area_ha": round(area, 4),
        "patch_label": label,
        "patch_geojson": {
            "type": "MultiPoint",
            "coordinates": coords,
        },
        "low_keys": [_pixel_key(p) for p in core if _pixel_key(p)],
        "clear_keys": [
            _pixel_key(p)
            for p in pixels
            if p.get("clear") in (1, "1", True) and _pixel_key(p)
        ],
    }


def common_coverage_and_iou(
    earlier: Mapping[str, Any] | None,
    later: Mapping[str, Any] | None,
) -> tuple[float | None, float | None]:
    if not earlier or not later:
        return None, None
    a = {k for k in (earlier.get("clear_keys") or []) if k}
    b = {k for k in (later.get("clear_keys") or []) if k}
    low_a = {k for k in (earlier.get("low_keys") or []) if k}
    low_b = {k for k in (later.get("low_keys") or []) if k}
    coverage = None
    union = a | b
    if union:
        coverage = len(a & b) / len(union)
    iou = None
    low_union = low_a | low_b
    if low_union:
        iou = len(low_a & low_b) / len(low_union)
    return coverage, iou


def rain_windows(
    weather: Sequence[Mapping[str, Any]],
    *,
    daily_mm: float = PONDING_RAIN_DAILY_MM,
    three_day_mm: float = PONDING_RAIN_3DAY_MM,
) -> list[dict[str, Any]]:
    rows: list[tuple[date, float]] = []
    for item in weather:
        day = _as_date(item.get("date"))
        amount = number(item.get("precipitation_sum"))
        if day is None or amount is None or amount < 0:
            continue
        rows.append((day, float(amount)))
    rows.sort()
    if not rows:
        return []
    amounts = {day: mm for day, mm in rows}
    days = [day for day, _ in rows]
    flagged: set[date] = set()
    for i, day in enumerate(days):
        if amounts[day] >= daily_mm:
            flagged.add(day)
        window = [d for d in days if day - timedelta(days=2) <= d <= day]
        if sum(amounts[d] for d in window) >= three_day_mm:
            flagged.update(window)
    if not flagged:
        return []
    ordered = sorted(flagged)
    windows: list[dict[str, Any]] = []
    start = prev = ordered[0]
    total = amounts.get(start, 0.0)
    peak = total
    for day in ordered[1:]:
        if day == prev + timedelta(days=1):
            prev = day
            total += amounts.get(day, 0.0)
            peak = max(peak, amounts.get(day, 0.0))
            continue
        windows.append(
            {
                "start": start.isoformat(),
                "end": prev.isoformat(),
                "amount_mm": round(total, 2),
                "peak_mm": round(peak, 2),
            }
        )
        start = prev = day
        total = amounts.get(day, 0.0)
        peak = total
    windows.append(
        {
            "start": start.isoformat(),
            "end": prev.isoformat(),
            "amount_mm": round(total, 2),
            "peak_mm": round(peak, 2),
        }
    )
    return windows


def _s1_median_vv(pixel_data: Mapping[str, Any] | None) -> float | None:
    pixels = extract_pixels(pixel_data or {})
    values = []
    for pixel in pixels:
        value = number(pixel.get("VV_db") if "VV_db" in pixel else pixel.get("vv_db"))
        if value is None or not isfinite(value):
            continue
        values.append(float(value))
    return _median(values)


def _s1_orbit(scene: Mapping[str, Any]) -> int | None:
    pixel_data = scene.get("pixel_data") if isinstance(scene.get("pixel_data"), Mapping) else {}
    raw = scene.get("relative_orbit")
    if raw is None and isinstance(pixel_data, Mapping):
        raw = pixel_data.get("relative_orbit")
    try:
        if raw is not None and str(raw).strip() != "":
            return int(float(raw))
    except (TypeError, ValueError):
        pass
    return parse_s1_relative_orbit(
        scene.get("scene_id") or scene.get("acquisition_id") or scene.get("stac_item_id"),
        None,
    )


def _qualified_s2(scenes: Sequence[Mapping[str, Any]]) -> list[dict[str, Any]]:
    out = []
    for scene in scenes:
        if scene.get("qualified") is False:
            continue
        day = _as_date(scene.get("date"))
        if day is None:
            continue
        pixels = extract_pixels(scene.get("pixel_data") or {})
        item = dict(scene)
        item["date"] = day
        item["pixels"] = pixels
        out.append(item)
    return out


def _pick_s2_after(
    scenes: Sequence[Mapping[str, Any]],
    *,
    after: date,
    last: date,
    key: str,
) -> dict[str, Any] | None:
    for scene in sorted(scenes, key=lambda item: item["date"]):
        day = scene["date"]
        if not after < day <= last:
            continue
        values = clear_index_values(scene["pixels"], key)
        if values:
            return scene
    return None


def _pick_s1(
    scenes: Sequence[Mapping[str, Any]],
    *,
    before: date | None = None,
    after: date | None = None,
    last: date | None = None,
    orbit: int | None = None,
) -> dict[str, Any] | None:
    candidates = []
    for scene in scenes:
        day = _as_date(scene.get("date"))
        if day is None:
            continue
        if before is not None and not day < before:
            continue
        if after is not None and not day > after:
            continue
        if last is not None and day > last:
            continue
        if orbit is not None and _s1_orbit(scene) != orbit:
            continue
        if _s1_median_vv(scene.get("pixel_data")) is None:
            continue
        candidates.append((day, scene))
    if not candidates:
        return None
    candidates.sort(key=lambda item: item[0])
    return candidates[-1][1] if before is not None and after is None else candidates[0][1]


def build_ponding_events(
    *,
    weather: Sequence[Mapping[str, Any]],
    s2_scenes: Sequence[Mapping[str, Any]],
    s1_scenes: Sequence[Mapping[str, Any]],
    as_of: date,
) -> list[dict[str, Any]]:
    events: list[dict[str, Any]] = []
    optical = _qualified_s2(s2_scenes)
    rains = rain_windows(weather)
    for rain in rains:
        rain_start = date.fromisoformat(rain["start"])
        rain_end = date.fromisoformat(rain["end"])
        if rain_end > as_of:
            continue
        last = min(as_of, rain_end + timedelta(days=PONDING_OBSERVE_DAYS))
        post_s2 = _pick_s2_after(optical, after=rain_end, last=last, key="MNDWI")
        mndwi_median = mndwi_frac = None
        optical_date = None
        water_area = water_geo = None
        if post_s2 is not None:
            values = clear_index_values(post_s2["pixels"], "MNDWI")
            mndwi_median = _median(values)
            if values:
                mndwi_frac = sum(1 for v in values if v >= MNDWI_WATER) / len(values)
            optical_date = post_s2["date"]
            water_pixels = [
                p
                for p in post_s2["pixels"]
                if p.get("clear") in (1, "1", True)
                and (number(p.get("MNDWI") if "MNDWI" in p else p.get("mndwi")) or -1)
                >= MNDWI_WATER
            ]
            if water_pixels:
                core = _connected_largest(water_pixels) or water_pixels
                coords = [list(k) for k in (_pixel_key(p) for p in core) if k]
                water_area = round(len(core) * cell_area_ha(post_s2.get("pixel_data")), 4)
                if coords:
                    water_geo = {"type": "MultiPoint", "coordinates": coords}
        s1_post = _pick_s1(s1_scenes, after=rain_end, last=last)
        post_orbit = _s1_orbit(s1_post) if s1_post else None
        s1_pre = _pick_s1(s1_scenes, before=rain_start, orbit=post_orbit) if s1_post else None
        receding = False
        recovery_date = None
        recovery_slope = None
        if post_s2 is not None:
            later = [
                scene
                for scene in optical
                if post_s2["date"] < scene["date"] <= as_of
                and clear_index_values(scene["pixels"], "MNDWI")
            ]
            later.sort(key=lambda item: item["date"])
            if later:
                later_mndwi = _median(clear_index_values(later[0]["pixels"], "MNDWI"))
                if later_mndwi is not None and (
                    mndwi_median is None or later_mndwi < mndwi_median
                ) and later_mndwi < MNDWI_WATER:
                    receding = True
                    recovery_date = later[0]["date"]
                    pre_ndvi = _median(clear_index_values(post_s2["pixels"], "NDVI"))
                    post_ndvi = _median(clear_index_values(later[0]["pixels"], "NDVI"))
                    days = (later[0]["date"] - post_s2["date"]).days
                    if pre_ndvi is not None and post_ndvi is not None and days > 0:
                        recovery_slope = (post_ndvi - pre_ndvi) / days
        events.append(
            {
                "rain_start": rain_start.isoformat(),
                "rain_end": rain_end.isoformat(),
                "amount_mm": rain.get("amount_mm"),
                "peak_mm": rain.get("peak_mm"),
                "days_since_rain": (as_of - rain_end).days,
                "has_qualified_optical_within_7d": optical_date is not None,
                "optical_date": optical_date.isoformat() if optical_date else None,
                "mndwi_median": mndwi_median,
                "mndwi_water_fraction": mndwi_frac,
                "s1_pre_date": _as_iso(s1_pre.get("date") if s1_pre else None),
                "s1_post_date": _as_iso(s1_post.get("date") if s1_post else None),
                "s1_pre_vv_db": _s1_median_vv(s1_pre.get("pixel_data") if s1_pre else None),
                "s1_post_vv_db": _s1_median_vv(s1_post.get("pixel_data") if s1_post else None),
                "s1_same_orbit": bool(
                    s1_pre and s1_post and post_orbit is not None and _s1_orbit(s1_pre) == post_orbit
                ),
                "inundation_confirmed": False,
                "inundation_area_ha": water_area,
                "inundation_geojson": water_geo,
                "receding_observed": receding,
                "recovery_slope": recovery_slope,
                "recovery_date": recovery_date.isoformat() if recovery_date else None,
            }
        )
    return events


def build_moisture(
    *,
    s2_scenes: Sequence[Mapping[str, Any]],
    weather: Sequence[Mapping[str, Any]],
    as_of: date,
) -> dict[str, Any] | None:
    optical = [
        scene
        for scene in _qualified_s2(s2_scenes)
        if scene["date"] <= as_of and clear_index_values(scene["pixels"], "NDMI")
    ]
    if not optical:
        return None
    optical.sort(key=lambda item: item["date"])
    latest = optical[-1]
    ndmi = _median(clear_index_values(latest["pixels"], "NDMI"))
    ndvi = _median(clear_index_values(latest["pixels"], "NDVI"))
    precip = 0.0
    et0 = 0.0
    have = False
    start = latest["date"] - timedelta(days=14)
    for row in weather:
        day = _as_date(row.get("date"))
        if day is None or not start <= day <= latest["date"]:
            continue
        p = number(row.get("precipitation_sum"))
        e = number(row.get("et0_fao_mm"))
        if p is not None:
            precip += float(p)
            have = True
        if e is not None:
            et0 += float(e)
            have = True
    return {
        "date": latest["date"].isoformat(),
        "ndmi": ndmi,
        "ndvi": ndvi,
        # 残差需要同阶段 NDMI 基线公式，设计未给校准关系，不得编造。
        "ndmi_residual": None,
        "precip_minus_et0_15d": round(precip - et0, 2) if have else None,
        "independent_obs_count": len(optical),
        "has_irrigation_record": False,
    }


def build_greenup(
    *,
    s2_scenes: Sequence[Mapping[str, Any]],
    as_of: date,
    season_id: str | None = None,
    crop_label: str | None = None,
) -> dict[str, Any] | None:
    optical = [
        scene
        for scene in _qualified_s2(s2_scenes)
        if scene["date"] <= as_of and clear_index_values(scene["pixels"], "NDVI")
    ]
    if not optical:
        return {
            "midpoint_date": None,
            "spring_obs_count": 0,
            "season_id": season_id,
            "crop_label": crop_label,
            "ring_used_for_timing": False,
        }
    optical.sort(key=lambda item: item["date"])
    winter = [
        scene
        for scene in optical
        if scene["date"].month in (12, 1, 2)
    ]
    platform = None
    if winter:
        platform = min(
            winter,
            key=lambda scene: _median(clear_index_values(scene["pixels"], "NDVI")) or 1,
        )
    spring = [
        scene
        for scene in optical
        if platform is None or scene["date"] > platform["date"]
    ] if platform is not None else []
    return {
        "midpoint_date": None,
        "midpoint_uncertainty_days": None,
        "winter_platform_date": platform["date"].isoformat() if platform else None,
        "winter_platform_value": (
            _median(clear_index_values(platform["pixels"], "NDVI")) if platform else None
        ),
        "spring_obs_count": len(spring),
        "zone_midpoints": [],
        "ring_used_for_timing": False,
        "season_id": season_id,
        "crop_label": crop_label,
    }


def build_emergence(
    *,
    s2_scenes: Sequence[Mapping[str, Any]],
    sow_date: date | None,
    as_of: date,
) -> dict[str, Any] | None:
    if sow_date is None:
        return {
            "sow_date": None,
            "window_start": None,
            "window_end": None,
            "window_estimated": True,
            "field_greened": False,
            "field_median": None,
            "index_name": "savi",
            "obs_count": 0,
            "date": None,
        }
    window_start = sow_date + timedelta(days=EMERGENCE_WINDOW_START_DAYS)
    window_end = sow_date + timedelta(days=EMERGENCE_WINDOW_END_DAYS)
    optical = []
    for scene in _qualified_s2(s2_scenes):
        if not window_start <= scene["date"] <= min(window_end, as_of):
            continue
        # 规则按 SAVI 判定整田见绿；产品没有 SAVI 时不得用 NDVI 冒充。
        if clear_index_values(scene["pixels"], "SAVI") or clear_index_values(scene["pixels"], "savi"):
            optical.append(scene)
    if not optical:
        return {
            "sow_date": sow_date.isoformat(),
            "window_start": window_start.isoformat(),
            "window_end": window_end.isoformat(),
            "window_estimated": False,
            "field_greened": False,
            "field_median": None,
            "index_name": "savi",
            "obs_count": 0,
            "date": None,
        }
    optical.sort(key=lambda item: item["date"])
    latest = optical[-1]
    values = clear_index_values(latest["pixels"], "SAVI") or clear_index_values(
        latest["pixels"], "savi"
    )
    median = _median(values)
    patch = patch_from_pixels(latest["pixels"], latest.get("pixel_data"), key="SAVI", median=median)
    if patch is None:
        patch = patch_from_pixels(latest["pixels"], latest.get("pixel_data"), key="savi", median=median)
    return {
        "sow_date": sow_date.isoformat(),
        "window_start": window_start.isoformat(),
        "window_end": window_end.isoformat(),
        "window_estimated": False,
        "field_greened": False,
        "field_median": median,
        "index_name": "savi",
        "patch_area_ha": (patch or {}).get("patch_area_ha"),
        "patch_geojson": (patch or {}).get("patch_geojson"),
        "patch_label": (patch or {}).get("patch_label"),
        "persistent": len(optical) >= 2,
        "obs_count": len(optical),
        "date": latest["date"].isoformat(),
    }


def build_fingerprint(
    *,
    s2_scenes: Sequence[Mapping[str, Any]],
    optical_windows: Sequence[Mapping[str, Any]],
    as_of: date,
) -> dict[str, Any] | None:
    usable: list[tuple[str, set[tuple[float, float]], set[tuple[float, float]]]] = []
    season_ids: list[str] = []
    for window in optical_windows:
        start = _as_date(window.get("start") or window.get("start_date"))
        end = _as_date(window.get("end") or window.get("end_date"))
        peak = _as_date(window.get("peak") or window.get("peak_date"))
        if start is None or end is None or start > as_of:
            continue
        end = min(end, as_of)
        season_id = str(window.get("season_id") or f"optical:{start.isoformat()}")
        scenes = [
            scene
            for scene in _qualified_s2(s2_scenes)
            if start <= scene["date"] <= end and clear_index_values(scene["pixels"], "NDVI")
        ]
        if not scenes:
            continue
        if peak is not None:
            scene = min(scenes, key=lambda item: abs((item["date"] - peak).days))
        else:
            mid = start + (end - start) / 2
            scene = min(scenes, key=lambda item: abs((item["date"] - mid).days))
        patch = patch_from_pixels(scene["pixels"], scene.get("pixel_data"))
        if not patch:
            continue
        usable.append(
            (
                season_id,
                {k for k in patch["low_keys"] if k},
                {k for k in patch["clear_keys"] if k},
            )
        )
        season_ids.append(season_id)
    n_seasons = len(usable)
    result = {
        "comparable_seasons": n_seasons,
        "ratio_threshold": FINGERPRINT_RATIO,
        "core_area_ha": None,
        "core_fraction": None,
        "geojson": None,
        "season_ids": tuple(season_ids),
    }
    if n_seasons < FINGERPRINT_MIN_SEASONS:
        return result
    counts: dict[tuple[float, float], int] = defaultdict(int)
    present: dict[tuple[float, float], int] = defaultdict(int)
    for _, low, clear in usable:
        for key in clear:
            present[key] += 1
        for key in low:
            counts[key] += 1
    core_keys = [
        key
        for key, seen in present.items()
        if seen >= FINGERPRINT_MIN_SEASONS
        and counts.get(key, 0) / seen >= FINGERPRINT_RATIO
    ]
    if not core_keys:
        return result
    # 用任一场景的格网面积。
    pixel_data = None
    for scene in s2_scenes:
        if scene.get("pixel_data"):
            pixel_data = scene.get("pixel_data")
            break
    area = round(len(core_keys) * cell_area_ha(pixel_data), 4)
    result.update(
        {
            "core_area_ha": area,
            "core_fraction": round(len(core_keys) / max(len(present), 1), 4),
            "geojson": {"type": "MultiPoint", "coordinates": [list(k) for k in core_keys]},
            "season_kind": "comparable_peak",
        }
    )
    return result


def observation_patches(s2_scenes: Sequence[Mapping[str, Any]]) -> dict[str, dict[str, Any]]:
    """按 scene_id 给出田内偏低斑块，供 01/02 使用。"""
    out: dict[str, dict[str, Any]] = {}
    for scene in _qualified_s2(s2_scenes):
        scene_id = str(scene.get("scene_id") or scene.get("source_id") or "")
        if not scene_id:
            continue
        values = clear_index_values(scene["pixels"], "NDVI")
        patch = patch_from_pixels(
            scene["pixels"], scene.get("pixel_data"), key="NDVI", median=_median(values)
        )
        if patch:
            out[scene_id] = patch
    return out


def build_stored_observation_payload(
    *,
    s2_scenes: Sequence[Mapping[str, Any]],
    s1_scenes: Sequence[Mapping[str, Any]] | None = None,
    weather: Sequence[Mapping[str, Any]] | None = None,
    records: Sequence[Mapping[str, Any]] | None = None,
    optical_windows: Sequence[Mapping[str, Any]] | None = None,
    as_of: date,
    season_id: str | None = None,
    crop_label: str | None = None,
) -> dict[str, Any]:
    """构造可并入 evaluate bundle / 下载机 extras 的结构化观测。"""
    weather = list(weather or [])
    s1_scenes = list(s1_scenes or [])
    patches = observation_patches(s2_scenes)
    rain = rain_windows(weather)
    sow = None
    for rec in records or []:
        day = _as_date(rec.get("sow_date") or rec.get("sowing_date"))
        if day and (sow is None or day > sow):
            sow = day
    intra_dates = []
    for scene in _qualified_s2(s2_scenes):
        scene_id = str(scene.get("scene_id") or "")
        patch = patches.get(scene_id)
        if not patch:
            continue
        values = clear_index_values(scene["pixels"], "NDVI")
        med, p10 = _median(values), _p10(values)
        if med is not None and p10 is not None and med - p10 >= INTRAFIELD_P10_LAG:
            intra_dates.append((scene["date"], scene_id, patch))
    intra_dates.sort()
    coverage, iou = (None, None)
    if len(intra_dates) >= 2:
        coverage, iou = common_coverage_and_iou(intra_dates[-2][2], intra_dates[-1][2])
    payload: dict[str, Any] = {
        "rain_windows": rain,
        "patches": patches,
        "patch_iou": iou,
        "common_coverage_fraction": coverage,
        "greenup": build_greenup(
            s2_scenes=s2_scenes, as_of=as_of, season_id=season_id, crop_label=crop_label
        ),
        "emergence": build_emergence(s2_scenes=s2_scenes, sow_date=sow, as_of=as_of),
        "fingerprint": build_fingerprint(
            s2_scenes=s2_scenes, optical_windows=optical_windows or [], as_of=as_of
        ),
        "ponding_events": build_ponding_events(
            weather=weather, s2_scenes=s2_scenes, s1_scenes=s1_scenes, as_of=as_of
        ),
        "moisture": build_moisture(s2_scenes=s2_scenes, weather=weather, as_of=as_of),
        # 入库天气只有 wind_speed_10m_max，没有阵风 gust，不能用日最大风速冒充 13。
        "wind_events": [],
        "notes": {
            "greenup_midpoint": "missing_calibrated_greenup_algorithm",
            "moisture_residual": "missing_ndmi_baseline_formula",
            "emergence_savi": "savi_absent_from_stored_products",
            "wind_gust": "weather_daily_has_wind_speed_10m_max_not_gust",
        },
    }
    if payload["ponding_events"]:
        payload["ponding"] = payload["ponding_events"][-1]
    return payload


__all__ = [
    "INTRAFIELD_P10_LAG",
    "MIN_COMMON_COVERAGE",
    "PONDING_OBSERVE_DAYS",
    "PONDING_RAIN_DAILY_MM",
    "PONDING_RAIN_3DAY_MM",
    "MNDWI_WATER",
    "EMERGENCE_WINDOW_START_DAYS",
    "EMERGENCE_WINDOW_END_DAYS",
    "FINGERPRINT_MIN_SEASONS",
    "FINGERPRINT_RATIO",
    "NOMINAL_CELL_M",
    "build_stored_observation_payload",
    "build_ponding_events",
    "build_moisture",
    "build_greenup",
    "build_emergence",
    "build_fingerprint",
    "observation_patches",
    "rain_windows",
    "patch_from_pixels",
    "common_coverage_and_iou",
    "cell_area_ha",
    "clear_index_values",
]
