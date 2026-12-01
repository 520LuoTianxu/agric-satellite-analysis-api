"""作物来源与生育期工作映射。冲突或都没有时写作物待确认，不虚构专属预警。"""

from __future__ import annotations

from datetime import date

from app.services.land_risk.constants import (
    CROP_INDEPENDENT_RISKS,
    CROP_SOURCE_FINGERPRINT,
    CROP_SOURCE_PENDING,
    CROP_SOURCE_RECORD,
    CROP_SOURCE_SMART_PLAN,
    CROP_SPECIFIC_RISKS,
    MAPPING_MAIZE_WORKING,
    MAPPING_WHEAT_PILOT,
    NEVER_DEFAULT_ALERT_RISKS,
    REVIEW_PENDING,
    RISK_CANOPY_MOISTURE,
    RISK_EMERGENCE_GAP,
    RISK_GROWTH_LAG,
    RISK_LODGING,
    RISK_PATCH_EXPANSION,
    RISK_PONDING,
    SUMMER_MAIZE_KEYS,
    WINTER_WHEAT_KEYS,
)

NOT_FIELD_VERIFIED = "不是田间核实品种"
PENDING_LABEL = "作物待确认"

# 华北冬小麦/夏玉米的工作日历，只作现网阶段映射的工作基础，不是农学定稿。
WHEAT_MONTH_STAGES = {
    10: "播种期",
    11: "出苗期",
    12: "分蘖期",
    1: "越冬期",
    2: "越冬期",
    3: "返青期",
    4: "拔节孕穗期",
    5: "灌浆期",
    6: "成熟期",
}
MAIZE_MONTH_STAGES = {
    6: "出苗期",
    7: "营养生长期",
    8: "抽雄吐丝期",
    9: "灌浆期",
    10: "成熟期",
}

STAGE_GROUPS = {
    "播种期": "pre",
    "出苗期": "emergence",
    "分蘖期": "vegetative",
    "越冬期": "dormancy",
    "返青期": "greenup",
    "拔节孕穗期": "transition",
    "抽穗期": "reproductive",
    "灌浆期": "reproductive",
    "成熟期": "maturity",
    "营养生长期": "vegetative",
    "抽雄吐丝期": "reproductive",
}

# 某类预警在哪些生育期组展示。监测层（03/06）不走预警列表。
ALERT_STAGE_GROUPS = {
    RISK_EMERGENCE_GAP: {"emergence", "vegetative"},
    RISK_CANOPY_MOISTURE: {"vegetative", "greenup", "transition", "reproductive"},
    RISK_LODGING: {"transition", "reproductive", "maturity"},
    RISK_GROWTH_LAG: {
        "vegetative",
        "greenup",
        "transition",
        "reproductive",
        "maturity",
    },
    RISK_PATCH_EXPANSION: {
        "vegetative",
        "greenup",
        "transition",
        "reproductive",
        "maturity",
    },
    RISK_PONDING: None,  # 作物季内均相关
}


def _norm(value: str | None) -> str | None:
    if not value:
        return None
    return value.strip().lower().replace(" ", "_").replace("-", "_")


def crop_family(label: str | None) -> str | None:
    key = _norm(label)
    if not key:
        return None
    raw = label or ""
    if key in WINTER_WHEAT_KEYS or "冬小麦" in raw or (key == "小麦"):
        return "winter_wheat"
    if key in {"spring_maize", "spring_corn"} or "春玉米" in raw:
        return "spring_maize"
    if key in SUMMER_MAIZE_KEYS or "夏玉米" in raw:
        return "summer_maize"
    if key in {"maize", "corn", "玉米"} or "玉米" in raw:
        return "maize_unspecified"
    return key


def same_crop_family(a: str | None, b: str | None) -> bool:
    fa, fb = crop_family(a), crop_family(b)
    return bool(fa and fb and fa == fb)


def _plan_crop(plans: list[dict] | None, season: dict | None) -> dict | None:
    if not plans or not season:
        return None
    sid = season.get("season_id")
    start = season.get("start_date")
    # 已切分作季时只读该季方案，不能拿整块地最新一茬覆盖历史作季。
    for plan in plans:
        if sid and plan.get("season_id") == sid:
            return plan
    for plan in plans:
        if (
            start
            and str(plan.get("sow_date") or plan.get("start_date") or "")[:10] == start
        ):
            return plan
    return None


def resolve_crop_source(
    *,
    season: dict | None,
    attribution: dict | None = None,
    plans: list[dict] | None = None,
) -> dict:
    """优先 SMART 方案，其次轮作指纹判断；冲突或都没有则待确认。"""
    attribution = attribution or {}
    season = season or {}
    plan = _plan_crop(plans, season)
    plan_label = None
    if plan:
        plan_label = plan.get("crop") or plan.get("crop_label")
    record_label = None
    source = season.get("attribution_source") or attribution.get("attribution_source")
    confirmed = bool(season.get("crop_confirmed"))
    season_label = season.get("crop_label")
    if source == "record" and (season_label or confirmed):
        record_label = season_label
    if source == "plan" and season_label and not plan_label:
        plan_label = season_label
    fingerprint_label = None
    if season.get("extras", {}).get("crop_judgment") or (
        season_label and not confirmed and source == "optical_constraint"
    ):
        fingerprint_label = season_label

    if record_label:
        return {
            "status": "resolved",
            "source": CROP_SOURCE_RECORD,
            "crop_label": record_label,
            "crop_family": crop_family(record_label),
            "crop_confirmed": True,
            "display_label": record_label,
            "note": None,
            "pending": False,
        }
    if (
        plan_label
        and fingerprint_label
        and not same_crop_family(plan_label, fingerprint_label)
    ):
        return {
            "status": "pending",
            "source": CROP_SOURCE_PENDING,
            "crop_label": None,
            "crop_family": None,
            "crop_confirmed": False,
            "display_label": PENDING_LABEL,
            "note": f"方案为{plan_label}，轮作指纹判断为{fingerprint_label}，不一致。{PENDING_LABEL}。",
            "pending": True,
            "plan_label": plan_label,
            "fingerprint_label": fingerprint_label,
        }
    if plan_label:
        return {
            "status": "resolved",
            "source": CROP_SOURCE_SMART_PLAN,
            "crop_label": plan_label,
            "crop_family": crop_family(plan_label),
            "crop_confirmed": False,
            "display_label": plan_label,
            "note": "来自 SMART 本田方案，不是田间核实品种。",
            "pending": False,
        }
    if fingerprint_label:
        return {
            "status": "judged",
            "source": CROP_SOURCE_FINGERPRINT,
            "crop_label": fingerprint_label,
            "crop_family": crop_family(fingerprint_label),
            "crop_confirmed": False,
            "display_label": f"判断为{fingerprint_label}",
            "note": f"由轮作指纹判断为{fingerprint_label}，{NOT_FIELD_VERIFIED}。",
            "pending": False,
        }
    return {
        "status": "pending",
        "source": CROP_SOURCE_PENDING,
        "crop_label": None,
        "crop_family": None,
        "crop_confirmed": False,
        "display_label": PENDING_LABEL,
        "note": PENDING_LABEL,
        "pending": True,
    }


def estimate_phenology(
    crop_context: dict, as_of: date | None, season: dict | None = None
) -> dict:
    """有确认或可判断作物时使用现网阶段映射作工作基础；无作物不猜阶段。"""
    as_of_day = as_of.isoformat() if as_of else ""
    outside_season = season and (
        as_of_day < (season.get("start_date") or "")
        or (season.get("end_date") and as_of_day > season["end_date"])
    )
    if not as_of or not crop_context or crop_context.get("pending") or outside_season:
        return {
            "stage_name": None,
            "stage_group": None,
            "mapping_version": None,
            "review_status": None,
            "available": False,
            "note": "评估日不在作季内。"
            if outside_season
            else "作物待确认，不猜测生育期。",
        }
    family = crop_context.get("crop_family")
    if family == "winter_wheat":
        stage = WHEAT_MONTH_STAGES.get(as_of.month)
        return {
            "stage_name": stage,
            "stage_group": STAGE_GROUPS.get(stage) if stage else None,
            "mapping_version": MAPPING_WHEAT_PILOT,
            "review_status": REVIEW_PENDING,
            "available": bool(stage),
            "note": "工作基础来自现网小麦阶段映射（wheat-smart-pilot-1），尚未农学定稿。",
        }
    if family == "summer_maize":
        stage = MAIZE_MONTH_STAGES.get(as_of.month)
        return {
            "stage_name": stage,
            "stage_group": STAGE_GROUPS.get(stage) if stage else None,
            "mapping_version": MAPPING_MAIZE_WORKING,
            "review_status": REVIEW_PENDING,
            "available": bool(stage),
            "note": "夏玉米阶段为工作日历，尚未农学定稿。",
        }
    return {
        "stage_name": None,
        "stage_group": None,
        "mapping_version": None,
        "review_status": REVIEW_PENDING,
        "available": False,
        "note": "尚无该作物的阶段映射，不猜测生育期。",
    }


def alert_is_relevant(
    risk_type: str,
    *,
    alert_eligible: bool,
    crop_context: dict,
    phenology: dict | None,
) -> bool:
    if not alert_eligible:
        return False
    if risk_type in NEVER_DEFAULT_ALERT_RISKS:
        return False
    pending = bool(crop_context.get("pending"))
    if pending and risk_type in CROP_SPECIFIC_RISKS:
        return False
    if pending and risk_type not in CROP_INDEPENDENT_RISKS:
        return False
    # 指纹判断或方案作物仍不把 03 当预警（已在 NEVER_DEFAULT 排除）。
    groups = ALERT_STAGE_GROUPS.get(risk_type, None)
    if groups is None:
        return True
    if crop_context.get("pending"):
        return risk_type in CROP_INDEPENDENT_RISKS
    stage_group = (phenology or {}).get("stage_group")
    if not stage_group:
        # 有作物但阶段未知时，作物专属预警先不展示，避免乱猜。
        return risk_type in CROP_INDEPENDENT_RISKS
    return stage_group in groups


def build_crop_context(
    *,
    season: dict | None,
    attribution: dict | None = None,
    plans: list[dict] | None = None,
    as_of: date | None = None,
) -> dict:
    crop = resolve_crop_source(season=season, attribution=attribution, plans=plans)
    phenology = estimate_phenology(crop, as_of, season)
    return {"crop": crop, "phenology": phenology}
