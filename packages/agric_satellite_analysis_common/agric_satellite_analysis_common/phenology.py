"""从有效观测识别冠层生长窗口；不把日历预设当成实测生育期。"""

from __future__ import annotations

from bisect import bisect_left
from dataclasses import dataclass
from datetime import date
from math import isfinite
from statistics import median
from typing import Any

from agric_satellite_analysis_common.agri_classify import is_decloud_product

METHOD = "ndvi-relative-amplitude-v2"
MAX_GAP_DAYS = 35
MIN_AMPLITUDE = 0.15
MIN_PEAK_NDVI = 0.35
BOUNDARY_FRACTION = 0.25


@dataclass(frozen=True)
class Observation:
    day: date
    ndvi: float
    source: str


def number(value: Any) -> float | None:
    try:
        result = float(value)
    except (TypeError, ValueError, OverflowError):
        return None
    return result if isfinite(result) else None


def infer_phenology(points: list[dict], *, start: date, end: date) -> dict:
    """以清晰原景识别峰谷，使用通过同段走势检查的去云观测细化每茬边界。"""
    clear, candidates = _daily_observations(points, start, end)
    series = _with_decloud(clear, candidates)
    result = {
        "method": METHOD,
        "status": "insufficient_data",
        "observation_count": len(series),
        "decloud_observation_count": len(series) - len(clear),
        "max_gap_days": max(
            ((b.day - a.day).days for a, b in zip(clear, clear[1:])), default=0
        ),
        "threshold": None,
        "windows": [],
        "note": "需至少 6 个有效观测日并覆盖 45 天；无法推断时请补充历史影像或人工选窗。",
    }
    if len(series) < 6 or (series[-1].day - series[0].day).days < 45:
        return result

    # 以原景间隔划分证据段，连续去云点不能把长时间缺景连成完整周期。
    breaks = (
        [0]
        + [
            i
            for i in range(1, len(series))
            if (series[i].day - series[i - 1].day).days > MAX_GAP_DAYS
        ]
        + [len(series)]
    )
    for left, right in zip(breaks, breaks[1:]):
        section = series[left:right]
        peaks, valleys = _peaks_and_valleys(section)
        limits = [0, *valleys, len(section) - 1]
        for left_edge, peak, right_edge in zip(limits, peaks, limits[1:]):
            window = _season_window(
                section[left_edge : right_edge + 1], peak - left_edge
            )
            if window:
                result["windows"].append(window)

    if result["windows"]:
        result.update(
            status="detected",
            note="候选窗口来自冠层绿度变化，起止区间取自有效观测；日期为遥感估计。",
        )
    else:
        result.update(
            status="no_distinct_cycle",
            note="未检出清晰季节起伏；平坦曲线、长期云遮或观测不完整均可能出现此结果。",
        )
    return result


def _daily_observations(
    points: list[dict], start: date, end: date
) -> tuple[list[Observation], list[Observation]]:
    by_day: dict[date, dict[str, list[float]]] = {}
    for point in points:
        try:
            day = date.fromisoformat(str(point.get("date"))[:10])
        except ValueError:
            continue
        value = number(point.get("ndvi", point.get("ndvi_avg")))
        if not start <= day <= end or value is None or not -1 <= value <= 1:
            continue
        source = "clear"
        if is_decloud_product(point.get("source"), point.get("scene_id")):
            source = (point.get("decloud_quality") or "").strip().lower()
            if source == "fair" and point.get("phenology_candidate") is True:
                by_day.setdefault(day, {}).setdefault(source, []).append(value)
                continue
            if source != "good":
                continue
        if point.get("official") is True:
            by_day.setdefault(day, {}).setdefault(source, []).append(value)

    clear, candidates = [], []
    for day, sources in sorted(by_day.items()):
        # 同日清晰原景优先；多个影像只能为同一天提供一次证据。
        source = next(name for name in ("clear", "good", "fair") if name in sources)
        target = clear if source == "clear" else candidates
        target.append(Observation(day, median(sources[source]), source))
    return clear, candidates


def _with_decloud(
    clear: list[Observation], candidates: list[Observation]
) -> list[Observation]:
    """用两侧原景限制去云点，避免去云值独自抬高峰值或抹平真实谷底。"""
    dates = [point.day for point in clear]
    accepted = list(clear)
    for point in candidates:
        index = bisect_left(dates, point.day)
        if index == 0 or index == len(clear):
            continue
        left, right = clear[index - 1 : index + 1]
        span = (right.day - left.day).days
        if span > MAX_GAP_DAYS:
            continue
        expected = (
            left.ndvi + (right.ndvi - left.ndvi) * (point.day - left.day).days / span
        )
        # 平稳段看偏差，上升和衰退段看沿局部斜率的偏差。容差与权重需用真实样本校准。
        tolerance, weight = (0.10, 0.50) if point.source == "good" else (0.06, 0.25)
        if abs(point.ndvi - expected) > tolerance:
            continue
        fitted = expected + weight * (point.ndvi - expected)
        fitted = max(
            min(left.ndvi, right.ndvi), min(max(left.ndvi, right.ndvi), fitted)
        )
        accepted.append(Observation(point.day, fitted, point.source))
    return sorted(accepted, key=lambda point: point.day)


def _peaks_and_valleys(series: list[Observation]) -> tuple[list[int], list[int]]:
    clear = [i for i, point in enumerate(series) if point.source == "clear"]
    baseline = min(series[i].ndvi for i in clear)
    peaks: list[int] = []
    valleys: list[int] = []
    for j, index in enumerate(clear):
        value = series[index].ndvi
        if value < MIN_PEAK_NDVI:
            continue
        if (j and series[clear[j - 1]].ndvi >= value) or (
            j + 1 < len(clear) and series[clear[j + 1]].ndvi > value
        ):
            continue
        if not peaks:
            peaks.append(index)
            continue
        previous = peaks[-1]
        valley = min(
            (i for i in clear if previous <= i <= index), key=lambda i: series[i].ndvi
        )
        # 谷底须让较弱一峰也回落到接近基线，避免旺长阶段的短时波动被判为换茬。
        lower_peak = min(series[previous].ndvi, value)
        min_drop = max(MIN_AMPLITUDE, (lower_peak - baseline) * 0.5)
        if lower_peak - series[valley].ndvi >= min_drop:
            valleys.append(valley)
            peaks.append(index)
        elif value > series[previous].ndvi:
            peaks[-1] = index
    return peaks, valleys


def _season_window(series: list[Observation], peak: int) -> dict | None:
    peak_value = series[peak].ndvi
    # 分别以两侧的实测低值为基线，弱势作物用本季振幅确定边界。
    left_base = min(point.ndvi for point in series[: peak + 1])
    right_base = min(point.ndvi for point in series[peak:])
    rise, fall = peak_value - left_base, peak_value - right_base
    if max(rise, fall) < MIN_AMPLITUDE:
        return None
    start_threshold = left_base + BOUNDARY_FRACTION * rise
    end_threshold = right_base + BOUNDARY_FRACTION * fall
    first, last = peak, peak
    if rise >= MIN_AMPLITUDE:
        while first > 0 and series[first - 1].ndvi >= start_threshold:
            first -= 1
    else:
        first = 0
    if fall >= MIN_AMPLITUDE:
        while last + 1 < len(series) and series[last + 1].ndvi >= end_threshold:
            last += 1
    else:
        last = len(series) - 1
    observed = series[first : last + 1]
    clear_count = sum(point.source == "clear" for point in observed)
    if clear_count < 3 or (observed[-1].day - observed[0].day).days < 20:
        return None

    start_evidence = series[first - 1 : first + 1] if first > 0 else []
    end_evidence = series[last : last + 2] if last + 1 < len(series) else []
    complete = bool(start_evidence and end_evidence)
    clear_edges = all(
        point.source == "clear" for point in start_evidence + end_evidence
    )
    return {
        "start_date": observed[0].day.isoformat() if start_evidence else None,
        "end_date": observed[-1].day.isoformat() if end_evidence else None,
        "observed_start": observed[0].day.isoformat(),
        "observed_end": observed[-1].day.isoformat(),
        "peak_date": series[peak].day.isoformat(),
        "peak_ndvi": round(peak_value, 4),
        "start_interval": [point.day.isoformat() for point in start_evidence] or None,
        "end_interval": [point.day.isoformat() for point in end_evidence] or None,
        "confidence": "medium"
        if complete and clear_edges and clear_count >= 5
        else "low",
        "status": "complete"
        if complete
        else "open_end"
        if start_evidence
        else "partial",
        "observation_count": len(observed),
        "decloud_observation_count": len(observed) - clear_count,
        "decloud_boundary": not clear_edges,
    }


def window_months(windows: list[dict]) -> tuple[int, ...]:
    """按真实日期窗口取月份，支持跨年冬作；缺边界使用已观测范围。"""
    months: set[int] = set()
    for window in windows:
        first = window.get("start_date") or window.get("observed_start")
        last = window.get("end_date") or window.get("observed_end")
        if not first or not last:
            continue
        day, end = date.fromisoformat(first), date.fromisoformat(last)
        while day <= end:
            months.add(day.month)
            day = date(day.year + (day.month == 12), day.month % 12 + 1, 1)
    return tuple(sorted(months))


def infer_index_rows(indices: list[dict]) -> dict:
    """适配旧评估输入：质量未经确认的统计行不能成为自动推断依据。"""
    points = []
    for row in indices:
        if str(row.get("layer_type") or row.get("layer") or "").upper() != "NDVI":
            continue
        quality = number(row.get("quality_score", row.get("quality")))
        explicit_official = row.get("official")
        # 显式的 False 表示调用方已确认该行不可信，不能再由历史质量分阈值反向升级。
        official = (
            explicit_official
            if isinstance(explicit_official, bool)
            else quality is not None and quality >= 0.7
        )
        try:
            day = date.fromisoformat(str(row.get("date"))[:10])
        except ValueError:
            continue
        points.append(
            {"date": day.isoformat(), "ndvi": row.get("mean"), "official": official}
        )
    days = [date.fromisoformat(p["date"]) for p in points]
    return infer_phenology(
        points,
        start=min(days) if days else date(2015, 1, 1),
        end=max(days) if days else date(2015, 1, 1),
    )
