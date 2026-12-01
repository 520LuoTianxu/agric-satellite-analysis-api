"""风险卡中文文案。专业平实，不写算法细节，缺测不能写成无风险。"""

from __future__ import annotations

from app.services.land_risk.constants import (
    ACTION_COMPARE_PATCHES,
    ACTION_NONE,
    ACTION_VIEW_ANOMALY,
    ACTION_VIEW_SEASON_BOUNDS,
    CARD_INSUFFICIENT_DATA,
    CARD_NO_NEW_RISK,
    CARD_OBSERVED_ANOMALY,
    CARD_RECOVERED,
    CARD_WAITING_INPUT,
    JUDGMENT_CANDIDATE,
)


def _mu(area_ha: float | None) -> str | None:
    if area_ha is None:
        return None
    mu = area_ha * 15.0
    if mu < 10:
        return f"{mu:.1f} 亩"
    return f"{mu:.0f} 亩"


def card_status_label(status: str) -> str:
    return {
        CARD_OBSERVED_ANOMALY: "有实测异常",
        CARD_WAITING_INPUT: "等待输入",
        CARD_INSUFFICIENT_DATA: "资料不足",
        CARD_RECOVERED: "已恢复",
        CARD_NO_NEW_RISK: "当前未发现新风险",
    }.get(status, status)


def growth_lag_copy(result: dict) -> dict:
    latest = result.get("latest_flag") or {}
    area = _mu(latest.get("patch_area_ha"))
    label = latest.get("patch_label") or "田内偏低区"
    date = latest.get("date")
    if result["card_status"] == CARD_OBSERVED_ANOMALY:
        bits = [label]
        if area:
            bits.append(f"约 {area}")
        if result.get("judgment_status") == JUDGMENT_CANDIDATE:
            summary = "、".join(bits) + "，待下一次合格观测确认"
        else:
            summary = "、".join(bits) + "，长势持续偏低"
        action = ACTION_VIEW_ANOMALY if result.get("locatable") else ACTION_NONE
        action_label = "查看异常位置" if action == ACTION_VIEW_ANOMALY else None
        return {
            "summary": summary,
            "observed_label": f"观测 {date}" if date else None,
            "action_kind": action,
            "action_label": action_label,
        }
    if result["card_status"] == CARD_RECOVERED:
        return {
            "summary": "最新合格观测显示偏低已恢复",
            "observed_label": f"观测 {date}" if date else None,
            "action_kind": ACTION_VIEW_ANOMALY if result.get("locatable") else ACTION_NONE,
            "action_label": "查看异常位置" if result.get("locatable") else None,
        }
    if result["card_status"] in {CARD_WAITING_INPUT, CARD_INSUFFICIENT_DATA}:
        return {
            "summary": "合格影像还不够，还不能判断长势是否掉队",
            "observed_label": None,
            "action_kind": ACTION_NONE,
            "action_label": None,
        }
    return {
        "summary": "当前未发现新的长势掉队",
        "observed_label": f"观测 {date}" if date else None,
        "action_kind": ACTION_NONE,
        "action_label": None,
    }


def patch_replay_copy(result: dict) -> dict:
    earlier = result.get("earlier_date")
    later = result.get("later_date")
    window = f"{earlier} 与 {later}" if earlier and later else None
    if result.get("awaiting_update"):
        return {
            "summary": "保留上次有效斑块回放，等待新的合格对照影像",
            "observed_label": window,
            "action_kind": ACTION_COMPARE_PATCHES,
            "action_label": "查看上次两期位置",
        }
    if not result.get("replay_ok"):
        return {
            "summary": "共同覆盖不足，还不能回放斑块是否扩张",
            "observed_label": window,
            "action_kind": ACTION_NONE,
            "action_label": None,
        }
    area = _mu(result.get("later_area_ha") or result.get("earlier_area_ha"))
    place = result.get("later_label") or result.get("earlier_label") or "偏低区"
    if result.get("stable"):
        summary = f"{place}位置稳定，未见明显扩张"
        if area:
            summary = f"{place}约 {area}，位置稳定，未见明显扩张"
        return {
            "summary": summary,
            "observed_label": window,
            "action_kind": ACTION_COMPARE_PATCHES,
            "action_label": "对比两期位置",
        }
    if result.get("expanding"):
        summary = f"{place}在两期观测中有扩大"
        if area:
            summary = f"{place}约 {area}，两期对比有扩大"
        return {
            "summary": summary,
            "observed_label": window,
            "action_kind": ACTION_COMPARE_PATCHES,
            "action_label": "对比两期位置",
        }
    return {
        "summary": f"已定位{place}，还不能判断是否扩张",
        "observed_label": window,
        "action_kind": ACTION_COMPARE_PATCHES,
        "action_label": "对比两期位置",
    }


def season_copy(attribution: dict, current: dict | None) -> dict:
    if attribution.get("unconfirmed_dual"):
        return {
            "summary": "发现两段生长窗口，作物待确认",
            "observed_label": None,
            "action_kind": ACTION_VIEW_SEASON_BOUNDS,
            "action_label": "查看两季边界",
            "crop_pending": True,
        }
    if not current:
        return {
            "summary": "尚未划分本季边界",
            "observed_label": None,
            "action_kind": ACTION_NONE,
            "action_label": None,
            "crop_pending": False,
        }
    start = current.get("start_date")
    end = current.get("end_date") or "进行中"
    if current.get("crop_confirmed") and current.get("crop_label"):
        summary = f"本季为{current['crop_label']}，{start} 至 {end}"
        pending = False
    elif current.get("attribution_source") == "optical_constraint":
        summary = f"发现生长窗口 {start} 至 {end}，作物待确认"
        pending = True
    else:
        summary = f"本季窗口 {start} 至 {end}"
        pending = not current.get("crop_confirmed")
    return {
        "summary": summary,
        "observed_label": None,
        "action_kind": ACTION_VIEW_SEASON_BOUNDS,
        "action_label": "查看两季边界",
        "crop_pending": pending,
    }


def coverage_copy(status: dict) -> dict:
    last = status.get("last_qualified_date")
    if status.get("card_status") == CARD_INSUFFICIENT_DATA:
        if status.get("reason") == "optical_gap_after_rain":
            summary = "雨后长时间缺少合格光学影像，资料不足，正在等待更新"
        else:
            summary = "当前资料不足，还不能判断是否有新风险"
        return {
            "summary": summary,
            "observed_label": f"最近有效观测 {last}" if last else None,
            "action_kind": ACTION_NONE,
            "action_label": None,
        }
    if status.get("card_status") == CARD_WAITING_INPUT:
        if last:
            summary = f"最近有效观测 {last}，正在等待更新"
        else:
            summary = "还没有合格观测，正在等待影像"
        return {
            "summary": summary,
            "observed_label": f"最近有效观测 {last}" if last else None,
            "action_kind": ACTION_NONE,
            "action_label": None,
        }
    return {
        "summary": "当前未发现新风险",
        "observed_label": f"最近有效观测 {last}" if last else None,
        "action_kind": ACTION_NONE,
        "action_label": None,
    }


def compose_headline(
    *,
    coverage: dict | None,
    lag: dict | None,
    replay: dict | None,
    season: dict | None,
) -> dict:
    """首屏摘要优先级：实测异常 > 资料不足/等待 > 已恢复 > 未发现新风险。"""
    lag_copy = growth_lag_copy(lag) if lag else None
    replay_copy = patch_replay_copy(replay) if replay else None
    if lag and lag.get("card_status") == CARD_OBSERVED_ANOMALY:
        headline = lag_copy
        # 稳定条带回放补充到摘要，避免误写成正在扩张。
        if replay and replay.get("replay_ok") and lag.get("locatable"):
            extra = replay_copy["summary"] if replay_copy else ""
            if extra and extra not in headline["summary"]:
                headline = {
                    **headline,
                    "summary": headline["summary"] + "。" + extra,
                    "action_kind": ACTION_COMPARE_PATCHES
                    if replay.get("replay_ok")
                    else headline["action_kind"],
                    "action_label": "对比两期位置"
                    if replay.get("replay_ok")
                    else headline["action_label"],
                }
        status = CARD_OBSERVED_ANOMALY
    elif coverage and coverage.get("card_status") in {
        CARD_INSUFFICIENT_DATA,
        CARD_WAITING_INPUT,
    }:
        headline = coverage_copy(coverage)
        status = coverage["card_status"]
    elif lag and lag.get("card_status") == CARD_RECOVERED:
        headline = lag_copy
        status = CARD_RECOVERED
    elif season and season.get("unconfirmed_dual"):
        headline = season_copy(season, (season.get("windows") or [None])[-1] if season.get("windows") else None)
        status = CARD_NO_NEW_RISK
    else:
        headline = {
            "summary": "当前未发现新风险",
            "observed_label": None,
            "action_kind": ACTION_VIEW_SEASON_BOUNDS if season else ACTION_NONE,
            "action_label": "查看两季边界" if season and season.get("windows") else None,
        }
        if coverage:
            cov = coverage_copy(coverage)
            headline["observed_label"] = cov.get("observed_label")
        status = CARD_NO_NEW_RISK
    return {
        "card_status": status,
        "card_status_label": card_status_label(status),
        **headline,
    }
