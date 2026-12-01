from __future__ import annotations

from datetime import date
import unittest

from agric_satellite_analysis_common.land_risk_stored import (
    FINGERPRINT_MIN_SEASONS,
    FINGERPRINT_RATIO,
    INTRAFIELD_P10_LAG,
    PONDING_RAIN_3DAY_MM,
    PONDING_RAIN_DAILY_MM,
    build_stored_observation_payload,
    rain_windows,
)


def _grid(rows, *, ndvi=None, ndmi=None, mndwi=None):
    pixels = []
    for i, row in enumerate(rows):
        for j, val in enumerate(row):
            pixels.append(
                {
                    "lon": 116.0 + j * 0.0001,
                    "lat": 36.8 + i * 0.0001,
                    "clear": 1,
                    "NDVI": ndvi[i][j] if ndvi else val,
                    "NDMI": ndmi[i][j] if ndmi else 0.05,
                    "MNDWI": mndwi[i][j] if mndwi else -0.3,
                }
            )
    return {
        "format": "lonlat_v1",
        "pixels": pixels,
        "analysis_grid": {"cell_size_m": {"x": 10.0, "y": 10.0}},
    }


class StoredObservationTests(unittest.TestCase):

    def test_rain_windows_use_official_daily_and_3day_thresholds(self):
        weather = [
            {"date": "2024-07-01", "precipitation_sum": 10},
            {"date": "2024-07-02", "precipitation_sum": 20},
            {"date": "2024-07-03", "precipitation_sum": 15},
            {"date": "2024-07-10", "precipitation_sum": 30},
        ]
        windows = rain_windows(weather)
        self.assertEqual(
            [(w["start"], w["end"]) for w in windows],
            [("2024-07-01", "2024-07-03"), ("2024-07-10", "2024-07-10")],
        )

    def test_payload_does_not_invent_midpoint_residual_gust_or_savi(self):
        high = [[0.6, 0.62], [0.61, 0.63]]
        dry = [[0.02, 0.01], [0.0, -0.02]]
        water = [[0.25, 0.28], [0.22, 0.3]]
        scenes = [
            {
                "date": "2024-07-08",
                "scene_id": "S2A",
                "qualified": True,
                "pixel_data": _grid(high, ndvi=high, ndmi=dry, mndwi=water),
            }
        ]
        weather = [
            {
                "date": "2024-07-05",
                "precipitation_sum": 40,
                "et0_fao_mm": 4,
            }
        ]
        payload = build_stored_observation_payload(
            s2_scenes=scenes,
            weather=weather,
            as_of=date(2024, 7, 12),
        )
        self.assertIsNone(payload["greenup"]["midpoint_date"])
        self.assertIsNone(payload["moisture"]["ndmi_residual"])
        self.assertEqual(payload["wind_events"], [])
        self.assertIsNone(payload["emergence"]["date"])
        self.assertTrue(payload["ponding_events"])
        ponding = payload["ponding_events"][0]
        self.assertEqual(ponding["optical_date"], "2024-07-08")
        self.assertGreater(ponding["mndwi_median"], 0.2)
        self.assertIsInstance(payload["patches"], dict)


if __name__ == "__main__":
    unittest.main()
