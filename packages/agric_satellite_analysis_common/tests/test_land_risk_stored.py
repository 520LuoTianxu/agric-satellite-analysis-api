from __future__ import annotations

from datetime import date
import unittest
from unittest.mock import patch

from agric_satellite_analysis_common.land_risk_stored import (
    build_emergence,
    build_fingerprint,
    build_ponding_events,
    build_stored_observation_payload,
    patch_from_pixels,
    extract_pixels,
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

    def test_rows_with_missing_pixels_do_not_join_distant_patches(self):
        source = _grid([[0.2, 0.6, 0.6], [0.2, 0.6, 0.6]])
        source["pixels"][3]["lat"] += 0.05
        result = patch_from_pixels(source["pixels"], source)
        self.assertEqual(result["patch_area_ha"], 0.01)
        self.assertEqual(len(result["patch_geojson"]["coordinates"]), 1)

    def test_three_day_rain_keeps_wet_endpoints_and_radar_uses_nearby_same_orbit(self):
        weather = [
            {"date": "2024-07-16", "precipitation_sum": 22},
            {"date": "2024-07-17", "precipitation_sum": 0},
            {"date": "2024-07-18", "precipitation_sum": 22},
            {"date": "2024-07-19", "precipitation_sum": 0},
        ]
        radar_pixels = {"format": "lonlat_v1", "pixels": [{"VV_db": -12, "lon": 116, "lat": 37}]}
        ambiguous = [
            {"date": "2024-01-11", "relative_orbit": 47, "pixel_data": radar_pixels},
            {"date": "2024-07-19", "relative_orbit": 47, "pixel_data": radar_pixels},
            {"date": "2024-07-21", "relative_orbit": 75, "pixel_data": radar_pixels},
        ]
        def rain_event(radar):
            return build_ponding_events(
                weather=weather, s2_scenes=[], s1_scenes=radar, as_of=date(2024, 7, 28)
            )[0]

        stale = rain_event(ambiguous)
        self.assertEqual((stale["rain_start"], stale["rain_end"]), ("2024-07-16", "2024-07-18"))
        self.assertFalse(stale["s1_same_orbit"])
        fresh = rain_event(ambiguous + [
            {"date": "2024-07-10", "relative_orbit": 75, "pixel_data": radar_pixels},
        ])
        self.assertTrue(fresh["s1_same_orbit"])
        self.assertEqual(fresh["s1_post_date"], "2024-07-21")

    def test_savi_confirmation_requires_two_independent_matching_observations(self):
        product = _grid([[0.15, 0.62], [0.64, 0.63]])
        for pixel in product["pixels"]:
            pixel["SAVI"] = pixel["NDVI"]
        first = {"date": "2024-07-27", "scene_id": "A", "acquisition_id": "one", "pixel_data": product}
        duplicate = {**first, "scene_id": "A-v2"}
        second = {**first, "date": "2024-07-30", "scene_id": "B", "acquisition_id": "two"}

        def emergence(scenes):
            return build_emergence(s2_scenes=scenes, sow_date=date(2024, 7, 1), as_of=date(2024, 8, 4))

        single = emergence([first, duplicate])
        self.assertTrue(single["field_greened"])
        self.assertEqual(single["obs_count"], 1)
        self.assertFalse(single["persistent"])
        self.assertTrue(emergence([first, duplicate, second])["persistent"])
        self.assertFalse(emergence([first, {**second, "acquisition_id": "one"}])["persistent"])

    def test_fingerprint_counts_normal_same_crop_seasons_and_decodes_each_scene_once(self):
        crops = ["winter_wheat"] * 5 + ["summer_maize", None]
        windows, scenes = [], []
        for i, crop in enumerate(crops):
            year = 2018 + i
            peak = date(year, 5, 1)
            windows.append({"start": date(year, 3, 1), "end": date(year, 6, 1),
                            "peak": peak, "season_id": str(year), "crop_label": crop})
            normal = i in (1, 4)
            scenes.append({"date": peak, "scene_id": str(year),
                           "pixel_data": _grid([[0.6 if normal else 0.2, 0.64], [0.64, 0.65]])})
        with patch("agric_satellite_analysis_common.land_risk_stored.extract_pixels", wraps=extract_pixels) as decode:
            result = build_stored_observation_payload(
                s2_scenes=scenes, optical_windows=windows, crop_label="winter_wheat",
                as_of=date(2025, 7, 1)
            )["fingerprint"]
            self.assertEqual(decode.call_count, len(scenes))
        self.assertEqual(result["comparable_seasons"], 5)
        self.assertIsNone(result["geojson"])
        confirmed = build_fingerprint(
            s2_scenes=[scene for i, scene in enumerate(scenes) if i != 4],
            optical_windows=windows, crop_label="winter_wheat", as_of=date(2025, 7, 1),
        )
        self.assertEqual(confirmed["comparable_seasons"], 4)
        self.assertEqual(confirmed["geojson"]["coordinates"], [[116.0, 36.8]])


if __name__ == "__main__":
    unittest.main()
