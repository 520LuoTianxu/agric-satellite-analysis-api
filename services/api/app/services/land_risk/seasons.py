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


def _season_id(prefix: str, start: date, end: date | None, given: str | None) -> str:
    if given:
        return given
    end_s = end.isoformat() if end else "open"
    return f"{prefix}:{start.isoformat()}:{end_s}"


def _overlaps(a_start: date, a_end: date | None, b_start: date, b_end: date | None) -> bool:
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



def _looks_like_summer_maize(window: OpticalWindow) -> bool:
    """夏作窗：初夏起、秋前结束。只作轮作指纹判断，不是品种鉴定。"""
    if window.end <= window.start:
        return False
    return 5 <= window.start.month <= 7 and 8 <= window.end.month <= 10


def _optical_crop_judgment(window: OpticalWindow) -> str | None:
    if _looks_like_overwinter(window):
        return "冬小麦"
    if _looks_like_summer_maize(window):
        return "夏玉米"
    return None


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
                amplitude=max(filter(None, [cur.amplitude, nxt.amplitude]), default=None),
            )
            # 前窗秋峰、后窗春峰，中间停顿不超过一个越冬季。
            autumn_start = cur.start.month >= 9 or cur.start.month <= 1
            spring_end = 3 <= nxt.end.month <= 7
            if autumn_start and spring_end and gap <= 80 and _looks_like_overwinter(combined):
                merged.append(combined)
                i += 2
                continue
        merged.append(cur)
        i += 1
    return merged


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
    if records:
        for rec in sorted(records, key=lambda r: r.sow_date or r.harvest_date or date.min):
            start = rec.sow_date or rec.harvest_date
            assert start is not None
            end = rec.harvest_date
            if _is_winter_wheat(rec.crop) and rec.sow_date and rec.harvest_date:
                # 冬小麦秋播到次年麦收是同一季。
                if rec.harvest_date < rec.sow_date:
                    end = rec.harvest_date
            windows.append(
                SeasonWindow(
                    season_id=_season_id("record", start, end, rec.season_id),
                    start=start,
                    end=end,
                    crop_label=rec.crop,
                    crop_confirmed=True,
                    attribution_source=ATTR_RECORD,
                    confidence="high",
                )
            )
        source = ATTR_RECORD
        crop_confirmed = True
        unconfirmed_dual = False
    elif plans:
        for rec in sorted(plans, key=lambda r: r.sow_date or r.harvest_date or date.min):
            start = rec.sow_date or rec.harvest_date
            assert start is not None
            end = rec.harvest_date
            windows.append(
                SeasonWindow(
                    season_id=_season_id("plan", start, end, rec.season_id),
                    start=start,
                    end=end,
                    crop_label=rec.crop,
                    crop_confirmed=bool(rec.crop),
                    attribution_source=ATTR_PLAN,
                    confidence="medium",
                )
            )
        source = ATTR_PLAN
        crop_confirmed = all(w.crop_confirmed for w in windows) and bool(windows)
        unconfirmed_dual = False
    else:
        merged = _merge_overwinter(optical_windows)
        for win in merged:
            overwinter = _looks_like_overwinter(win)
            judged = _optical_crop_judgment(win)
            windows.append(
                SeasonWindow(
                    season_id=_season_id("optical", win.start, win.end, None),
                    start=win.start,
                    end=win.end,
                    crop_label=judged,
                    crop_confirmed=False,
                    attribution_source=ATTR_OPTICAL,
                    confidence="low",
                    note="rotation_fingerprint_judgment" if judged else "optical_unconfirmed",
                    extras={
                        "overwinter_unsplit": overwinter,
                        "crop_judgment": bool(judged),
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
    return {
        "windows": [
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
        ],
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
    for item in windows:
        start = date.fromisoformat(item["start_date"])
        end_s = item.get("end_date")
        end = date.fromisoformat(end_s) if end_s else start + timedelta(days=365)
        if start <= as_of <= end:
            return item
    return windows[-1] if windows else None
