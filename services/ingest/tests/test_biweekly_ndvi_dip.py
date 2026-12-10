"""下载机补序列时，像元产品不能把 NDVI 突降又回升被排除的日期补回报告。"""

import unittest

from app.reports.biweekly.enrichment import attach_report_inputs


def _product(day: str, ndvi: float) -> dict:
    return {
        "land_id": "4196",
        "date": day,
        "sensor": "S2",
        "parcel_cloud_cover_pct": 5.0,
        "ndvi_avg": ndvi,
        "columns": {"lon": [112.0, 112.1], "lat": [37.0, 37.1], "NDVI": [ndvi, ndvi]},
    }


class EnrichmentDipTests(unittest.TestCase):
    def test_dip_date_not_readded_from_products(self):
        facts = {
            "land_id": "4196",
            "period": {"start": "2026-09-19", "end_inclusive": "2026-10-02", "end_exclusive": "2026-10-03"},
            "observations": [
                {"date": "2026-09-24", "sensor": "S2", "ndvi_avg": 0.574648},
                {"date": "2026-10-01", "sensor": "S2", "ndvi_avg": 0.451173},
            ],
            "prior_observations": [],
            "rejected_optical": [{"date": "2026-09-29", "reason": "ndvi_dip_rebound"}],
            "ndvi_dip_excluded_dates": ["2026-09-29"],
        }
        products = [
            _product("2026-09-24", 0.574648),
            _product("2026-09-29", 0.265844),
            _product("2026-10-01", 0.451173),
        ]
        attach_report_inputs(facts, products)
        dates = [row["date"] for row in facts["metric_series"]]
        self.assertNotIn("2026-09-29", dates)
        self.assertIn("2026-09-24", dates)
        self.assertIn("2026-10-01", dates)
        rejected = {r["date"]: r["reason"] for r in facts["data_quality"]["rejected"]}
        self.assertEqual(rejected.get("2026-09-29"), "ndvi_dip_rebound")


if __name__ == "__main__":
    unittest.main()
