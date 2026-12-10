"""季节长势报告：NDVI 突降又回升日期从 NDVI 时序中去掉（地块 4196 数值）。"""

import unittest

from app.reports.season_growth.facts import season_growth_ndvi_dip_dates

PARCEL_4196 = [
    ("2026-07-13", 0.639272, True),
    ("2026-07-16", 0.01626, False),
    ("2026-07-18", 0.577155, True),
    ("2026-07-21", 0.40006, False),
    ("2026-07-23", 0.665018, True),
    ("2026-09-24", 0.574648, True),
    ("2026-09-26", 0.004, False),
    ("2026-09-29", 0.265844, True),
    ("2026-10-01", 0.451173, True),
]


class SeasonGrowthDipTests(unittest.TestCase):
    def test_parcel_4196(self):
        rows = [
            {"date": d, "scene_id": f"s-{d}", "ndvi_avg": v, "official": ok}
            for d, v, ok in PARCEL_4196
        ]
        excluded = season_growth_ndvi_dip_dates(rows)
        self.assertEqual(excluded, {"2026-09-29"})


if __name__ == "__main__":
    unittest.main()
