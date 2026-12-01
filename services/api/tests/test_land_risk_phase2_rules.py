"""第二期 03/05/06/08/09/11/13：发布边界、缺测文案与作物/生育期过滤。"""

from __future__ import annotations

import unittest
from dataclasses import replace
from datetime import date, datetime, timezone

from app.services.land_risk.constants import (
    CARD_INSUFFICIENT_DATA,
    CARD_OBSERVED_ANOMALY,
    CARD_RECOVERED,
    CARD_WAITING_INPUT,
    JUDGMENT_NEEDS_REVIEW,
    JUDGMENT_OBSERVED,
    MAPPING_WHEAT_PILOT,
    REVIEW_PENDING,
    RISK_EMERGENCE_GAP,
    RISK_GREENUP,
    RISK_LODGING,
    RISK_PONDING,
)
from app.services.land_risk.copy import (
    emergence_copy,
    greenup_copy,
    lodging_copy,
    moisture_copy,
    ponding_copy,
)
from app.services.land_risk.crop_context import (
    alert_is_relevant,
    build_crop_context,
    resolve_crop_source,
)
from app.services.land_risk.emergence import assess_emergence
from app.services.land_risk.evaluate import BundleInput, evaluate_bundle
from app.services.land_risk.fingerprint import assess_fingerprint
from app.services.land_risk.greenup import assess_greenup
from app.services.land_risk.lodging import assess_lodging
from app.services.land_risk.moisture import assess_moisture
from app.services.land_risk.ponding import assess_ponding
from app.services.land_risk.seasons import attribute_seasons
from app.services.land_risk.types import (
    EmergenceInput,
    FingerprintInput,
    GreenupInput,
    MoistureInput,
    OpticalWindow,
    PlantingRecord,
    PondingInput,
    QualityInput,
    RainWindow,
    WindEventInput,
    ZoneMidpoint,
)


class GreenupTests(unittest.TestCase):
    def test_midpoint_is_not_agronomic_or_official_offset(self):
        result = assess_greenup(
            GreenupInput(
                midpoint_date=date(2026, 3, 25),
                midpoint_uncertainty_days=5,
                spring_obs_count=3,
                zone_midpoints=(
                    ZoneMidpoint("north", date(2026, 3, 25), 0),
                    ZoneMidpoint("south", date(2026, 3, 27), 2),
                ),
            )
        )
        self.assertFalse(result["is_agronomic_greenup"])
        self.assertFalse(result["official_offset_published"])
        self.assertFalse(result["alert_eligible"])
        copy = greenup_copy(result)
        self.assertIn("不是农学返青日", copy["summary"])
        self.assertNotIn("早返青", copy["summary"])
        self.assertNotIn("晚返青", copy["summary"])

    def test_ring_timing_is_rejected(self):
        result = assess_greenup(
            GreenupInput(
                midpoint_date=date(2026, 3, 25),
                spring_obs_count=3,
                ring_used_for_timing=True,
            )
        )
        self.assertFalse(result["official_offset_published"])
        self.assertEqual(result["reason"], "ring_not_same_crop_baseline")

    def test_sparse_spring_obs_wait_and_do_not_publish_offset(self):
        result = assess_greenup(
            GreenupInput(midpoint_date=date(2026, 3, 25), spring_obs_count=1)
        )
        self.assertEqual(result["card_status"], CARD_INSUFFICIENT_DATA)
        self.assertFalse(result["official_offset_published"])
        self.assertIn("不作为正式返青时差", greenup_copy(result)["summary"])


class EmergenceTests(unittest.TestCase):
    def test_no_sowing_does_not_invent_area(self):
        result = assess_emergence(
            EmergenceInput(patch_area_ha=1.2, field_greened=True, obs_count=2)
        )
        self.assertEqual(result["card_status"], CARD_WAITING_INPUT)
        self.assertIsNone(result["patch_area_ha"])
        self.assertFalse(result["invented_area"])
        self.assertIsNone(result["emergence_rate"])

    def test_ungreened_field_is_not_called_missing(self):
        result = assess_emergence(
            EmergenceInput(
                sow_date=date(2025, 6, 10),
                field_greened=False,
                field_median=0.13,
                patch_area_ha=2.0,
                window_start=date(2025, 7, 5),
                window_end=date(2025, 7, 15),
                date=date(2025, 7, 8),
            )
        )
        self.assertFalse(result["called_missing_seedlings"])
        self.assertIsNone(result["emergence_rate"])
        self.assertIsNone(result["patch_area_ha"])
        self.assertIn("不称为缺苗", emergence_copy(result)["summary"])
        self.assertIn("出苗率", emergence_copy(result)["summary"])

    def test_persistent_patch_is_scout_clue_and_may_alert(self):
        result = assess_emergence(
            EmergenceInput(
                sow_date=date(2025, 6, 10),
                field_greened=True,
                field_median=0.35,
                patch_area_ha=1.1,
                persistent=True,
                obs_count=2,
                date=date(2025, 7, 8),
            )
        )
        self.assertEqual(result["card_status"], CARD_OBSERVED_ANOMALY)
        self.assertTrue(result["alert_eligible"])
        self.assertFalse(result["called_missing_seedlings"])
        self.assertIsNone(result["emergence_rate"])
        self.assertIn("查苗线索", emergence_copy(result)["summary"])


class FingerprintTests(unittest.TestCase):
    def test_fewer_than_three_seasons_has_no_layer(self):
        result = assess_fingerprint(
            FingerprintInput(
                comparable_seasons=2, core_area_ha=2.13, geojson={"type": "Polygon"}
            )
        )
        self.assertFalse(result["layer_available"])
        self.assertFalse(result["alert_eligible"])
        self.assertIsNone(result["geojson"])

    def test_stable_layer_is_not_expanding(self):
        result = assess_fingerprint(
            FingerprintInput(
                comparable_seasons=4,
                core_area_ha=2.13,
                core_fraction=0.17,
                geojson={"type": "Polygon", "coordinates": []},
                season_kind="winter",
            )
        )
        self.assertTrue(result["layer_available"])
        self.assertFalse(result["expanding"])
        self.assertFalse(result["cause_stated"])
        self.assertFalse(result["alert_eligible"])


class PondingTests(unittest.TestCase):
    def test_seven_day_gap_is_insufficient_not_no_ponding(self):
        result = assess_ponding(
            PondingInput(
                rain_start=date(2023, 7, 29),
                rain_end=date(2023, 7, 31),
                amount_mm=156,
                days_since_rain=12,
                has_qualified_optical_within_7d=False,
            )
        )
        self.assertEqual(result["card_status"], CARD_INSUFFICIENT_DATA)
        self.assertFalse(result["interpreted_as_no_ponding"])
        self.assertFalse(result["inundation_confirmed"])
        self.assertIsNone(result["recovery"])
        copy = ponding_copy(result)
        self.assertIn("资料不足", copy["summary"])
        self.assertIn("不能解释成无积水", copy["summary"])
        self.assertNotIn("无积水。", copy["summary"].replace("不能解释成无积水", ""))

    def test_unconfirmed_does_not_start_recovery_or_invent_area(self):
        result = assess_ponding(
            PondingInput(
                rain_start=date(2023, 7, 29),
                rain_end=date(2023, 7, 31),
                days_since_rain=11,
                has_qualified_optical_within_7d=True,
                optical_date=date(2023, 8, 5),
                mndwi_median=-0.1,
                receding_observed=True,
                recovery_slope=0.02,
                inundation_area_ha=3.0,
            )
        )
        self.assertFalse(result["inundation_confirmed"])
        self.assertFalse(result["recovery_started"])
        self.assertIsNone(result["inundation_area_ha"])
        self.assertIsNone(result["recovery"])

    def test_confirmed_event_can_alert_and_attach_recovery(self):
        result = assess_ponding(
            PondingInput(
                rain_start=date(2023, 7, 29),
                rain_end=date(2023, 7, 31),
                has_qualified_optical_within_7d=True,
                optical_date=date(2023, 8, 4),
                inundation_confirmed=True,
                inundation_area_ha=1.5,
                receding_observed=True,
                recovery_date=date(2023, 8, 10),
            )
        )
        self.assertEqual(result["event_key"], "rain:2023-07-29:2023-07-31")
        self.assertTrue(result["recovery_started"])
        self.assertTrue(result["alert_eligible"])
        self.assertEqual(result["recovery"]["reason"], "receded_awaiting_recovery")
        self.assertIn("已退水，待判恢复", ponding_copy(result)["summary"])
        recovered = assess_ponding(
            PondingInput(
                rain_start=date(2023, 7, 29),
                rain_end=date(2023, 7, 31),
                has_qualified_optical_within_7d=True,
                inundation_confirmed=True,
                inundation_area_ha=1.5,
                optical_date=date(2023, 8, 4),
                receding_observed=True,
                recovery_slope=0.04,
                recovery_date=date(2023, 8, 20),
            )
        )
        self.assertEqual(recovered["card_status"], CARD_RECOVERED)
        self.assertEqual(recovered["event_key"], result["event_key"])


class MoistureTests(unittest.TestCase):
    def test_single_period_is_not_root_zone_drought(self):
        result = assess_moisture(
            MoistureInput(
                date=date(2025, 8, 10),
                ndmi=0.12,
                ndvi=0.6,
                ndmi_residual=-0.08,
                precip_minus_et0_15d=-12,
                independent_obs_count=1,
            )
        )
        self.assertEqual(result["judgment_status"], JUDGMENT_NEEDS_REVIEW)
        self.assertFalse(result["alert_eligible"])
        self.assertFalse(result["root_zone_claimed"])
        self.assertIsNone(result["drought_area_ha"])
        self.assertIn("不断言根区缺水", moisture_copy(result)["summary"])

    def test_persistent_departure_still_has_no_drought_area(self):
        result = assess_moisture(
            MoistureInput(
                date=date(2025, 8, 20),
                ndmi=0.1,
                ndvi=0.58,
                ndmi_residual=-0.09,
                independent_obs_count=2,
            )
        )
        self.assertTrue(result["alert_eligible"])
        self.assertEqual(result["judgment_status"], JUDGMENT_OBSERVED)
        self.assertIsNone(result["drought_area_ha"])
        self.assertFalse(result["root_zone_claimed"])


class LodgingTests(unittest.TestCase):
    def test_missing_post_image_is_not_no_lodging(self):
        result = assess_lodging(
            WindEventInput(
                wind_date=date(2025, 4, 12), gust_ms=22.4, has_post_image=False
            )
        )
        self.assertEqual(result["card_status"], CARD_INSUFFICIENT_DATA)
        self.assertFalse(result["called_no_lodging"])
        self.assertFalse(result["lodging_confirmed"])
        self.assertIn("不能写成无倒伏", lodging_copy(result)["summary"])

    def test_phenology_not_excluded_stays_unverified(self):
        result = assess_lodging(
            WindEventInput(
                wind_date=date(2024, 8, 26),
                gust_ms=23,
                pre_date=date(2024, 8, 20),
                post_date=date(2024, 8, 29),
                optical_delta=-0.04,
                has_post_image=True,
                phenology_excluded=False,
            )
        )
        self.assertEqual(result["judgment_status"], JUDGMENT_NEEDS_REVIEW)
        self.assertFalse(result["lodging_confirmed"])
        self.assertFalse(result["alert_eligible"])
        self.assertIn("不定性倒伏", lodging_copy(result)["summary"])

    def test_optical_and_radar_with_phenology_excluded_may_alert(self):
        result = assess_lodging(
            WindEventInput(
                wind_date=date(2025, 5, 2),
                gust_ms=22,
                pre_date=date(2025, 4, 28),
                post_date=date(2025, 5, 6),
                optical_delta=-0.12,
                s1_pre_date=date(2025, 4, 27),
                s1_post_date=date(2025, 5, 5),
                s1_same_orbit=True,
                s1_delta_db=-2.5,
                phenology_excluded=True,
                has_post_image=True,
            )
        )
        self.assertTrue(result["lodging_confirmed"])
        self.assertTrue(result["alert_eligible"])
        self.assertEqual(result["judgment_status"], JUDGMENT_OBSERVED)


class CropContextTests(unittest.TestCase):
    def test_smart_plan_is_preferred(self):
        crop = resolve_crop_source(
            season={
                "season_id": "s1",
                "crop_label": "冬小麦",
                "crop_confirmed": False,
                "attribution_source": "optical_constraint",
                "extras": {"crop_judgment": True},
            },
            plans=[{"crop": "冬小麦", "season_id": "s1", "sow_date": "2025-10-12"}],
        )
        self.assertEqual(crop["source"], "smart_plan")
        self.assertIn("不是田间核实品种", crop["note"])

    def test_fingerprint_judgment_is_not_field_verified(self):
        crop = resolve_crop_source(
            season={
                "crop_label": "冬小麦",
                "crop_confirmed": False,
                "attribution_source": "optical_constraint",
                "extras": {"crop_judgment": True},
            }
        )
        self.assertEqual(crop["source"], "rotation_fingerprint")
        self.assertEqual(crop["display_label"], "判断为冬小麦")
        self.assertIn("不是田间核实品种", crop["note"])
        self.assertFalse(crop["crop_confirmed"])

    def test_conflict_is_pending_and_hides_crop_specific_alerts(self):
        crop = resolve_crop_source(
            season={
                "season_id": "conflicting-season",
                "crop_label": "夏玉米",
                "crop_confirmed": False,
                "attribution_source": "optical_constraint",
                "extras": {"crop_judgment": True},
            },
            plans=[
                {
                    "crop": "冬小麦",
                    "season_id": "conflicting-season",
                    "sow_date": "2025-10-12",
                }
            ],
        )
        self.assertTrue(crop["pending"])
        self.assertEqual(crop["display_label"], "作物待确认")
        phenology = build_crop_context(season=None, as_of=date(2026, 4, 1))["phenology"]
        self.assertFalse(phenology["available"])
        self.assertIsNone(phenology["stage_name"])
        self.assertFalse(
            alert_is_relevant(
                RISK_LODGING,
                alert_eligible=True,
                crop_context=crop,
                phenology={"stage_group": "reproductive"},
            )
        )
        self.assertTrue(
            alert_is_relevant(
                RISK_PONDING,
                alert_eligible=True,
                crop_context=crop,
                phenology={},
            )
        )
        self.assertFalse(
            alert_is_relevant(
                RISK_GREENUP,
                alert_eligible=False,
                crop_context=crop,
                phenology={},
            )
        )

    def test_wheat_mapping_stays_pending_review(self):
        bundle = build_crop_context(
            season={
                "crop_label": "冬小麦",
                "crop_confirmed": False,
                "attribution_source": "optical_constraint",
                "extras": {"crop_judgment": True},
            },
            as_of=date(2026, 3, 20),
        )
        self.assertEqual(bundle["phenology"]["mapping_version"], MAPPING_WHEAT_PILOT)
        self.assertEqual(bundle["phenology"]["review_status"], REVIEW_PENDING)
        self.assertIn("尚未农学定稿", bundle["phenology"]["note"])
        self.assertEqual(bundle["phenology"]["stage_name"], "返青期")
        self.assertFalse(
            alert_is_relevant(
                RISK_EMERGENCE_GAP,
                alert_eligible=True,
                crop_context=bundle["crop"],
                phenology=bundle["phenology"],
            )
        )


class SeasonJudgmentTests(unittest.TestCase):
    def test_optical_only_marks_season_boundaries(self):
        result = attribute_seasons(
            [],
            optical_windows=[
                OpticalWindow(
                    date(2024, 11, 17), date(2025, 6, 27), peak=date(2025, 4, 28)
                ),
                OpticalWindow(
                    date(2025, 6, 28), date(2025, 9, 20), peak=date(2025, 8, 10)
                ),
            ],
        )
        labels = [w["crop_label"] for w in result["windows"]]
        self.assertEqual(labels, ["冬小麦", "夏玉米"])
        self.assertFalse(result["crop_confirmed"])
        self.assertTrue(all(not w["crop_confirmed"] for w in result["windows"]))
        self.assertTrue(result["unconfirmed_dual"])
        self.assertTrue(all(w["extras"].get("crop_judgment") for w in result["windows"]))


class BundlePhase2Tests(unittest.TestCase):
    def test_phase2_events_keep_ponding_recovery_on_same_key(self):
        payload = BundleInput(
            land_id="24561",
            as_of=datetime(2023, 8, 20, tzinfo=timezone.utc),
            quality=[
                QualityInput(
                    source_id="2023-08-04",
                    source_type="s2_clear",
                    observed_at=datetime(2023, 8, 4, tzinfo=timezone.utc),
                    available_at=datetime(2023, 8, 4, tzinfo=timezone.utc),
                    valid_fraction=0.9,
                )
            ],
            rain_windows=[RainWindow(date(2023, 7, 29), date(2023, 7, 31), 156)],
            ponding=PondingInput(
                rain_start=date(2023, 7, 29),
                rain_end=date(2023, 7, 31),
                amount_mm=156,
                has_qualified_optical_within_7d=True,
                optical_date=date(2023, 8, 4),
                inundation_confirmed=True,
                inundation_area_ha=1.2,
                receding_observed=True,
                recovery_date=date(2023, 8, 13),
            ),
            input_version="ponding-recovery",
        )
        result = evaluate_bundle(payload)
        ponding_events = [
            e for e in result["events"] if e["risk_type"] == "post_rain_ponding"
        ]
        self.assertEqual(len(ponding_events), 1)
        self.assertEqual(ponding_events[0]["event_key"], "rain:2023-07-29:2023-07-31")
        self.assertTrue(
            ponding_events[0]["revision"]["evidence"]["recovery"]["started"]
        )
        self.assertFalse(
            any(e["risk_type"] == "ponding_recovery" for e in result["events"])
        )

    def test_greenup_and_fingerprint_are_not_business_alerts(self):
        payload = BundleInput(
            land_id="24561",
            as_of=datetime(2026, 4, 1, tzinfo=timezone.utc),
            records=[PlantingRecord("冬小麦", date(2025, 10, 10), None)],
            greenup=GreenupInput(
                midpoint_date=date(2026, 3, 25),
                midpoint_uncertainty_days=4,
                spring_obs_count=3,
            ),
            fingerprint=FingerprintInput(
                comparable_seasons=4,
                core_area_ha=2.13,
                geojson={"type": "Polygon", "coordinates": []},
            ),
            input_version="markers",
        )
        result = evaluate_bundle(payload)
        self.assertIsNotNone(result["layers"]["stable_low_zone"])
        self.assertFalse(result["layers"]["stable_low_zone"]["expanding"])
        for event in result["events"]:
            if event["risk_type"] in {"greenup_offset", "stable_low_zone"}:
                self.assertFalse(event["revision"]["evidence"]["alert_eligible"])
        self.assertIn(
            "不是农学返青日", result["headline"]["greenup_supplement"]["summary"]
        )


class EvidenceCutoffTests(unittest.TestCase):
    def setUp(self):
        self.bundle = BundleInput(
            land_id="24561",
            as_of=datetime(2026, 7, 25, tzinfo=timezone.utc),
            records=[
                PlantingRecord("夏玉米", date(2026, 6, 10), None, season_id="maize")
            ],
        )

    def test_pre_rain_and_late_images_cannot_confirm_ponding(self):
        event = PondingInput(
            rain_start=date(2026, 7, 17),
            rain_end=date(2026, 7, 19),
            optical_date=date(2026, 7, 10),
            mndwi_median=0.45,
            s1_pre_date=date(2026, 7, 9),
            s1_post_date=date(2026, 7, 11),
            s1_pre_vv_db=-9,
            s1_post_vv_db=-15,
            s1_same_orbit=True,
            inundation_confirmed=True,
        )
        for item in (event, replace(event, optical_date=date(2026, 7, 26))):
            result = evaluate_bundle(replace(self.bundle, ponding=item))["ponding"]
            self.assertFalse(result["alert_eligible"])
            self.assertFalse(result["inundation_confirmed"])
            self.assertIsNone(result["date"])
        good = replace(
            event, optical_date=date(2026, 7, 22), s1_post_date=date(2026, 7, 23)
        )
        result = evaluate_bundle(replace(self.bundle, ponding=good))
        revision = next(
            e["revision"] for e in result["events"] if e["risk_type"] == RISK_PONDING
        )
        self.assertTrue(revision["evidence"]["alert_eligible"])
        self.assertEqual(revision["observed_at"], "2026-07-23T00:00:00+08:00")

    def test_wind_alert_requires_post_wind_pair_gust_and_radar_change(self):
        wind = WindEventInput(
            wind_date=date(2026, 7, 18),
            gust_ms=22,
            pre_date=date(2026, 7, 10),
            post_date=date(2026, 7, 20),
            optical_delta=-0.12,
            s1_pre_date=date(2026, 7, 11),
            s1_post_date=date(2026, 7, 23),
            s1_same_orbit=True,
            s1_delta_db=-2.5,
            phenology_excluded=True,
        )
        for changes in (
            {"post_date": date(2026, 7, 10)},
            {"s1_post_date": date(2026, 7, 30)},
            {"s1_delta_db": 0},
            {"gust_ms": 4},
            {"in_season": False},
        ):
            with self.subTest(changes=changes):
                result = evaluate_bundle(
                    replace(self.bundle, wind_events=[replace(wind, **changes)])
                )
                self.assertFalse(result["lodging"]["alert_eligible"])
        result = evaluate_bundle(replace(self.bundle, wind_events=[wind]))
        self.assertTrue(result["lodging"]["alert_eligible"])
        revision = next(
            e["revision"] for e in result["events"] if e["risk_type"] == RISK_LODGING
        )
        self.assertEqual(revision["observed_at"], "2026-07-23T00:00:00+08:00")

    def test_moisture_cutoff_checks_observation_and_availability(self):
        moisture = MoistureInput(
            date(2026, 7, 21), ndmi=0.1, ndmi_residual=-0.09, independent_obs_count=2
        )
        for item in (
            replace(moisture, date=date(2026, 8, 8)),
            replace(moisture, date=date(2026, 6, 1)),
            replace(moisture, available_at=datetime(2026, 7, 26, tzinfo=timezone.utc)),
        ):
            result = evaluate_bundle(replace(self.bundle, moisture=item))
            self.assertIsNone(result["moisture"])
        result = evaluate_bundle(
            replace(self.bundle, moisture=replace(moisture, ndmi_residual=None))
        )
        self.assertEqual(result["moisture"]["card_status"], CARD_INSUFFICIENT_DATA)
        self.assertFalse(result["moisture"]["alert_eligible"])
        result = evaluate_bundle(replace(self.bundle, moisture=moisture))
        primary = next(
            e["revision"] for e in result["events"] if e["risk_type"] == "season_status"
        )
        self.assertEqual(primary["observed_at"], "2026-07-21T00:00:00+08:00")
        self.assertEqual(
            primary["evidence"]["crop_context"]["crop_family"], "summer_maize"
        )
        self.assertEqual(primary["evidence"]["moisture"]["date"], "2026-07-21")

    def test_emergence_requires_observation_within_the_window(self):
        result = evaluate_bundle(
            replace(
                self.bundle,
                emergence=EmergenceInput(
                    sow_date=date(2026, 6, 10),
                    date=date(2026, 7, 20),
                    field_greened=True,
                    field_median=0.4,
                    patch_area_ha=1.0,
                    persistent=True,
                    obs_count=3,
                ),
            )
        )
        self.assertEqual(result["emergence"]["card_status"], CARD_INSUFFICIENT_DATA)
        self.assertFalse(result["emergence"]["alert_eligible"])


class SeasonCropRegressionTests(unittest.TestCase):
    def test_spring_maize_does_not_inherit_summer_map(self):
        result = build_crop_context(
            season={
                "season_id": "spring",
                "crop_label": "春玉米",
                "attribution_source": "record",
            },
            as_of=date(2026, 7, 10),
        )
        self.assertEqual(result["crop"]["crop_family"], "spring_maize")
        self.assertFalse(result["phenology"]["available"])

    def test_next_season_plan_does_not_fill_unknown_crop(self):
        result = build_crop_context(
            season={
                "season_id": "wheat",
                "start_date": "2025-10-10",
                "end_date": "2026-06-05",
            },
            plans=[{"season_id": "next", "crop": "花生", "sow_date": "2026-06-14"}],
            as_of=date(2026, 5, 10),
        )
        self.assertTrue(result["crop"]["pending"])
        self.assertFalse(result["phenology"]["available"])


if __name__ == "__main__":
    unittest.main()
