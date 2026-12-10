"""NDVI 突降又回升排除：各正式报告共用的一份实现。

规则（与前端 src/lib/ndvi-realistic-filter.ts 的 isNdviDipAndRebound 一致）：
  当前点 NDVI 记为 value，前一个可靠观测的 NDVI 记为 prev，后一个可靠观测的 NDVI 记为 next；
  当 prev - value > 0.25 且 next - value > 0.15 时排除。严格大于，等于阈值不排除。
  前后邻居是时间上最近的可靠观测，跳过已被该报告基础采用规则判掉的点。
  只有单侧可靠邻居时不排除。
  只看 NDVI；不改写数据库里的原始 NDVI，只在报告采用的观测集合里排除。

邻居判定不剔除已被本规则排除的点（与前端一致，前端只跳过基础不可靠点），所以只做一遍。
同一天多景先合成一天：当天有可靠景时取可靠景，否则当天不可靠。
"""

from __future__ import annotations

import math
from collections.abc import Callable, Iterable, Mapping
from datetime import date, datetime
from typing import Any

NDVI_DIP_PREV_DROP = 0.25
NDVI_DIP_NEXT_REBOUND = 0.15
NDVI_DIP_EXCLUSION_REASON = "ndvi_dip_rebound"


def day_of(value: Any) -> str:
    if isinstance(value, datetime):
        return value.date().isoformat()
    if isinstance(value, date):
        return value.isoformat()
    return str(value or "")[:10]


def finite_number(value: Any) -> float | None:
    if value is None or isinstance(value, bool):
        return None
    try:
        number = float(value)
    except (TypeError, ValueError, OverflowError):
        return None
    return number if math.isfinite(number) else None


def daily_ndvi_series(
    rows: Iterable[Mapping[str, Any]] | None,
    *,
    is_reliable: Callable[[Mapping[str, Any]], bool],
    date_key: str = "date",
    value_key: str = "ndvi_avg",
) -> list[dict[str, Any]]:
    """Collapse rows to one NDVI point per day, sorted by date.

    同一天：可靠且有 NDVI 的景优先（多景时取输入顺序最后一景）；当天没有可靠景时，
    该天记为不可靠，只保留一个有限 NDVI 供参考，不当邻居。
    """
    by_day: dict[str, dict[str, Any]] = {}
    for row in rows or []:
        if not isinstance(row, Mapping):
            continue
        day = day_of(row.get(date_key))
        if len(day) < 10:
            continue
        value = finite_number(row.get(value_key))
        reliable = bool(is_reliable(row)) and value is not None
        held = by_day.get(day)
        if held is None:
            by_day[day] = {"date": day, "ndvi": value, "reliable": reliable}
            continue
        if reliable:
            held["ndvi"] = value
            held["reliable"] = True
        elif not held["reliable"] and held["ndvi"] is None and value is not None:
            held["ndvi"] = value
    return [by_day[day] for day in sorted(by_day)]


def ndvi_dip_rebound_dates(series: list[Mapping[str, Any]]) -> set[str]:
    """Dates excluded by the dip-and-rebound rule.

    ``series``：daily_ndvi_series 的输出（按日期升序，每天一点，含窗口外的邻居）。
    """
    reliable_positions = [
        index
        for index, point in enumerate(series)
        if point.get("reliable") and finite_number(point.get("ndvi")) is not None
    ]
    excluded: set[str] = set()
    for order, index in enumerate(reliable_positions):
        if order == 0 or order == len(reliable_positions) - 1:
            continue  # 只有单侧可靠邻居
        value = float(series[index]["ndvi"])
        prev = float(series[reliable_positions[order - 1]]["ndvi"])
        nxt = float(series[reliable_positions[order + 1]]["ndvi"])
        if prev - value > NDVI_DIP_PREV_DROP and nxt - value > NDVI_DIP_NEXT_REBOUND:
            excluded.add(str(series[index]["date"]))
    return excluded


def ndvi_dip_rebound_dates_from_rows(
    rows: Iterable[Mapping[str, Any]] | None,
    *,
    is_reliable: Callable[[Mapping[str, Any]], bool],
    date_key: str = "date",
    value_key: str = "ndvi_avg",
) -> set[str]:
    series = daily_ndvi_series(
        rows, is_reliable=is_reliable, date_key=date_key, value_key=value_key
    )
    return ndvi_dip_rebound_dates(series)
