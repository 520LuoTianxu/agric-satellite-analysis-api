"""能力 04：双季轮作指纹。记录/方案优先，光学只做约束，不单独切开冬小麦。"""

from __future__ import annotations

from datetime import date, timedelta

from app.services.land_risk.constants import (
    ALGORITHM_VERSION,
    ATTR_OPTICAL,
    ATTR_PLAN,
    ATTR_RECORD,
    WINTER_WHEAT_KEYS,
)
from app.services.land_risk.types import OpticalWindow, PlantingRecord, SeasonWindow


def _norm_crop(value: str | None) -> str | None:
    if not value:
        return None
    return value.strip().lower().replace(" ", "_")


def _is_winter_wheat(crop: str | None) -> bool:
    key = _norm_crop(crop)
    return bool(key and (key in WINTER_WHEAT_KEYS or "冬小麦" in (crop or "")))


def _season_id(prefix: str, start: date, given: str | None) -> str:
    if given:
        return given
    return f"{prefix}:{start.isoformat()}"


def _overlaps(
    a_start: date, a_end: date | None, b_start: date, b_end: date | None
) -> bool:
    a_stop = a_end or date.max
    b_stop = b_end or date.max
    return a_start <= b_stop and b_start <= a_stop


def _looks_like_overwinter(window: OpticalWindow) -> bool:
    """秋播到次年麦收跨年窗，即使中间有越冬谷也不应切成两季。"""
    if window.end <= window.start:
        return False
    span = (window.end - window.start).days
    if span < 120:
        return False
    crosses_year = window.end.year > window.start.year
    autumn = window.start.month >= 9
    early_summer_end = window.end.month <= 7
    return crosses_year and autumn and early_summer_end




def classify_optical_window_kind(start: date, end: date | None) -> str | None:
    """按窗口时间区分越冬季与夏作季，不是品种鉴定。"""
    finish = end or start
    if start.month >= 9 or start.month <= 1:
        if finish.month <= 7 or finish.month >= 9:
            return "overwinter"
    if start.month <= 3 and 4 <= finish.month <= 7:
        return "overwinter"
    if 5 <= start.month <= 8 and 6 <= finish.month <= 11:
        return "summer"
    return None


def _window_dates(window: dict) -> tuple[date, date | None] | None:
    raw_start = window.get("start_date") or window.get("start")
    if not raw_start:
        return None
    start = raw_start if isinstance(raw_start, date) else date.fromisoformat(str(raw_start)[:10])
    raw_end = window.get("end_date") or window.get("end")
    end = None
    if raw_end:
        end = raw_end if isinstance(raw_end, date) else date.fromisoformat(str(raw_end)[:10])
    return start, end


def _may_fill_optical_crop(window: dict) -> bool:
    if window.get("crop_confirmed") or window.get("crop_label"):
        return False
    source = window.get("attribution_source") or ""
    return source in {"", ATTR_OPTICAL}


def apply_optical_crop_fallback(windows: list[dict]) -> list[dict]:
    """无本田方案或田间核实时的作物兜底：两季为冬小麦+夏玉米，一季按窗口时间判断小麦或玉米。"""
    if not windows:
        return windows
    kinds = []
    for window in windows:
        parsed = _window_dates(window)
        kinds.append(classify_optical_window_kind(*parsed) if parsed else None)
    present = {kind for kind in kinds if kind}
    dual = "overwinter" in present and "summer" in present
    filled: list[dict] = []
    for window, kind in zip(windows, kinds):
        item = dict(window)
        if kind and _may_fill_optical_crop(item):
            if dual:
                item["crop_label"] = "冬小麦" if kind == "overwinter" else "夏玉米"
            else:
                item["crop_label"] = "小麦" if kind == "overwinter" else "玉米"
            extras = dict(item.get("extras") or {})
            extras["crop_judgment"] = True
            extras["crop_judgment_rule"] = "dual_rotation" if dual else "single_season_calendar"
            item["extras"] = extras
        filled.append(item)
    return filled


def _merge_overwinter(windows: list[OpticalWindow]) -> list[OpticalWindow]:
    """避免 #111 把秋峰—越冬谷—春峰切成两段或丢掉秋峰。"""
    if len(windows) < 2:
        return list(windows)
    ordered = sorted(windows, key=lambda w: w.start)
    merged: list[OpticalWindow] = []
    i = 0
    while i < len(ordered):
        cur = ordered[i]
        if i + 1 < len(ordered):
            nxt = ordered[i + 1]
            gap = (nxt.start - cur.end).days
            combined = OpticalWindow(
                start=cur.start,
                end=nxt.end,
                peak=nxt.peak or cur.peak,
                valley=cur.valley or nxt.valley,
                amplitude=max(
                    filter(None, [cur.amplitude, nxt.amplitude]), default=None
                ),
            )
            # 前窗秋峰、后窗春峰，中间停顿不超过一个越冬季。
            autumn_start = cur.start.month >= 9 or cur.start.month <= 1
            spring_end = 3 <= nxt.end.month <= 7
            if (
                autumn_start
                and spring_end
                and gap <= 80
                and _looks_like_overwinter(combined)
            ):
                merged.append(combined)
                i += 2
                continue
        merged.append(cur)
        i += 1
    return merged


def _same_season(record: PlantingRecord, plan: PlantingRecord) -> bool:
    if record.season_id and plan.season_id:
        return record.season_id == plan.season_id
    a, b = _norm_crop(record.crop), _norm_crop(plan.crop)
    generic_wheat = {"wheat", "小麦"}
    same_wheat = (
        _is_winter_wheat(a) and (_is_winter_wheat(b) or b in generic_wheat)
    ) or (_is_winter_wheat(b) and a in generic_wheat)
    if a and b and a != b and not same_wheat:
        return False
    record_day = record.sow_date or record.harvest_date
    plan_start = plan.sow_date or plan.harvest_date
    return bool(
        record_day
        and plan_start
        and (
            abs((record_day - plan_start).days) <= 35
            or (plan.harvest_date and plan_start <= record_day <= plan.harvest_date)
        )
    )


def _documented_window(
    item: PlantingRecord, plan: PlantingRecord | None, *, is_plan: bool = False
) -> SeasonWindow:
    start = item.sow_date or (plan and plan.sow_date) or item.harvest_date
    assert start is not None
    end = item.harvest_date or (plan and plan.harvest_date)
    # 错配或未填的收割日期保留为未知。
    if end is not None and end < start:
        end = None
    crop = item.crop or (plan and plan.crop)
    source = ATTR_PLAN if is_plan else ATTR_RECORD
    return SeasonWindow(
        season_id=_season_id(
            source, start, item.season_id or (plan and plan.season_id)
        ),
        start=start,
        end=end,
        crop_label=crop,
        crop_confirmed=bool(crop),
        attribution_source=source,
        confidence="medium" if is_plan else "high",
    )


def attribute_seasons(
    records: list[PlantingRecord] | None,
    plans: list[PlantingRecord] | None = None,
    optical_windows: list[OpticalWindow] | None = None,
) -> dict:
    """生成风险侧季属。不写回正式双周报季窗。"""
    records = [r for r in (records or []) if r.sow_date or r.harvest_date]
    plans = [p for p in (plans or []) if p.sow_date or p.harvest_date]
    optical_windows = list(optical_windows or [])

    windows: list[SeasonWindow] = []
    if records or plans:
        # 每一茬各自取证。实绩只覆盖匹配的计划，保留轮作里的其它茬。
        matched_plans: set[int] = set()
        for rec in sorted(records, key=lambda r: r.sow_date or r.harvest_date):
            match = next(
                (
                    (index, plan)
                    for index, plan in enumerate(plans)
                    if index not in matched_plans and _same_season(rec, plan)
                ),
                None,
            )
            plan = match[1] if match else None
            if match:
                matched_plans.add(match[0])
            windows.append(_documented_window(rec, plan))
        windows.extend(
            _documented_window(plan, None, is_plan=True)
            for index, plan in enumerate(plans)
            if index not in matched_plans
        )
        windows.sort(key=lambda win: win.start)
        # 只有播种记录的作季仍是开放边界，但归属不能延伸到下一茬播种之后。
        source = ATTR_RECORD if records else ATTR_PLAN
        crop_confirmed = bool(windows) and all(win.crop_confirmed for win in windows)
        unconfirmed_dual = False
    else:
        merged = _merge_overwinter(optical_windows)
        for win in merged:
            overwinter = _looks_like_overwinter(win)
            # 单年光学边界可以区分作季，不能凭月份识别冬小麦、玉米或花生。
            windows.append(
                SeasonWindow(
                    season_id=_season_id("optical", win.start, None),
                    start=win.start,
                    end=win.end,
                    crop_label=None,
                    crop_confirmed=False,
                    attribution_source=ATTR_OPTICAL,
                    confidence="low",
                    note="optical_unconfirmed",
                    extras={
                        "overwinter_unsplit": overwinter,
                    },
                )
            )
        source = ATTR_OPTICAL
        crop_confirmed = False
        unconfirmed_dual = len(windows) >= 2

    # 光学只约束已有记录/方案的边界，不把一季冬小麦再切开。
    if source in {ATTR_RECORD, ATTR_PLAN} and optical_windows:
        for win in windows:
            if not _is_winter_wheat(win.crop_label):
                continue
            for optical in optical_windows:
                if _overlaps(win.start, win.end, optical.start, optical.end):
                    # 仅记录约束，不替换起止日，不拆季。
                    win.extras["optical_constraint"] = {
                        "start": optical.start.isoformat(),
                        "end": optical.end.isoformat(),
                        "applied": False,
                    }

    freeze_stage_compare = not crop_confirmed
    payload_windows = [
        {
            "season_id": w.season_id,
            "start_date": w.start.isoformat(),
            "end_date": w.end.isoformat() if w.end else None,
            "crop_label": w.crop_label,
            "crop_confirmed": w.crop_confirmed,
            "attribution_source": w.attribution_source,
            "confidence": w.confidence,
            "note": w.note,
            "extras": w.extras,
        }
        for w in windows
    ]
    if source == ATTR_OPTICAL:
        payload_windows = apply_optical_crop_fallback(payload_windows)
    return {
        "windows": payload_windows,
        "attribution_source": source,
        "crop_confirmed": crop_confirmed,
        "unconfirmed_dual": unconfirmed_dual,
        "freeze_stage_compare": freeze_stage_compare,
        "algorithm_version": ALGORITHM_VERSION,
    }


def current_season(
    attribution: dict, as_of: date, preferred_id: str | None = None
) -> dict | None:
    windows = attribution.get("windows") or []
    if preferred_id:
        for item in windows:
            if item.get("season_id") == preferred_id:
                return item
    for item in reversed(windows):
        start = date.fromisoformat(item["start_date"])
        end = (
            date.fromisoformat(item["end_date"])
            if item.get("end_date")
            else start + timedelta(days=365)
        )
        if start <= as_of:
            return item if as_of <= end else None
    return None
