"""种植双周报：NDVI 突降又回升的观测不进入报告采用集合（地块 4196 数值）。"""

import tempfile
import unittest
from pathlib import Path

from agric_satellite_analysis_common.biweekly.catalog import LocalPackCatalog
from agric_satellite_analysis_common.biweekly.scene_rows import to_observation
from agric_satellite_analysis_common.biweekly.trigger import TriggerService

PARCEL_4196 = [
    ("2026-07-13", 0.639272, 0.72),
    ("2026-07-16", 0.01626, 99.04),
    ("2026-07-18", 0.577155, 5.0),
    ("2026-07-21", 0.40006, 97.13),
    ("2026-07-23", 0.665018, 0.04),
    ("2026-09-24", 0.574648, 5.0),
    ("2026-09-26", 0.004, 100.0),
    ("2026-09-29", 0.265844, 12.0),
    ("2026-10-01", 0.451173, 8.0),
]


def _obs(rows=PARCEL_4196):
    return [
        to_observation(
            {"date": d, "sensor": "S2", "scene_id": f"s-{d}", "ndvi_avg": v, "parcel_cloud_cover_pct": c}
        )
        for d, v, c in rows
    ]


class BiweeklyNdviDipTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.service = TriggerService(
            Path(self.tmp.name), LocalPackCatalog(), pdf_renderer=lambda f, d: None, auto_run=False
        )

    def tearDown(self):
        self.tmp.cleanup()

    def _facts(self, window, observations, context=None, prior=None):
        job = self.service.request_generate(
            "6417", "2025/26", "1", defer_run=True, observations_override=observations,
            prior_observations_override=prior or [],
        )
        stored = self.service.get_job(job["job_id"])
        stored["window"] = window
        self.service._write(stored)
        if context is not None:
            self.service.set_payload_fields(job["job_id"], optical_neighbor_context=context)
        facts, _status = self.service.prepare_generate_facts(self.service.get_job(job["job_id"]))
        return facts

    def test_sep29_excluded_from_period_and_listed_as_rejected(self):
        window = {"start": "2026-09-19", "end_exclusive": "2026-10-03"}
        in_window = [o for o in _obs() if window["start"] <= o["date"] < window["end_exclusive"]]
        facts = self._facts(window, in_window)
        dates = [o["date"] for o in facts["observations"]]
        self.assertNotIn("2026-09-29", dates)
        self.assertIn("2026-09-24", dates)
        self.assertIn("2026-10-01", dates)
        rejected = {r["date"]: r["reason"] for r in facts["rejected_optical"]}
        self.assertEqual(rejected.get("2026-09-29"), "ndvi_dip_rebound")
        self.assertEqual(rejected.get("2026-09-26"), "cloud_over_limit")
        self.assertEqual(facts["ndvi_dip_excluded_dates"], ["2026-09-29"])

    def test_window_edge_uses_neighbour_outside_window(self):
        # 本期到 9/29 结束；后一个可靠观测 10/1 在窗口外，由邻居上下文提供。
        window = {"start": "2026-09-16", "end_exclusive": "2026-09-30"}
        in_window = [o for o in _obs() if window["start"] <= o["date"] < window["end_exclusive"]]
        without_context = self._facts(window, in_window)
        self.assertIn("2026-09-29", [o["date"] for o in without_context["observations"]])
        with_context = self._facts(window, in_window, context=_obs())
        dates = [o["date"] for o in with_context["observations"]]
        self.assertNotIn("2026-09-29", dates)
        self.assertNotIn("2026-10-01", dates)  # 窗口外的观测不进正文

    def test_jul18_kept(self):
        window = {"start": "2026-07-11", "end_exclusive": "2026-07-25"}
        in_window = [o for o in _obs() if window["start"] <= o["date"] < window["end_exclusive"]]
        facts = self._facts(window, in_window)
        self.assertIn("2026-07-18", [o["date"] for o in facts["observations"]])
        self.assertEqual(facts["ndvi_dip_excluded_dates"], [])

    def test_prior_comparison_drops_dip_dates(self):
        window = {"start": "2026-10-03", "end_exclusive": "2026-10-17"}
        current = [to_observation({"date": "2026-10-06", "sensor": "S2", "ndvi_avg": 0.5, "parcel_cloud_cover_pct": 3})]
        facts = self._facts(window, current, context=_obs(), prior=_obs())
        prior_dates = [o["date"] for o in facts["prior_observations"]]
        self.assertNotIn("2026-09-29", prior_dates)
        self.assertIn("2026-09-24", prior_dates)


if __name__ == "__main__":
    unittest.main()
