"""第一期 01/02/04/20 规则：缺测不等于无风险，光学不切开无方案冬小麦。"""

from __future__ import annotations

import unittest
from datetime import date, datetime, timezone
from dataclasses import replace
from types import SimpleNamespace
from unittest.mock import Mock

from app.services.land_risk.constants import (
    CARD_INSUFFICIENT_DATA,
    CARD_NO_NEW_RISK,
    CARD_OBSERVED_ANOMALY,
    CARD_WAITING_INPUT,
    JUDGMENT_CANDIDATE,
    JUDGMENT_OBSERVED,
)
from app.services.land_risk.copy import compose_headline, coverage_copy, season_copy
from app.services.land_risk.evaluate import BundleInput, evaluate_bundle
from app.services.land_risk.growth_lag import assess_growth_lag
from app.services.land_risk.patch_replay import assess_patch_replay
from app.services.land_risk.persist import _retain_last_patch_replay, append_revision
from app.services.land_risk.quality import assess_scene, coverage_status
from app.services.land_risk.seasons import attribute_seasons, current_season
from app.services.land_risk.types import (
    FieldObservation,
    OpticalWindow,
    PlantingRecord,
    QualityInput,
    RainWindow,
)


def obs(
    day: str,
    *,
    median=0.8,
    p10=0.7,
    qualified=True,
    is_decloud=False,
    ref_median=None,
    same_crop=False,
    sample_n=None,
    patch_area=None,
    label=None,
    coverage=0.9,
    source="s2_clear",
):
    d = date.fromisoformat(day)
    return FieldObservation(
        date=d,
        source_id=day,
        source_type=source,
        observed_at=datetime(d.year, d.month, d.day, tzinfo=timezone.utc),
        available_at=datetime(d.year, d.month, d.day, 6, tzinfo=timezone.utc),
        median=median,
        p10=p10,
        valid_fraction=0.9,
        qualified=qualified,
        is_decloud=is_decloud,
        reference_median=ref_median,
        reference_same_crop=same_crop,
        reference_sample_n=sample_n,
        patch_area_ha=patch_area,
        patch_label=label,
        common_coverage_fraction=coverage,
        patch_geojson={
            "type": "Polygon",
            "coordinates": [[[0, 0], [1, 0], [1, 1], [0, 0]]],
        }
        if patch_area
        else None,
    )


class QualityTests(unittest.TestCase):
    def test_decloud_is_not_a_business_alert(self):
        card = assess_scene(
            QualityInput(
                source_id="d1",
                source_type="s2_decloud",
                valid_fraction=0.95,
                is_decloud=True,
            )
        )
        self.assertFalse(card["is_business_alert"])
        self.assertFalse(card["formal_ok"])

    def test_rain_gap_is_insufficient_not_no_risk(self):
        status = coverage_status(
            date(2023, 7, 26),
            date(2023, 8, 26),
            rain_windows=[RainWindow(date(2023, 7, 29), date(2023, 7, 31), 156)],
        )
        self.assertEqual(status["card_status"], CARD_INSUFFICIENT_DATA)
        copy = coverage_copy(status)
        self.assertIn("资料不足", copy["summary"])
        self.assertNotIn("无风险", copy["summary"])
        self.assertNotIn("未发现新风险", copy["summary"])


class GrowthLagTests(unittest.TestCase):
    def test_no_same_crop_baseline_has_no_ranking(self):
        # 2 km 环给出参考中位，但标明不是同作物，不得出排名或对照掉队。
        result = assess_growth_lag(
            [
                obs(
                    "2023-04-07",
                    p10=0.32,
                    ref_median=0.40,
                    same_crop=False,
                    sample_n=12,
                ),
                obs(
                    "2023-05-22",
                    p10=0.35,
                    ref_median=0.42,
                    same_crop=False,
                    sample_n=12,
                ),
            ]
        )
        self.assertFalse(result["ranking"]["available"])
        self.assertEqual(result["ranking"]["reason"], "no_same_crop_baseline")
        self.assertTrue(result["confirmed"])
        self.assertEqual(result["card_status"], CARD_OBSERVED_ANOMALY)

    def test_second_observation_confirms(self):
        first = assess_growth_lag(
            [obs("2023-04-07", p10=0.32, patch_area=2.13, label="南北向偏低条带")]
        )
        self.assertEqual(first["judgment_status"], JUDGMENT_CANDIDATE)
        second = assess_growth_lag(
            [
                obs("2023-04-07", p10=0.32, patch_area=2.13, label="南北向偏低条带"),
                obs("2023-05-22", p10=0.34, patch_area=2.10, label="南北向偏低条带"),
            ]
        )
        self.assertEqual(second["judgment_status"], JUDGMENT_OBSERVED)
        self.assertTrue(second["locatable"])

    def test_confirmation_uses_consecutive_independent_clear_scenes(self):
        a = obs("2025-07-01", p10=0.32)
        b = obs("2025-07-11", p10=0.35)
        normal = obs("2025-07-06")
        fixtures = {
            "same scene": [a, a],
            "different scenes on the same day": [
                a,
                replace(a, source_id="another-tile"),
            ],
            "normal in between": [a, normal, b],
            "missing coverage": [
                replace(a, valid_fraction=None),
                replace(b, valid_fraction=None),
            ],
            "decloud source type": [
                replace(a, source_type="s2_decloud"),
                replace(b, source_type="s2_decloud"),
            ],
        }
        for name, observations in fixtures.items():
            with self.subTest(name=name):
                self.assertFalse(assess_growth_lag(observations)["confirmed"])
        self.assertTrue(assess_growth_lag([a, b])["confirmed"])

    def test_insufficient_observations_are_not_no_risk(self):
        result = assess_growth_lag(
            [obs("2023-07-20", qualified=False, median=None, p10=None)]
        )
        self.assertEqual(result["card_status"], CARD_INSUFFICIENT_DATA)
        self.assertNotEqual(result["card_status"], CARD_NO_NEW_RISK)


class PatchReplayTests(unittest.TestCase):
    def test_stable_strip_is_not_expanding(self):
        a = obs("2023-04-07", p10=0.32, patch_area=2.13, label="南北向偏低条带")
        b = obs("2023-05-22", p10=0.34, patch_area=2.10, label="南北向偏低条带")
        result = assess_patch_replay(a, b, iou=0.78, common_coverage_fraction=0.9)
        self.assertTrue(result["replay_ok"])
        self.assertTrue(result["stable"])
        self.assertFalse(result["expanding"])
        self.assertFalse(result["cause_stated"])

    def test_low_coverage_does_not_invent_expansion(self):
        a = obs("2023-04-07", patch_area=2.13, label="条带")
        b = obs("2023-05-22", patch_area=3.5, label="条带")
        result = assess_patch_replay(a, b, iou=0.8, common_coverage_fraction=0.2)
        self.assertFalse(result["replay_ok"])
        self.assertFalse(result["expanding"])
        self.assertEqual(result["card_status"], CARD_INSUFFICIENT_DATA)
        self.assertEqual(result["reason"], "insufficient_common_coverage")


class PatchPublicationTests(unittest.TestCase):
    def test_basic_recompute_retains_one_published_pair_and_its_dates(self):
        structured = [
            obs("2025-07-01", p10=0.32, patch_area=2.1),
            obs("2025-07-06", p10=0.32, patch_area=2.1),
        ]
        first = evaluate_bundle(
            BundleInput(
                "A",
                datetime(2025, 7, 7, tzinfo=timezone.utc),
                observations=structured,
                patch_iou=0.8,
                common_coverage_fraction=0.9,
            )
        )
        old = next(
            e["revision"]
            for e in first["events"]
            if e["risk_type"] == "patch_expansion"
        )
        self.assertTrue(old["evidence"]["patch_replay"]["replay_ok"])

        ordinary = evaluate_bundle(
            BundleInput(
                "A",
                datetime(2025, 7, 10, tzinfo=timezone.utc),
                observations=[obs("2025-07-01", p10=0.32), obs("2025-07-06", p10=0.32)],
            )
        )
        session = Mock()
        session.scalar.return_value = SimpleNamespace(
            evidence=old["evidence"],
            algorithm_version=old["algorithm_version"],
            as_of=datetime.fromisoformat(old["as_of"]),
            observed_at=datetime.fromisoformat(old["observed_at"]),
            judgment_status=old["judgment_status"],
        )
        _retain_last_patch_replay(session, ordinary)

        replay = ordinary["patch_replay"]
        self.assertTrue(replay["awaiting_update"])
        self.assertEqual(replay["pending_reason"], "need_two_dates")
        self.assertEqual(replay["later_date"], "2025-07-06")
        self.assertEqual(replay["later_geojson"], structured[1].patch_geojson)
        self.assertNotIn("awaiting_update", old["evidence"]["patch_replay"])
        headline = ordinary["headline"]
        self.assertEqual(headline["action_kind"], "compare_patches")
        self.assertIn("等待新的合格对照影像", headline["summary"])
        revision = next(
            e["revision"]
            for e in ordinary["events"]
            if e["risk_type"] == "patch_expansion"
        )
        self.assertEqual(revision["judgment_status"], JUDGMENT_OBSERVED)
        self.assertEqual(revision["card_status"], CARD_WAITING_INPUT)


class SeasonTests(unittest.TestCase):
    def test_records_keep_winter_wheat_as_one_season(self):
        result = attribute_seasons(
            [
                PlantingRecord(
                    crop="冬小麦",
                    sow_date=date(2024, 11, 17),
                    harvest_date=date(2025, 6, 27),
                    season_id="rec-ww-2024",
                )
            ],
            optical_windows=[
                OpticalWindow(
                    date(2024, 11, 17), date(2025, 1, 20), peak=date(2024, 12, 10)
                ),
                OpticalWindow(
                    date(2025, 2, 10), date(2025, 6, 27), peak=date(2025, 4, 28)
                ),
            ],
        )
        self.assertEqual(len(result["windows"]), 1)
        self.assertTrue(result["crop_confirmed"])
        self.assertEqual(result["windows"][0]["season_id"], "rec-ww-2024")
        self.assertEqual(result["attribution_source"], "record")

    def test_optical_does_not_split_unplanned_winter_wheat(self):
        result = attribute_seasons(
            [],
            optical_windows=[
                OpticalWindow(
                    date(2024, 11, 17), date(2025, 1, 15), peak=date(2024, 12, 10)
                ),
                OpticalWindow(
                    date(2025, 2, 20), date(2025, 6, 27), peak=date(2025, 4, 28)
                ),
            ],
        )
        self.assertEqual(len(result["windows"]), 1)
        self.assertFalse(result["crop_confirmed"])
        self.assertFalse(result["windows"][0]["crop_confirmed"])
        self.assertEqual(result["windows"][0]["start_date"], "2024-11-17")
        self.assertEqual(result["windows"][0]["end_date"], "2025-06-27")
        self.assertEqual(result["windows"][0]["crop_label"], "小麦")

    def test_wheat_record_preserves_maize_plan_during_turnover(self):
        wheat = PlantingRecord(
            "冬小麦", date(2024, 10, 12), date(2025, 6, 10), season_id="wheat"
        )
        maize = PlantingRecord(
            "夏玉米",
            date(2025, 6, 20),
            date(2025, 9, 30),
            source="plan",
            season_id="maize",
        )
        result = attribute_seasons([wheat], [wheat, maize])
        self.assertEqual(
            [w["season_id"] for w in result["windows"]], ["wheat", "maize"]
        )
        self.assertEqual(result["windows"][1]["attribution_source"], "plan")
        self.assertIsNone(current_season(result, date(2025, 6, 15)))
        self.assertEqual(current_season(result, date(2025, 7, 1))["season_id"], "maize")

    def test_two_windows_without_records_stay_unconfirmed(self):
        result = attribute_seasons(
            [],
            optical_windows=[
                OpticalWindow(
                    date(2025, 6, 27), date(2025, 9, 13), peak=date(2025, 8, 1)
                ),
                OpticalWindow(
                    date(2025, 11, 12), date(2026, 1, 10), peak=date(2025, 12, 1)
                ),
            ],
        )
        self.assertGreaterEqual(len(result["windows"]), 2)
        self.assertTrue(result["unconfirmed_dual"])
        self.assertTrue(result["freeze_stage_compare"])
        self.assertFalse(result["crop_confirmed"])
        self.assertEqual(
            [w["crop_label"] for w in result["windows"]],
            ["夏玉米", "冬小麦"],
        )


    def test_short_dormancy_gap_stays_one_wheat_season_and_keeps_summer_separate(self):
        result = attribute_seasons(
            [],
            optical_windows=[
                OpticalWindow(
                    date(2025, 11, 22), date(2026, 1, 11), peak=date(2025, 12, 7)
                ),
                OpticalWindow(
                    date(2026, 1, 21), date(2026, 5, 11), peak=date(2026, 4, 3)
                ),
                OpticalWindow(
                    date(2026, 7, 15), date(2026, 10, 3), peak=date(2026, 9, 10)
                ),
            ],
        )
        self.assertEqual(
            [(w["start_date"], w["end_date"], w["crop_label"]) for w in result["windows"]],
            [
                ("2025-11-22", "2026-05-11", "冬小麦"),
                ("2026-07-15", "2026-10-03", "夏玉米"),
            ],
        )
        self.assertFalse(result["crop_confirmed"])
        copy = season_copy(result, result["windows"][0])
        self.assertIn("判断为冬小麦", copy["summary"])
        self.assertIn("不是田间核实品种", copy["summary"])
        self.assertNotIn("作物待确认", copy["summary"])

    def test_single_season_uses_calendar_wheat_or_maize(self):
        winter = attribute_seasons(
            [],
            optical_windows=[
                OpticalWindow(
                    date(2024, 11, 2), date(2025, 5, 26), peak=date(2025, 4, 21)
                )
            ],
        )
        self.assertEqual([w["crop_label"] for w in winter["windows"]], ["小麦"])
        summer = attribute_seasons(
            [],
            optical_windows=[
                OpticalWindow(
                    date(2022, 6, 11), date(2022, 9, 4), peak=date(2022, 8, 5)
                )
            ],
        )
        self.assertEqual([w["crop_label"] for w in summer["windows"]], ["玉米"])

    def test_plan_crop_is_not_replaced_by_fallback(self):
        result = attribute_seasons(
            [],
            [PlantingRecord("棉花", date(2025, 4, 1), date(2025, 9, 1), source="plan")],
            optical_windows=[
                OpticalWindow(
                    date(2025, 4, 10), date(2025, 9, 5), peak=date(2025, 7, 1)
                )
            ],
        )
        self.assertEqual(result["windows"][0]["crop_label"], "棉花")
        self.assertEqual(result["attribution_source"], "plan")
        self.assertFalse(result["windows"][0]["extras"].get("crop_judgment"))


class RevisionAuditTests(unittest.TestCase):
    def test_late_image_appends_and_does_not_rewrite_published(self):
        first = {
            "id": "r1",
            "revision_no": 1,
            "input_version": "scene-a",
            "algorithm_version": "land-risk-phase1-v1",
            "card_status": CARD_WAITING_INPUT,
            "summary_text": "正在等待更新",
            "published_at": "2023-07-26T00:00:00+00:00",
            "as_of": "2023-07-26T00:00:00+00:00",
        }
        incoming = {
            "input_version": "scene-late",
            "algorithm_version": "land-risk-phase1-v1",
            "card_status": CARD_INSUFFICIENT_DATA,
            "summary_text": "雨后资料不足，正在等待更新",
            "published_at": "2023-08-28T00:00:00+00:00",
            "as_of": "2023-08-28T00:00:00+00:00",
        }
        new_row, all_rows = append_revision([first], incoming)
        self.assertIsNotNone(new_row)
        self.assertEqual(new_row["revision_no"], 2)
        self.assertEqual(all_rows[0]["published_at"], first["published_at"])
        self.assertEqual(all_rows[0]["as_of"], first["as_of"])
        self.assertEqual(all_rows[0]["summary_text"], "正在等待更新")

    def test_late_geometry_with_same_summary_appends_revision(self):
        first = {
            "revision_no": 1,
            "as_of": "2025-07-12T08:00:00+00:00",
            "input_version": "v1",
            "summary_text": "长势持续偏低",
            "card_status": CARD_OBSERVED_ANOMALY,
            "evidence": {"patch": "west"},
        }
        incoming = {**first, "evidence": {"patch": "east"}}
        new, revisions = append_revision([first], incoming)
        self.assertEqual(new["revision_no"], 2)
        self.assertEqual(revisions[0]["evidence"], {"patch": "west"})

    def test_identical_input_is_idempotent(self):
        row = {
            "revision_no": 1,
            "input_version": "v1",
            "algorithm_version": "land-risk-phase1-v1",
            "card_status": CARD_NO_NEW_RISK,
            "summary_text": "当前未发现新的长势掉队",
        }
        new_row, all_rows = append_revision([row], dict(row))
        self.assertIsNone(new_row)
        self.assertEqual(len(all_rows), 1)


class BundleHeadlineTests(unittest.TestCase):
    def test_bundle_does_not_call_missing_data_no_risk(self):
        payload = BundleInput(
            land_id="24561",
            as_of=datetime(2023, 8, 26, tzinfo=timezone.utc),
            observations=[obs("2023-07-26", qualified=True, p10=0.55, median=0.60)],
            quality=[
                QualityInput(
                    source_id="2023-07-26",
                    source_type="s2_clear",
                    observed_at=datetime(2023, 7, 26, tzinfo=timezone.utc),
                    available_at=datetime(2023, 7, 26, tzinfo=timezone.utc),
                    valid_fraction=0.9,
                )
            ],
            rain_windows=[RainWindow(date(2023, 7, 29), date(2023, 7, 31), 156)],
            input_version="rain-gap",
        )
        result = evaluate_bundle(payload)
        self.assertEqual(result["headline"]["card_status"], CARD_INSUFFICIENT_DATA)
        self.assertNotEqual(result["headline"]["card_status"], CARD_NO_NEW_RISK)
        self.assertIn("资料不足", result["headline"]["summary"])
        self.assertNotIn("无风险", result["headline"]["summary"])

    def test_season_and_cutoff_reject_previous_future_and_late_observations(self):
        wheat = PlantingRecord(
            "冬小麦", date(2024, 10, 1), date(2025, 6, 10), season_id="wheat"
        )
        maize = PlantingRecord(
            "夏玉米", date(2025, 6, 20), date(2025, 9, 28), season_id="maize"
        )
        clear = obs("2025-07-11", p10=0.32)
        late = replace(
            obs("2025-07-15", p10=0.32),
            available_at=datetime(2025, 7, 24, tzinfo=timezone.utc),
        )
        as_of = datetime(2025, 7, 20, tzinfo=timezone.utc)
        result = evaluate_bundle(
            BundleInput(
                "land",
                as_of,
                observations=[
                    clear,
                    late,
                    obs("2025-05-07", p10=0.32),
                    obs("2025-07-22", p10=0.32),
                ],
                records=[wheat],
                plans=[maize],
            )
        )
        self.assertEqual(result["season_id"], "maize")
        self.assertEqual(
            [f["date"] for f in result["growth_lag"]["flags"]], ["2025-07-11"]
        )
        self.assertFalse(result["growth_lag"]["confirmed"])
        self.assertEqual(result["coverage"]["gap_days"], 9)
        self.assertEqual(
            result["events"][0]["revision"]["observed_at"],
            clear.observed_at.isoformat(),
        )
        self.assertEqual(
            result["events"][-1]["revision"]["evidence"]["headline"], result["headline"]
        )

    def test_failed_or_late_scene_quality_blocks_confirmation(self):
        a, b = obs("2025-07-10", p10=0.32), obs("2025-07-11", p10=0.35)
        cutoff = datetime(2025, 7, 12, tzinfo=timezone.utc)
        quality = QualityInput(
            a.source_id,
            a.source_type,
            observed_at=a.observed_at,
            available_at=cutoff,
            valid_fraction=0.2,
        )
        for item in (
            quality,
            replace(quality, available_at=datetime(2025, 7, 13, tzinfo=timezone.utc)),
        ):
            result = evaluate_bundle(
                BundleInput("land", cutoff, observations=[a, b], quality=[item])
            )
            self.assertEqual(result["growth_lag"]["usable_count"], 1)
            self.assertFalse(result["growth_lag"]["confirmed"])

    def test_compose_headline_never_says_wuxianfeng_for_gaps(self):
        coverage = coverage_status(None, date(2026, 11, 29))
        headline = compose_headline(
            coverage=coverage, lag=None, replay=None, season=None
        )
        self.assertEqual(headline["card_status"], CARD_WAITING_INPUT)
        self.assertNotIn("无风险", headline["summary"])


if __name__ == "__main__":
    unittest.main()
