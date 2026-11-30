"""验证春作、跨年冬作、轮作和缺景边界，不用固定日历制造结果。"""

import unittest
from datetime import date, timedelta

from agric_satellite_analysis_common.phenology import infer_phenology, window_months


def points(start="2025-03-01", values=None, step=10):
    values = values or [
        0.18,
        0.2,
        0.23,
        0.4,
        0.52,
        0.7,
        0.78,
        0.72,
        0.56,
        0.38,
        0.2,
        0.18,
    ]
    first = date.fromisoformat(start)
    return [
        {
            "date": (first + timedelta(days=i * step)).isoformat(),
            "ndvi": value,
            "official": True,
        }
        for i, value in enumerate(values)
    ]


def decloud(day, value, quality="good", candidate=False):
    return {
        "date": day,
        "ndvi": value,
        "source": "uncrtaints_decloud",
        "decloud_quality": quality,
        "official": quality == "good",
        "phenology_candidate": candidate,
    }


class PhenologyTests(unittest.TestCase):
    def infer(self, source, end=date(2026, 12, 31)):
        return infer_phenology(source, start=date(2024, 1, 1), end=end)

    def test_spring_crop_is_not_forced_into_summer(self):
        result = self.infer(points())
        self.assertEqual(result["status"], "detected")
        self.assertLess(result["windows"][0]["start_date"], "2025-06-01")
        self.assertEqual(result["windows"][0]["status"], "complete")
        self.assertEqual(result["windows"][0]["confidence"], "medium")

    def test_cross_year_and_rotation(self):
        winter = self.infer(points("2024-11-01"))
        self.assertEqual(winter["windows"][0]["start_date"][:4], "2024")
        self.assertEqual(winter["windows"][0]["end_date"][:4], "2025")
        rotation = self.infer(points() + points("2025-07-01"))
        self.assertEqual(len(rotation["windows"]), 2)
        self.assertEqual(
            window_months([{"start_date": "2024-11-01", "end_date": "2025-02-15"}]),
            (1, 2, 11, 12),
        )

    def test_no_future_observations_and_open_end(self):
        source = points()
        cutoff = date.fromisoformat(source[7]["date"])
        full = self.infer(source, end=cutoff)
        clipped = self.infer(source[:8], end=cutoff)
        self.assertEqual(full, clipped)
        self.assertIsNone(full["windows"][0]["end_date"])
        self.assertEqual(full["windows"][0]["status"], "open_end")

    def test_sparse_cloudy_and_duplicate_dates_are_not_seasons(self):
        source = points()
        self.assertEqual(self.infer(source[:3] * 5)["status"], "insufficient_data")
        self.assertEqual(
            self.infer([{**p, "official": False} for p in source])["status"],
            "insufficient_data",
        )
        sparse = self.infer(points(step=50))
        self.assertFalse(sparse["windows"])

    def test_flat_green_series_is_not_declared_unplanted(self):
        result = self.infer(points(values=[0.7] * 12))
        self.assertEqual(result["status"], "no_distinct_cycle")
        self.assertFalse(result["windows"])

    def test_invalid_values_do_not_add_evidence(self):
        result = self.infer(points(values=[float("nan"), float("inf"), 9, -0.3]))
        self.assertEqual(result["observation_count"], 1)

    def test_separate_baselines_keep_the_weaker_crop_and_a_turnover_valley(self):
        source = points(
            values=[
                0.18,
                0.19,
                0.39,
                0.66,
                0.83,
                0.8,
                0.55,
                0.23,
                0.21,
                0.31,
                0.38,
                0.43,
                0.4,
                0.32,
                0.23,
                0.19,
            ],
            step=7,
        )
        source.append(decloud("2025-04-22", 0.55))
        result = self.infer(source)
        first, second = result["windows"]
        self.assertLess(first["end_date"], "2025-04-26")
        self.assertGreater(second["start_date"], "2025-04-26")
        self.assertEqual(second["peak_ndvi"], 0.43)
        self.assertEqual(result["decloud_observation_count"], 0)

    def test_a_dip_inside_the_high_plateau_stays_one_season(self):
        source = points(
            values=[
                0.2,
                0.24,
                0.42,
                0.62,
                0.80,
                0.61,
                0.57,
                0.66,
                0.78,
                0.71,
                0.53,
                0.42,
                0.23,
                0.2,
            ],
            step=7,
        )
        (window,) = self.infer(source)["windows"]
        self.assertEqual(window["status"], "complete")

    def test_anchored_decloud_refines_a_boundary_and_retains_clear_peak(self):
        source = points()
        result = self.infer(
            [
                *source,
                decloud("2025-03-27", 0.37),
                decloud("2025-04-15", 0.61, "fair", candidate=True),
                decloud(source[6]["date"], 0.95),
                decloud("2025-04-16", 0.65, "bad", candidate=True),
                decloud("2025-04-17", 0.65, "fair"),
            ]
        )
        window = result["windows"][0]
        self.assertEqual(window["start_interval"], ["2025-03-21", "2025-03-27"])
        self.assertEqual(window["peak_ndvi"], 0.78)
        self.assertEqual(result["decloud_observation_count"], 2)
        self.assertTrue(window["decloud_boundary"])
        self.assertEqual(window["confidence"], "low")

    def test_reconstruction_cannot_bridge_a_long_gap_between_clear_scenes(self):
        source = points(step=50)
        result = self.infer([*source, decloud("2025-03-21", 0.19)])
        self.assertEqual(result["decloud_observation_count"], 0)
        self.assertEqual(result["max_gap_days"], 50)
        self.assertFalse(result["windows"])


if __name__ == "__main__":
    unittest.main()
