"""从已入库 S2/S1/天气像元构造第一期、第二期风险观测，不编造缺失指标。

只使用已写入算法版本的工作口径（与 API constants 保持一致）。缺字段就省略
或标明资料不足所需的空输入，不用 10m 环、不把风速代替阵风、不把 NDVI
代替 SAVI、不编造返青中点或 NDMI 残差。
"""

from __future__ import annotations

from collections import defaultdict
from datetime import date, datetime, timedelta
from math import cos, floor, hypot, isfinite, radians
from typing import Any, Mapping, Sequence

from agric_satellite_analysis_common.agri_classify import parse_s1_relative_orbit
from agric_satellite_analysis_common.lonlat_pixels import extract_pixels
from agric_satellite_analysis_common.phenology import number

# 与 API land_risk.constants 中 工作口径对齐，测试会核对。
INTRAFIELD_P10_LAG = 0.15
MIN_COMMON_COVERAGE = 0.50
PONDING_OBSERVE_DAYS = 7
PONDING_BASELINE_MAX_DAYS = 24
FIELD_GREENED_SAVI = 0.20
MATCH_IOU = 0.30
PONDING_RAIN_DAILY_MM = 25.0
PONDING_RAIN_3DAY_MM = 40.0
MNDWI_WATER = 0.20
GREENUP_MIN_SPRING_OBS = 2
EMERGENCE_WINDOW_START_DAYS = 25
EMERGENCE_WINDOW_END_DAYS = 35
FINGERPRINT_MIN_SEASONS = 3
FINGERPRINT_PEAK_DAYS = 14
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


def _cell_spacing(pixel_data: Mapping[str, Any] | None) -> tuple[float, float]:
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
            return x, y
    return NOMINAL_CELL_M, NOMINAL_CELL_M


def cell_area_ha(pixel_data: Mapping[str, Any] | None) -> float:
    x, y = _cell_spacing(pixel_data)
    return x * y / 10000.0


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


def _connected_largest(
    pixels: Sequence[Mapping[str, Any]], pixel_data: Mapping[str, Any] | None
) -> list[Mapping[str, Any]]:
    lookup = {key: pixel for pixel in pixels if (key := _pixel_key(pixel))}
    if not lookup:
        return []
    lon, lat = next(iter(lookup))
    lon_scale = 111320 * cos(radians(lat))
    # 历史产品没有格网原点或行列号，用格网对角线约束邻距，避免跨过缺失像元连片。
    radius = hypot(*_cell_spacing(pixel_data)) * 1.05
    locations = {
        key: ((key[0] - lon) * lon_scale, (key[1] - lat) * 111320)
        for key in lookup
    }
    buckets = defaultdict(list)
    for key, (x, y) in locations.items():
        buckets[floor(x / radius), floor(y / radius)].append(key)
    unseen = set(lookup)
    best = []
    for start in lookup:
        if start not in unseen:
            continue
        unseen.remove(start)
        stack = [start]
        component = []
        while stack:
            key = stack.pop()
            x, y = locations[key]
            i, j = floor(x / radius), floor(y / radius)
            component.append(lookup[key])
            for di in (-1, 0, 1):
                for dj in (-1, 0, 1):
                    for neighbor in buckets.get((i + di, j + dj), ()):
                        nx, ny = locations[neighbor]
                        if neighbor in unseen and (nx - x) ** 2 + (ny - y) ** 2 <= radius ** 2:
                            unseen.remove(neighbor)
                            stack.append(neighbor)
        if len(component) > len(best):
            best = component
    return best


def _clear_keys(pixels: Sequence[Mapping[str, Any]], index: str) -> set[tuple[float, float]]:
    return {
        key for pixel in pixels
        if (key := _pixel_key(pixel)) is not None
        and pixel.get("clear") in (1, "1", True)
        and (value := number(pixel.get(index, pixel.get(index.lower())))) is not None
        and -1 <= value <= 1
    }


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
    core = _connected_largest(low, pixel_data)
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
        "low_keys": [tuple(pair) for pair in coords],
        "clear_keys": sorted(_clear_keys(pixels, key.upper())),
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
    # 云遮挡的格点没有对照证据，只在两期共同有效区域内算 IoU。
    common = a & b
    low_a &= common
    low_b &= common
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
    amounts = {}
    for item in weather:
        day = _as_date(item.get("date"))
        amount = number(item.get("precipitation_sum"))
        if day is not None and amount is not None and amount >= 0:
            amounts[day] = float(amount)
    spans = []
    # 只用实际降雨日作区间端点，雨段中间有一天停雨仍可满足三天累计条件。
    for day, amount in amounts.items():
        if amount >= daily_mm:
            spans.append((day, day))
        wet_days = [
            candidate for i in range(3)
            if amounts.get(candidate := day - timedelta(days=i), 0) > 0
        ]
        if wet_days and sum(amounts[d] for d in wet_days) >= three_day_mm:
            spans.append((wet_days[-1], wet_days[0]))
    merged = []
    for start, end in sorted(spans):
        if merged and start <= merged[-1][1] + timedelta(days=1):
            merged[-1] = (merged[-1][0], max(merged[-1][1], end))
        else:
            merged.append((start, end))
    windows = []
    for start, end in merged:
        rain = [amounts.get(start + timedelta(days=i), 0) for i in range((end - start).days + 1)]
        windows.append({
            "start": start.isoformat(),
            "end": end.isoformat(),
            "amount_mm": round(sum(rain), 2),
            "peak_mm": round(max(rain), 2),
        })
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
        pixels = scene.get("pixels")
        if pixels is None:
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
    if not rains:
        return []
    radar = []
    for scene in s1_scenes:
        day = _as_date(scene.get("date"))
        orbit = _s1_orbit(scene)
        vv = _s1_median_vv(scene.get("pixel_data"))
        if day is not None and orbit is not None and vv is not None:
            radar.append((day, orbit, vv))
    radar.sort()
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
                core = _connected_largest(water_pixels, post_s2.get("pixel_data"))
                coords = [list(k) for k in (_pixel_key(p) for p in core) if k]
                water_area = round(len(core) * cell_area_ha(post_s2.get("pixel_data")), 4)
                if coords:
                    water_geo = {"type": "MultiPoint", "coordinates": coords}
        s1_pre = s1_post = None
        # 雨前同轨基线最多回看 24 天（两次 12 天重复周期），过旧的散射变化不能归因于这场雨。
        baseline_start = rain_start - timedelta(days=PONDING_BASELINE_MAX_DAYS)
        for post in radar:
            if not rain_end < post[0] <= last:
                continue
            pre = next((
                row for row in reversed(radar)
                if baseline_start <= row[0] < rain_start and row[1] == post[1]
            ), None)
            if pre is not None:
                s1_pre, s1_post = pre, post
                break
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
                "s1_pre_date": _as_iso(s1_pre[0] if s1_pre else None),
                "s1_post_date": _as_iso(s1_post[0] if s1_post else None),
                "s1_pre_vv_db": s1_pre[2] if s1_pre else None,
                "s1_post_vv_db": s1_post[2] if s1_post else None,
                "s1_same_orbit": s1_pre is not None,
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
    by_day = {}
    for scene in _qualified_s2(s2_scenes):
        day = scene["date"]
        if not window_start <= day <= min(window_end, as_of):
            continue
        # 同日不同处理版本是一轮观测，只取 SAVI 有效覆盖更好的版本。
        values = clear_index_values(scene["pixels"], "SAVI")
        if values and len(values) > len(by_day.get(day, (None, ()))[1]):
            by_day[day] = (scene, values)
    optical = [by_day[day] for day in sorted(by_day)]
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
    latest, values = optical[-1]
    median = _median(values)
    greened = median >= FIELD_GREENED_SAVI
    patch = patch_from_pixels(latest["pixels"], latest.get("pixel_data"), key="SAVI", median=median)
    persistent = False
    if greened and patch and len(optical) >= 2:
        previous, previous_values = optical[-2]
        previous_id = previous.get("acquisition_id") or previous.get("scene_id")
        latest_id = latest.get("acquisition_id") or latest.get("scene_id")
        previous_median = _median(previous_values)
        if previous_median >= FIELD_GREENED_SAVI and (not previous_id or previous_id != latest_id):
            earlier_patch = patch_from_pixels(
                previous["pixels"], previous.get("pixel_data"), key="SAVI", median=previous_median
            )
            coverage, iou = common_coverage_and_iou(earlier_patch, patch)
            persistent = (coverage or 0) >= MIN_COMMON_COVERAGE and (iou or 0) >= MATCH_IOU
    return {
        "sow_date": sow_date.isoformat(),
        "window_start": window_start.isoformat(),
        "window_end": window_end.isoformat(),
        "window_estimated": False,
        "field_greened": greened,
        "field_median": median,
        "index_name": "savi",
        "patch_area_ha": (patch or {}).get("patch_area_ha"),
        "patch_geojson": (patch or {}).get("patch_geojson"),
        "patch_label": (patch or {}).get("patch_label"),
        "persistent": persistent,
        "obs_count": len(optical),
        "date": latest["date"].isoformat(),
    }


def build_fingerprint(
    *,
    s2_scenes: Sequence[Mapping[str, Any]],
    optical_windows: Sequence[Mapping[str, Any]],
    as_of: date,
    crop_label: str | None = None,
) -> dict[str, Any] | None:
    usable = {}
    pixel_data = None
    crop = (crop_label or "").strip().casefold()
    optical = _qualified_s2(s2_scenes)
    for window in optical_windows:
        if not crop or (window.get("crop_label") or "").strip().casefold() != crop:
            continue
        start = _as_date(window.get("start") or window.get("start_date"))
        end = _as_date(window.get("end") or window.get("end_date"))
        peak = _as_date(window.get("peak") or window.get("peak_date"))
        if not (start and end and peak and start <= peak <= end <= as_of):
            continue
        season_id = str(window.get("season_id") or f"optical:{start.isoformat()}")
        if season_id in usable:
            continue
        # 同作物已结束季用各自峰值附近的有效影像对齐，正常季也进入每个格点的分母。
        candidates = [
            scene for scene in optical
            if start <= scene["date"] <= end
            and abs((scene["date"] - peak).days) <= FINGERPRINT_PEAK_DAYS
        ]
        candidates.sort(key=lambda scene: (abs((scene["date"] - peak).days), scene["date"]))
        for scene in candidates:
            clear = _clear_keys(scene["pixels"], "NDVI")
            if not clear or len(clear) / len(scene["pixels"]) < MIN_COMMON_COVERAGE:
                continue
            patch = patch_from_pixels(scene["pixels"], scene.get("pixel_data"))
            usable[season_id] = (set((patch or {}).get("low_keys", [])), clear)
            if pixel_data is None:
                pixel_data = scene.get("pixel_data")
            break
    n_seasons = len(usable)
    result = {
        "comparable_seasons": n_seasons,
        "ratio_threshold": FINGERPRINT_RATIO,
        "core_area_ha": None,
        "core_fraction": None,
        "geojson": None,
        "season_ids": tuple(usable),
    }
    if n_seasons < FINGERPRINT_MIN_SEASONS:
        return result
    counts: dict[tuple[float, float], int] = defaultdict(int)
    present: dict[tuple[float, float], int] = defaultdict(int)
    for low, clear in usable.values():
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
            out[scene_id] = {**patch, "observation_date": scene["date"].isoformat()}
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
    analysis_start: date | None = None,
) -> dict[str, Any]:
    """构造可并入 evaluate bundle / 下载机 extras 的结构化观测。"""
    weather = list(weather or [])
    s1_scenes = list(s1_scenes or [])
    s2_scenes = _qualified_s2(s2_scenes)
    current_s2 = [
        scene for scene in s2_scenes
        if (analysis_start is None or scene['date'] >= analysis_start) and scene['date'] <= as_of
    ]
    patches = observation_patches(current_s2)
    rain = rain_windows(weather)
    sow = None
    for rec in records or []:
        day = _as_date(rec.get("sow_date") or rec.get("sowing_date"))
        if day and day <= as_of and (sow is None or day > sow):
            sow = day
    payload: dict[str, Any] = {
        "rain_windows": rain,
        "patches": patches,
        "greenup": build_greenup(
            s2_scenes=current_s2, as_of=as_of, season_id=season_id, crop_label=crop_label
        ),
        "emergence": build_emergence(s2_scenes=current_s2, sow_date=sow, as_of=as_of),
        "fingerprint": build_fingerprint(
            s2_scenes=s2_scenes, optical_windows=optical_windows or [], as_of=as_of, crop_label=crop_label
        ),
        "ponding_events": build_ponding_events(
            weather=weather, s2_scenes=current_s2, s1_scenes=s1_scenes, as_of=as_of
        ),
        "moisture": build_moisture(s2_scenes=current_s2, weather=weather, as_of=as_of),
        # 入库天气只有 wind_speed_10m_max，没有阵风 gust，不能用日最大风速冒充 13。
        "wind_events": [],
        "notes": {
            "greenup_midpoint": "missing_calibrated_greenup_algorithm",
            "moisture_residual": "missing_ndmi_baseline_formula",
            "emergence_savi": "savi_absent_from_stored_products",
            "wind_gust": "weather_daily_has_wind_speed_10m_max_not_gust",
        },
    }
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
