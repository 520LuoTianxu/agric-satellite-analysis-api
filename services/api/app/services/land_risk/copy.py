"""风险卡中文文案。专业平实，不写算法细节，缺测不能写成无风险。"""

from __future__ import annotations

from app.services.land_risk.constants import (
    ACTION_COMPARE_PATCHES,
    ACTION_COMPARE_WIND,
    ACTION_NONE,
    ACTION_TOGGLE_STABLE_LOW,
    ACTION_VIEW_ANOMALY,
    ACTION_VIEW_GREENUP,
    ACTION_VIEW_MOISTURE,
    ACTION_VIEW_PONDING,
    ACTION_VIEW_SEASON_BOUNDS,
    CARD_INSUFFICIENT_DATA,
    CARD_NO_NEW_RISK,
    CARD_OBSERVED_ANOMALY,
    CARD_RECOVERED,
    CARD_WAITING_INPUT,
    JUDGMENT_CANDIDATE,
    RISK_CANOPY_MOISTURE,
    RISK_EMERGENCE_GAP,
    RISK_LODGING,
    RISK_PONDING,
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
    # 已有兜底作物名时不再用「作物待确认」盖住两季边界。
    if attribution.get("unconfirmed_dual") and not (current or {}).get("crop_label"):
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
        if current.get("crop_label"):
            summary = (
                f"判断为{current['crop_label']}（不是田间核实品种），{start} 至 {end}"
            )
        else:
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



def greenup_copy(result: dict) -> dict:
    date = result.get("midpoint_date")
    uncertainty = result.get("midpoint_uncertainty_days")
    if result.get("card_status") in {CARD_WAITING_INPUT, CARD_INSUFFICIENT_DATA}:
        summary = "春季观测还不够，增绿中点只给出范围或等待更新，不发布正式返青时差"
        if date:
            summary = f"春季观测不足，遥感增绿中点暂记为 {date} 附近，不作为正式返青时差"
        return {
            "summary": summary,
            "observed_label": f"增绿中点 {date}" if date else None,
            "action_kind": ACTION_VIEW_GREENUP if date else ACTION_NONE,
            "action_label": "查看增绿中点" if date else None,
        }
    if date:
        bits = [f"遥感增绿中点 {date}"]
        if uncertainty is not None:
            bits.append(f"不确定度约 {uncertainty:.0f} 天")
        summary = "，".join(bits) + "。这不是农学返青日，也未用 2 km 环比较早晚"
        return {
            "summary": summary,
            "observed_label": f"增绿中点 {date}",
            "action_kind": ACTION_VIEW_GREENUP,
            "action_label": "查看增绿中点",
        }
    return {
        "summary": "还没有可用的遥感增绿中点",
        "observed_label": None,
        "action_kind": ACTION_NONE,
        "action_label": None,
    }


def emergence_copy(result: dict) -> dict:
    area = _mu(result.get("patch_area_ha"))
    date = result.get("date")
    if result.get("card_status") == CARD_WAITING_INPUT:
        return {
            "summary": "还没有播种记录，先按估计窗口筛选或等待播种记录，不编缺苗面积",
            "observed_label": None,
            "action_kind": ACTION_NONE,
            "action_label": None,
        }
    if result.get("reason") == "field_not_generally_greened":
        return {
            "summary": "整田尚未普遍见绿，不称为缺苗，也不给出苗率",
            "observed_label": f"观测 {date}" if date else None,
            "action_kind": ACTION_NONE,
            "action_label": None,
        }
    if result["card_status"] == CARD_OBSERVED_ANOMALY:
        bits = ["出苗后相对偏低斑，可作为查苗线索"]
        if area:
            bits = [f"出苗后相对偏低斑约 {area}，可作为查苗线索"]
        bits.append("不是出苗率")
        return {
            "summary": "，".join(bits),
            "observed_label": f"观测 {date}" if date else None,
            "action_kind": ACTION_VIEW_ANOMALY,
            "action_label": "查看异常位置",
        }
    return {
        "summary": "当前未见需要查苗的缺绿斑",
        "observed_label": f"观测 {date}" if date else None,
        "action_kind": ACTION_NONE,
        "action_label": None,
    }


def fingerprint_copy(result: dict) -> dict:
    area = _mu(result.get("core_area_ha"))
    if not result.get("layer_available"):
        if result.get("comparable_seasons", 0) < 3:
            summary = "可比较季不足 3 个，暂不生成稳定低位区图层"
        else:
            summary = "还没有可展示的稳定低位区"
        return {
            "summary": summary,
            "observed_label": None,
            "action_kind": ACTION_NONE,
            "action_label": None,
        }
    summary = "稳定低位区多年复发，不能写成正在扩张的灾斑，原因待现场核实"
    if area:
        summary = f"稳定低位区约 {area}，位置多年复发，不能写成正在扩张，原因待现场核实"
    return {
        "summary": summary,
        "observed_label": None,
        "action_kind": ACTION_TOGGLE_STABLE_LOW,
        "action_label": "查看稳定低位区",
    }


def ponding_copy(result: dict) -> dict:
    rain = None
    if result.get("rain_start") and result.get("rain_end"):
        rain = f"{result['rain_start']} 至 {result['rain_end']}"
    recovery = result.get("recovery") or {}
    if result.get("card_status") in {CARD_WAITING_INPUT, CARD_INSUFFICIENT_DATA}:
        summary = (
            "等待雨后合格影像，后续继续核查滞水"
            if result.get("card_status") == CARD_WAITING_INPUT
            else "雨后 7 天内没有合格影像，资料不足，不能解释成无积水"
        )
        return {
            "summary": summary,
            "observed_label": rain,
            "action_kind": ACTION_NONE,
            "action_label": None,
        }
    if result.get("card_status") == CARD_RECOVERED:
        summary = "已退水，后续观测已见恢复迹象。不编造受灾或恢复面积"
        return {
            "summary": summary,
            "observed_label": rain,
            "action_kind": ACTION_VIEW_PONDING,
            "action_label": "查看雨后观测",
        }
    if result.get("reason") == "unverified_post_rain_water_signal":
        return {
            "summary": "雨后有疑似明水或低散射信号，待下一次观测核实",
            "observed_label": rain,
            "action_kind": ACTION_VIEW_PONDING,
            "action_label": "查看雨后观测",
        }
    if result.get("recovery_started") and recovery.get("awaiting"):
        return {
            "summary": "已退水，待判恢复。不编造受灾或恢复面积",
            "observed_label": rain,
            "action_kind": ACTION_VIEW_PONDING,
            "action_label": "查看雨后观测",
        }
    if result.get("inundation_confirmed"):
        area = _mu(result.get("inundation_area_ha"))
        summary = "雨后发现受淹迹象，正在跟踪"
        if area:
            summary = f"雨后已确认受淹范围约 {area}，正在跟踪"
        return {
            "summary": summary,
            "observed_label": rain,
            "action_kind": ACTION_VIEW_PONDING,
            "action_label": "查看雨后观测",
        }
    return {
        "summary": "已核对雨后影像，未见明显明水，未确认受淹范围。不能据此写成无积水",
        "observed_label": rain,
        "action_kind": ACTION_VIEW_PONDING if result.get("optical_date") or result.get("s1_post_date") else ACTION_NONE,
        "action_label": "查看雨后观测" if result.get("optical_date") or result.get("s1_post_date") else None,
    }


def moisture_copy(result: dict) -> dict:
    date = result.get("date")
    if result.get("card_status") in {CARD_WAITING_INPUT, CARD_INSUFFICIENT_DATA}:
        return {
            "summary": "缺少可比较的冠层水分基线，暂不能判断偏离"
            if result.get("reason") == "missing_ndmi_baseline"
            else "还缺少可用的冠层水分观测",
            "observed_label": None,
            "action_kind": ACTION_NONE,
            "action_label": None,
        }
    if result.get("card_status") == CARD_OBSERVED_ANOMALY:
        if result.get("reason") == "single_period_departure":
            summary = "冠层水分指数相对偏低，目前只是单期偏离，待复核。不断言根区缺水或受旱面积"
        else:
            summary = "冠层水分指数持续相对偏离。不断言根区缺水，也不给出受旱面积"
        return {
            "summary": summary,
            "observed_label": f"观测 {date}" if date else None,
            "action_kind": ACTION_VIEW_MOISTURE,
            "action_label": "查看水分偏离",
        }
    return {
        "summary": "当前未见需要关注的冠层水分偏离",
        "observed_label": f"观测 {date}" if date else None,
        "action_kind": ACTION_NONE,
        "action_label": None,
    }


def lodging_copy(result: dict) -> dict:
    wind = result.get("wind_date")
    window = None
    if result.get("pre_date") and result.get("post_date"):
        window = f"{result['pre_date']} 与 {result['post_date']}"
    elif wind:
        window = f"大风 {wind}"
    if result.get("reason") == "no_post_wind_image" or (
        result.get("card_status") in {CARD_WAITING_INPUT, CARD_INSUFFICIENT_DATA}
        and not result.get("has_post_image")
    ):
        return {
            "summary": "风后没有合格影像，资料不足或待核实，不能写成无倒伏",
            "observed_label": window,
            "action_kind": ACTION_NONE,
            "action_label": None,
        }
    if result.get("card_status") == CARD_INSUFFICIENT_DATA:
        summary = (
            "缺少可配对的风前影像，暂不能判断倒伏"
            if result.get("reason") == "missing_comparable_pre_wind_image"
            else "本次风况或作季未达到倒伏核查条件"
        )
        return {"summary": summary, "observed_label": window,
                "action_kind": ACTION_NONE, "action_label": None}
    if result.get("lodging_confirmed"):
        return {
            "summary": "风前与风后光学、雷达信号一致，待现场核实倒伏程度，不以遥感单独定性",
            "observed_label": window,
            "action_kind": ACTION_COMPARE_WIND,
            "action_label": "比较风前风后",
        }
    if result.get("judgment_status") == "needs_review":
        return {
            "summary": "已比较风前与风后，保持待核实，不定性倒伏"
            if result.get("phenology_excluded")
            else "已比较风前与风后，尚不能排除物候，保持待核实，不定性倒伏",
            "observed_label": window,
            "action_kind": ACTION_COMPARE_WIND,
            "action_label": "比较风前风后",
        }
    return {
        "summary": "已做风后核查，未见可排除物候的成片信号，不定性倒伏",
        "observed_label": window,
        "action_kind": ACTION_COMPARE_WIND if result.get("has_post_image") else ACTION_NONE,
        "action_label": "比较风前风后" if result.get("has_post_image") else None,
    }


def _phase2_candidates(emergence, ponding, moisture, lodging) -> list[tuple[dict, dict, int]]:
    """返回 (result, copy, priority)。数字越小越优先。"""
    items = []
    mapping = [
        (lodging, lodging_copy, 1),
        (ponding, ponding_copy, 1),
        (emergence, emergence_copy, 2),
        (moisture, moisture_copy, 3),
    ]
    for result, fn, pri in mapping:
        if result and result.get("card_status") == CARD_OBSERVED_ANOMALY:
            items.append((result, fn(result), pri))
    items.sort(key=lambda row: (not row[0].get("alert_eligible"), row[2]))
    return items


def compose_headline(
    *,
    coverage: dict | None,
    lag: dict | None,
    replay: dict | None,
    season: dict | None,
    emergence: dict | None = None,
    ponding: dict | None = None,
    moisture: dict | None = None,
    lodging: dict | None = None,
    greenup: dict | None = None,
) -> dict:
    """首屏摘要优先级：实测异常 > 资料不足/等待 > 已恢复 > 未发现新风险。"""
    lag_copy = growth_lag_copy(lag) if lag else None
    replay_copy = patch_replay_copy(replay) if replay else None
    phase2 = _phase2_candidates(emergence, ponding, moisture, lodging)
    ponding_gap = ponding and ponding.get("card_status") in {
        CARD_INSUFFICIENT_DATA,
        CARD_WAITING_INPUT,
    }
    if phase2:
        result, headline, _pri = phase2[0]
        headline = {
            **headline,
            "headline_risk_type": {
                "ev05": RISK_EMERGENCE_GAP,
                "ev08": RISK_PONDING,
                "ev11": RISK_CANOPY_MOISTURE,
                "ev13": RISK_LODGING,
            }[result["capability"]],
        }
        status = CARD_OBSERVED_ANOMALY
    elif lag and lag.get("card_status") == CARD_OBSERVED_ANOMALY:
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
    elif ponding and ponding.get("card_status") == CARD_RECOVERED:
        headline = {**ponding_copy(ponding), "headline_risk_type": RISK_PONDING}
        status = CARD_RECOVERED
    elif coverage and coverage.get("card_status") in {
        CARD_INSUFFICIENT_DATA,
        CARD_WAITING_INPUT,
    }:
        headline = coverage_copy(coverage)
        status = coverage["card_status"]
    elif ponding_gap:
        headline = {**ponding_copy(ponding), "headline_risk_type": RISK_PONDING}
        status = ponding["card_status"]
    elif lag and lag.get("card_status") == CARD_RECOVERED:
        headline = lag_copy
        status = CARD_RECOVERED
    elif season and season.get("unconfirmed_dual"):
        windows = season.get("windows") or []
        headline = season_copy(season, windows[-1] if windows else None)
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
    # 03 增绿中点只作为补充信息，不改写首屏状态。
    supplement = None
    if greenup and (greenup.get("midpoint_date") or greenup.get("card_status") in {
        CARD_WAITING_INPUT,
        CARD_INSUFFICIENT_DATA,
    }):
        supplement = greenup_copy(greenup)
    return {
        "card_status": status,
        "card_status_label": card_status_label(status),
        "greenup_supplement": supplement,
        **headline,
    }
