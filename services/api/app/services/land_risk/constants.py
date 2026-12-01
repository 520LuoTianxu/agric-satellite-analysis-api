"""第一期算法版本与状态枚举。阈值随算法版本一起保存。"""

from __future__ import annotations

ALGORITHM_VERSION = "land-risk-phase1-v1"

SOURCE_S2_CLEAR = "s2_clear"
SOURCE_S2_DECLOUD = "s2_decloud"
SOURCE_S1 = "s1"
SOURCE_WEATHER = "weather"
SOURCE_PLANTING = "planting_boundary"

CAP_EV20 = "ev20"
CAP_EV01 = "ev01"
CAP_EV02 = "ev02"
CAP_EV04 = "ev04"
CAP_BUNDLE = "bundle"

RISK_GROWTH_LAG = "growth_lag"
RISK_PATCH_EXPANSION = "patch_expansion"
RISK_DUAL_SEASON = "dual_season"
RISK_SEASON_STATUS = "season_status"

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

WINTER_WHEAT_KEYS = frozenset(
    {"winter_wheat", "冬小麦", "winter-wheat", "wheat_winter"}
)
