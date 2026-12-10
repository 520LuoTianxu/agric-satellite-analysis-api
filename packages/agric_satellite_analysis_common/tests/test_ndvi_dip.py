"""NDVI 突降又回升规则（与前端 ndvi-realistic-filter.ts 同口径），数值取自地块 4196。"""

import unittest

from agric_satellite_analysis_common.biweekly.scene_rows import (
    biweekly_ndvi_dip_dates,
    to_observation,
)
from agric_satellite_analysis_common.land_assessment_ndvi import exclude_ndvi_dip_rows
from agric_satellite_analysis_common.ndvi_dip import (
    daily_ndvi_series,
    ndvi_dip_rebound_dates,
    ndvi_dip_rebound_dates_from_rows,
)

# 地块 4196：日期, NDVI, 地块云量, 是否可靠（前端「仅显示有效观测」口径）
PARCEL_4196 = [
    ("2026-07-13", 0.639272, 0.72, True),
    ("2026-07-16", 0.01626, 99.04, False),
    ("2026-07-18", 0.577155, None, True),  # 前端靠晴空 83.6% 放行；此处直接按可靠给
    ("2026-07-21", 0.40006, 97.13, False),
    ("2026-07-23", 0.665018, 0.04, True),
    ("2026-09-24", 0.574648, 5.0, True),
    ("2026-09-26", 0.004, 100.0, False),
    ("2026-09-29", 0.265844, 12.0, True),
    ("2026-10-01", 0.451173, 8.0, True),
]


def _rows(reliable_key="ok"):
    return [
        {"date": d, "ndvi_avg": v, "parcel_cloud_cover_pct": c, reliable_key: ok}
        for d, v, c, ok in PARCEL_4196
    ]


class SharedRuleTests(unittest.TestCase):
    def test_parcel_4196_sep29_excluded_jul18_kept(self):
        excluded = ndvi_dip_rebound_dates_from_rows(
            _rows(), is_reliable=lambda r: r["ok"]
        )
        self.assertIn("2026-09-29", excluded)
        self.assertNotIn("2026-07-18", excluded)
        self.assertEqual(excluded, {"2026-09-29"})

    def test_cloudy_sep26_is_not_a_neighbour(self):
        # 若把 9/26（NDVI 0.004，云量 100）当邻居，9/29 的前降为负，不会被排除。
        rows = _rows()
        for r in rows:
            if r["date"] == "2026-09-26":
                r["ok"] = True
        self.assertNotIn(
            "2026-09-29",
            ndvi_dip_rebound_dates_from_rows(rows, is_reliable=lambda r: r["ok"]),
        )

    def test_one_sided_neighbours_never_excluded(self):
        series = daily_ndvi_series(
            [
                {"date": "2026-09-24", "ndvi_avg": 0.574648},
                {"date": "2026-09-29", "ndvi_avg": 0.265844},
            ],
            is_reliable=lambda r: True,
        )
        self.assertEqual(ndvi_dip_rebound_dates(series), set())
        series = daily_ndvi_series(
            [
                {"date": "2026-09-29", "ndvi_avg": 0.265844},
                {"date": "2026-10-01", "ndvi_avg": 0.451173},
            ],
            is_reliable=lambda r: True,
        )
        self.assertEqual(ndvi_dip_rebound_dates(series), set())

    def test_strict_thresholds(self):
        def run(prev, value, nxt):
            rows = [
                {"date": "2026-01-01", "ndvi_avg": prev},
                {"date": "2026-01-02", "ndvi_avg": value},
                {"date": "2026-01-03", "ndvi_avg": nxt},
            ]
            return ndvi_dip_rebound_dates_from_rows(rows, is_reliable=lambda r: True)

        self.assertEqual(run(0.75, 0.5, 0.8), set())  # 前降正好 0.25
        self.assertEqual(run(0.9, 0.5, 0.64), set())  # 后升 0.14，不超过 0.15
        self.assertEqual(run(0.56, 0.25, 0.41), {"2026-01-02"})
        self.assertEqual(run(0.51, 0.25, 0.41), {"2026-01-02"})

    def test_same_day_products_collapse_to_reliable_one(self):
        rows = [
            {"date": "2026-09-24", "ndvi_avg": 0.574648, "ok": True},
            {"date": "2026-09-29", "ndvi_avg": 0.01, "ok": False},
            {"date": "2026-09-29", "ndvi_avg": 0.265844, "ok": True},
            {"date": "2026-10-01", "ndvi_avg": 0.451173, "ok": True},
        ]
        series = daily_ndvi_series(rows, is_reliable=lambda r: r["ok"])
        self.assertEqual(len(series), 3)
        self.assertEqual(ndvi_dip_rebound_dates(series), {"2026-09-29"})


class BiweeklyRuleTests(unittest.TestCase):
    def test_biweekly_uses_its_own_cloud_rule_without_clear_fraction_exception(self):
        rows = [
            to_observation(
                {"date": d, "sensor": "S2", "ndvi_avg": v, "parcel_cloud_cover_pct": c}
            )
            for d, v, c, _ok in PARCEL_4196
        ]
        # 7/18 在这条数据里地块云量缺失，双周报退回整景云量 71% > 30 → 不采用，本来就不进报告。
        rows[2]["cloud_cover"] = 71.483797
        excluded = biweekly_ndvi_dip_dates(rows)
        self.assertEqual(excluded, {"2026-09-29"})

    def test_biweekly_jul18_kept_when_eligible(self):
        rows = [
            to_observation(
                {"date": d, "sensor": "S2", "ndvi_avg": v, "parcel_cloud_cover_pct": c if c is not None else 5.0}
            )
            for d, v, c, _ok in PARCEL_4196
        ]
        excluded = biweekly_ndvi_dip_dates(rows)
        self.assertNotIn("2026-07-18", excluded)
        self.assertIn("2026-09-29", excluded)


class AssessmentRuleTests(unittest.TestCase):
    def test_only_ndvi_rows_removed(self):
        indices = []
        for d, v, _c, ok in PARCEL_4196:
            indices.append(
                {"date": d, "layer_type": "NDVI", "mean": v, "official": True}
            )
            indices.append({"date": d, "layer_type": "EVI", "mean": v / 2, "official": True})
            if not ok:
                indices[-2]["official"] = False
                indices[-2]["quality_score"] = 0.1
        kept, excluded = exclude_ndvi_dip_rows(indices)
        self.assertEqual(excluded, ["2026-09-29"])
        ndvi_dates = [r["date"] for r in kept if r["layer_type"] == "NDVI"]
        self.assertNotIn("2026-09-29", ndvi_dates)
        self.assertIn("2026-07-18", ndvi_dates)
        evi_dates = [r["date"] for r in kept if r["layer_type"] == "EVI"]
        self.assertIn("2026-09-29", evi_dates)


if __name__ == "__main__":
    unittest.main()
