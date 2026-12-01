"""算法版本与状态枚举。阈值随算法版本一起保存。"""

from __future__ import annotations

ALGORITHM_VERSION_PHASE1 = "land-risk-phase1-v1"
ALGORITHM_VERSION = "land-risk-phase2-v1"

SOURCE_S2_CLEAR = "s2_clear"
SOURCE_S2_DECLOUD = "s2_decloud"
SOURCE_S1 = "s1"
SOURCE_WEATHER = "weather"
SOURCE_PLANTING = "planting_boundary"

CAP_EV20 = "ev20"
CAP_EV01 = "ev01"
CAP_EV02 = "ev02"
CAP_EV03 = "ev03"
CAP_EV04 = "ev04"
CAP_EV05 = "ev05"
CAP_EV06 = "ev06"
CAP_EV08 = "ev08"
CAP_EV09 = "ev09"
CAP_EV11 = "ev11"
CAP_EV13 = "ev13"
CAP_BUNDLE = "bundle"

RISK_GROWTH_LAG = "growth_lag"
RISK_PATCH_EXPANSION = "patch_expansion"
RISK_DUAL_SEASON = "dual_season"
RISK_SEASON_STATUS = "season_status"
RISK_GREENUP = "greenup_offset"
RISK_EMERGENCE_GAP = "emergence_gap"
RISK_STABLE_LOW = "stable_low_zone"
RISK_PONDING = "post_rain_ponding"
RISK_CANOPY_MOISTURE = "canopy_moisture"
RISK_LODGING = "post_wind_lodging"

# 03、06 默认不是业务预警；08/09 同事件，09 不另开卡。
NEVER_DEFAULT_ALERT_RISKS = frozenset(
    {
        RISK_GREENUP,
        RISK_STABLE_LOW,
        RISK_DUAL_SEASON,
        RISK_SEASON_STATUS,
    }
)
# 无确认作物或不一致时，不得虚构这些作物专属预警。
CROP_SPECIFIC_RISKS = frozenset(
    {
        RISK_GREENUP,
        RISK_EMERGENCE_GAP,
        RISK_CANOPY_MOISTURE,
        RISK_LODGING,
    }
)
CROP_INDEPENDENT_RISKS = frozenset(
    {
        RISK_GROWTH_LAG,
        RISK_PATCH_EXPANSION,
        RISK_PONDING,
        RISK_STABLE_LOW,
    }
)

CROP_SOURCE_RECORD = "record"
CROP_SOURCE_SMART_PLAN = "smart_plan"
CROP_SOURCE_FINGERPRINT = "rotation_fingerprint"
CROP_SOURCE_PENDING = "pending"

MAPPING_WHEAT_PILOT = "wheat-smart-pilot-1"
MAPPING_MAIZE_WORKING = "maize-working-basis-1"
REVIEW_PENDING = "PENDING_AGRONOMY_REVIEW"

JUDGMENT_CANDIDATE = "candidate"
JUDGMENT_OBSERVED = "observed"
JUDGMENT_NEEDS_REVIEW = "needs_review"
JUDGMENT_NONE = "none"

CARD_OBSERVED_ANOMALY = "observed_anomaly"
CARD_WAITING_INPUT = "waiting_input"
CARD_INSUFFICIENT_DATA = "insufficient_data"
CARD_RECOVERED = "recovered"
CARD_NO_NEW_RISK = "no_new_risk"

LIFECYCLE_OPEN = "open"
LIFECYCLE_MONITORING = "monitoring"
LIFECYCLE_RECOVERED = "recovered"
LIFECYCLE_EXPIRED = "expired"
LIFECYCLE_ARCHIVED = "archived"

ACTION_NONE = "none"
ACTION_VIEW_ANOMALY = "view_anomaly"
ACTION_VIEW_SEASON_BOUNDS = "view_season_bounds"
ACTION_COMPARE_PATCHES = "compare_patches"
ACTION_VIEW_GREENUP = "view_greenup"
ACTION_VIEW_PONDING = "view_ponding"
ACTION_COMPARE_WIND = "compare_wind"
ACTION_TOGGLE_STABLE_LOW = "toggle_stable_low"
ACTION_VIEW_MOISTURE = "view_moisture"

ATTR_RECORD = "record"
ATTR_PLAN = "plan"
ATTR_OPTICAL = "optical_constraint"

# 与回放口径一致的可解释阈值，随 ALGORITHM_VERSION 保存，不是农学法定线。
MIN_VALID_FRACTION = 0.60
MIN_COMMON_COVERAGE = 0.50
INTRAFIELD_P10_LAG = 0.15
SAME_CROP_MEDIAN_LAG = 0.08
SEASON_END_EXCLUSION_DAYS = 12
CONFIRMATION_OBS = 2
STABLE_IOU = 0.60
MATCH_IOU = 0.30
STABLE_AREA_CHANGE_FRAC = 0.15
OPTICAL_GAP_AFTER_RAIN_DAYS = 14
QUALIFIED_COVERAGE = 0.70

# 第二期筛选阈值，只作工作口径，不是已校准农学门槛。
PONDING_OBSERVE_DAYS = 7
PONDING_RAIN_DAILY_MM = 25.0
PONDING_RAIN_3DAY_MM = 40.0
MNDWI_WATER = 0.20
S1_PONDING_DROP_DB = 2.0
GREENUP_MIN_SPRING_OBS = 2
EMERGENCE_WINDOW_START_DAYS = 25
EMERGENCE_WINDOW_END_DAYS = 35
FIELD_GREENED_SAVI = 0.20
FINGERPRINT_MIN_SEASONS = 3
FINGERPRINT_RATIO = 0.75
WIND_GUST_SCREEN_MS = 17.0
MOISTURE_MIN_INDEPENDENT_OBS = 2
LODGING_OPTICAL_DROP = 0.08

WINTER_WHEAT_KEYS = frozenset(
    {"winter_wheat", "冬小麦", "winter-wheat", "wheat_winter", "wheat", "小麦"}
)
SUMMER_MAIZE_KEYS = frozenset(
    {
        "summer_maize",
        "夏玉米",
        "summer-maize",
        "maize",
        "corn",
        "玉米",
        "summer_corn",
    }
)
