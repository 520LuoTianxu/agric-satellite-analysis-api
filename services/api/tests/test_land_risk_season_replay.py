"""按季回放：季末 as_of、进行中的季不用未来季末、按季去重。"""

from __future__ import annotations

import unittest
from datetime import date, datetime, time, timedelta, timezone
from types import SimpleNamespace
from unittest.mock import MagicMock, patch
from zoneinfo import ZoneInfo

from app.services.land_risk.constants import CARD_WAITING_INPUT
from app.services.land_risk.copy import card_status_label
from app.services.land_risk.evaluate import BundleInput, evaluate_bundle
from app.services.land_risk.reads import _pick_primary
from app.services.land_risk.season_replay import (
    ReplayTarget,
    SEASON_WINDOW_PREFIX,
    list_replay_targets,
    replay_seasons_from_stored,
    season_stamp_signature,
    targets_needing_eval,
)
from app.services.land_risk.types import FieldObservation
from app.services.land_risk.worker import (
    SHANGHAI,
    _manual_job_window,
    schedule_manual_risk_window,
)


def _window(season_id: str, start: str, end: str | None) -> dict:
    item = {"season_id": season_id, "start_date": start, "end_date": end}
    return item


class ListReplayTargetTests(unittest.TestCase):
    def test_ended_seasons_use_end_date_as_as_of_and_keep_gap_section(self):
        windows = [
            _window("optical:2023-02-16", "2023-02-16", "2023-06-01"),
            _window("optical:2023-07-06", "2023-07-06", "2023-09-14"),
            _window("optical:2023-11-08", "2023-11-08", "2024-05-26"),
            _window("optical:2024-11-02", "2024-11-02", "2025-05-26"),
            _window("optical:2025-07-05", "2025-07-05", "2025-10-13"),
            _window("optical:2025-11-22", "2025-11-22", "2026-05-11"),
        ]
        today = date(2026, 12, 1)
        targets = list_replay_targets(windows, today)
        ended = [item for item in targets if item.kind == "ended"]
        self.assertEqual(
            [(item.season_id, item.as_of_date) for item in ended],
            [
                ("optical:2023-02-16", date(2023, 6, 1)),
                ("optical:2023-07-06", date(2023, 9, 14)),
                ("optical:2023-11-08", date(2024, 5, 26)),
                ("optical:2024-11-02", date(2025, 5, 26)),
                ("optical:2025-07-05", date(2025, 10, 13)),
                ("optical:2025-11-22", date(2026, 5, 11)),
            ],
        )
        gap = [item for item in targets if item.kind == "gap"]
        self.assertEqual(len(gap), 1)
        self.assertEqual(gap[0].season_id, "unknown")
        self.assertEqual(gap[0].as_of_date, today)
        self.assertEqual(gap[0].start, date(2026, 5, 12))
        self.assertFalse(any(item.kind == "current" for item in targets))

    def test_in_progress_season_uses_today_not_future_end(self):
        windows = [
            _window("optical:2025-11-22", "2025-11-22", "2026-05-11"),
            _window("optical:2026-10-01", "2026-10-01", "2027-05-15"),
        ]
        today = date(2026, 12, 1)
        targets = list_replay_targets(windows, today)
        current = next(item for item in targets if item.kind == "current")
        self.assertEqual(current.season_id, "optical:2026-10-01")
        self.assertEqual(current.as_of_date, today)
        self.assertNotEqual(current.as_of_date, date(2027, 5, 15))
        self.assertFalse(any(item.kind == "gap" for item in targets))
        ended = [item for item in targets if item.kind == "ended"]
        self.assertEqual(ended[0].as_of_date, date(2026, 5, 11))

    def test_open_ended_in_progress_uses_today(self):
        windows = [_window("optical:2026-10-01", "2026-10-01", None)]
        today = date(2026, 12, 1)
        targets = list_replay_targets(windows, today)
        self.assertEqual(len(targets), 1)
        self.assertEqual(targets[0].kind, "current")
        self.assertEqual(targets[0].as_of_date, today)

    def test_season_ending_today_is_ended_without_gap(self):
        windows = [_window("optical:2026-03-01", "2026-03-01", "2026-12-01")]
        targets = list_replay_targets(windows, date(2026, 12, 1))
        self.assertEqual([item.kind for item in targets], ["ended"])
        self.assertEqual(targets[0].as_of_date, date(2026, 12, 1))


class ReplaySkipTests(unittest.TestCase):
    def test_current_section_published_does_not_skip_unpublished_history(self):
        targets = [
            ReplayTarget(
                "optical:2023-02-16",
                date(2023, 2, 16),
                date(2023, 6, 1),
                date(2023, 6, 1),
                "ended",
            ),
            ReplayTarget(
                "unknown",
                date(2026, 5, 12),
                date(2026, 12, 1),
                date(2026, 12, 1),
                "gap",
            ),
        ]
        stamps = {
            (item.season_id, item.start, item.as_of_date): f"hash-{item.season_id}"
            for item in targets
        }
        published = {
            season_stamp_signature(
                "unknown", date(2026, 5, 12), date(2026, 12, 1), "hash-unknown"
            )
        }
        needed = targets_needing_eval(targets, stamps, published, {"unknown"})
        self.assertEqual([item.season_id for item in needed], ["optical:2023-02-16"])

    def test_same_hash_published_season_is_skipped(self):
        target = ReplayTarget(
            "optical:2023-02-16",
            date(2023, 2, 16),
            date(2023, 6, 1),
            date(2023, 6, 1),
            "ended",
        )
        stamp = "same-hash"
        published = {
            season_stamp_signature(
                target.season_id, target.start, target.as_of_date, stamp
            )
        }
        needed = targets_needing_eval(
            [target],
            {(target.season_id, target.start, target.as_of_date): stamp},
            published,
            {target.season_id},
        )
        self.assertEqual(needed, [])

    def test_changed_hash_reruns_season(self):
        target = ReplayTarget(
            "optical:2023-02-16",
            date(2023, 2, 16),
            date(2023, 6, 1),
            date(2023, 6, 1),
            "ended",
        )
        published = {
            season_stamp_signature(
                target.season_id, target.start, target.as_of_date, "old"
            )
        }
        needed = targets_needing_eval(
            [target],
            {(target.season_id, target.start, target.as_of_date): "new"},
            published,
            {target.season_id},
        )
        self.assertEqual(needed, [target])

    def test_stamp_without_published_events_still_needs_eval(self):
        target = ReplayTarget(
            "optical:2023-02-16",
            date(2023, 2, 16),
            date(2023, 6, 1),
            date(2023, 6, 1),
            "ended",
        )
        stamp = "same-hash"
        published = {
            season_stamp_signature(
                target.season_id, target.start, target.as_of_date, stamp
            )
        }
        needed = targets_needing_eval(
            [target],
            {(target.season_id, target.start, target.as_of_date): stamp},
            published,
            set(),
        )
        self.assertEqual(needed, [target])


class ScheduleWindowTests(unittest.TestCase):
    def test_new_prefix_and_legacy_window_signatures_parse(self):
        self.assertEqual(
            _manual_job_window(f"{SEASON_WINDOW_PREFIX}2021-12-01:2026-12-01"),
            (date(2021, 12, 1), date(2026, 12, 1)),
        )
        self.assertEqual(
            _manual_job_window("stored-products-window:2021-12-01:2026-12-01:abc"),
            (date(2021, 12, 1), date(2026, 12, 1)),
        )
        self.assertIsNone(_manual_job_window("stored-products"))

    def test_completed_current_section_still_queues_missing_history(self):
        session = MagicMock()
        existing = SimpleNamespace(
            id="job-1",
            status="completed",
            available_at=None,
            completed_at=datetime(2026, 12, 1, tzinfo=timezone.utc),
            attempts=1,
            last_error=None,
            updated_at=None,
        )
        session.scalar.return_value = existing
        with patch(
            "app.services.land_risk.season_replay.seasons_need_replay",
            return_value=True,
        ):
            job_id, reason = schedule_manual_risk_window(
                session, "33118", date(2021, 12, 1), date(2026, 12, 1)
            )
        self.assertEqual(job_id, "job-1")
        self.assertIsNone(reason)
        self.assertEqual(existing.status, "pending")
        self.assertIsNone(existing.completed_at)

    def test_completed_when_all_seasons_published_is_skipped(self):
        session = MagicMock()
        existing = SimpleNamespace(id="job-2", status="completed")
        session.scalar.return_value = existing
        with patch(
            "app.services.land_risk.season_replay.seasons_need_replay",
            return_value=False,
        ):
            job_id, reason = schedule_manual_risk_window(
                session, "33118", date(2021, 12, 1), date(2026, 12, 1)
            )
        self.assertEqual(job_id, "job-2")
        self.assertEqual(reason, "risk_already_evaluated")


# 测试数据采用 33118 经越冬合并后的光学季，只放在用例里，不写进业务代码。
_ENDED_OPTICAL = [
    ("optical:2023-02-16", "2023-02-16", "2023-06-01"),
    ("optical:2023-07-06", "2023-07-06", "2023-09-14"),
    ("optical:2023-11-08", "2023-11-08", "2024-05-26"),
    ("optical:2024-11-02", "2024-11-02", "2025-05-26"),
    ("optical:2025-07-05", "2025-07-05", "2025-10-13"),
    ("optical:2025-11-22", "2025-11-22", "2026-05-11"),
]


def _window_docs(rows=None):
    rows = rows or _ENDED_OPTICAL
    return [
        {"season_id": season_id, "start_date": start, "end_date": end}
        for season_id, start, end in rows
    ]


def _obs(day: date, median: float = 0.55) -> FieldObservation:
    return FieldObservation(
        date=day,
        source_id=day.isoformat(),
        source_type="s2_clear",
        observed_at=datetime(day.year, day.month, day.day, 3, tzinfo=SHANGHAI),
        available_at=datetime(day.year, day.month, day.day, 6, tzinfo=SHANGHAI),
        median=median,
        p10=max(median - 0.08, 0.05),
        valid_fraction=0.9,
        qualified=True,
    )


def _obs_in(start: date, end: date) -> list[FieldObservation]:
    span = max((end - start).days, 1)
    days = [start + timedelta(days=int(span * step)) for step in (0.25, 0.5, 0.75)]
    medians = (0.35, 0.62, 0.48)
    return [_obs(day, median) for day, median in zip(days, medians)]


def _slice_bundle(land_id: str, start: date, end: date, now: datetime) -> BundleInput:
    """模拟 load_stored_bundle 按单季切片再推断：窗内有观测，但光学季窗为空。"""
    as_of = min(now, datetime.combine(end, time.max, SHANGHAI))
    return BundleInput(
        land_id,
        as_of,
        observations=_obs_in(start, end),
        observation_start=start,
        availability_cutoff=now,
        optical_windows=[],
    )


def _flatten_events(result: dict) -> list[dict]:
    docs = []
    for event in result.get("events") or []:
        revision = event.get("revision") or {}
        docs.append(
            {
                "risk_id": event.get("id"),
                "season_id": event.get("season_id"),
                "risk_type": event.get("risk_type"),
                "card_status": revision.get("card_status"),
                "summary": revision.get("summary_text"),
                "evidence": revision.get("evidence") or {},
            }
        )
    return docs


def _read_summary(results: list[dict], season_id: str) -> dict:
    """对齐 GET risk-summary?season_id= 的空结果文案。"""
    docs = [
        item
        for result in results
        for item in _flatten_events(result)
        if item.get("season_id") == season_id
    ]
    primary = _pick_primary(docs)
    status = (primary or {}).get("card_status") or CARD_WAITING_INPUT
    return {
        "n_events": len(docs),
        "summary": (primary or {}).get("summary") or "还没有已发布的本季风险结果",
        "card_status": status,
        "card_status_label": card_status_label(status),
    }


def _run_replay(
    windows: list[dict],
    today: date,
    *,
    published_signatures=None,
    seasons_with_events=None,
):
    now = datetime(today.year, today.month, today.day, 16, 28, 27, tzinfo=SHANGHAI)
    land = SimpleNamespace(land_id="33118", deleted_at=None)
    captured: list[dict] = []
    evaluate_calls: list[BundleInput] = []

    def fake_load(_session, _land, as_of, *, window=None):
        start, end = window
        return _slice_bundle(_land.land_id, start, end, as_of)

    def fake_persist(_session, result):
        captured.append(result)
        return {"status": "published", "events": result.get("events") or []}

    def fake_evaluate(bundle):
        evaluate_calls.append(bundle)
        return evaluate_bundle(bundle)

    already = set(published_signatures or [])
    ready = set(seasons_with_events or [])

    def already_ready(_session, _land_id, season_id, signature):
        return signature in already and season_id in ready

    with (
        patch(
            "app.services.land_risk.season_replay.infer_replay_windows",
            return_value=windows,
        ),
        patch(
            "app.services.land_risk.worker.load_stored_bundle",
            side_effect=fake_load,
        ),
        patch(
            "app.services.land_risk.season_replay.persist_bundle",
            side_effect=fake_persist,
        ),
        patch(
            "app.services.land_risk.season_replay.evaluate_bundle",
            side_effect=fake_evaluate,
        ),
        patch(
            "app.services.land_risk.season_replay.product_stamp",
            return_value="stamp",
        ),
        patch(
            "app.services.land_risk.season_replay.target_already_published",
            side_effect=already_ready,
        ),
        patch("app.services.land_risk.season_replay.register_season_stamp"),
    ):
        report = replay_seasons_from_stored(
            MagicMock(),
            land,
            now.astimezone(timezone.utc),
            window=(date(2021, 12, 1), today),
        )
    return report, captured, evaluate_calls


class ReplayPublishSeasonIdTests(unittest.TestCase):
    def test_ended_optical_seasons_are_readable_after_gap_evaluate(self):
        """复现生产：今天已过最后一季，回放算了但历史季读路仍是等待输入。"""
        today = date(2026, 12, 1)
        report, captured, _calls = _run_replay(_window_docs(), today)
        ended_ids = [item[0] for item in _ENDED_OPTICAL]
        published_ids = [item["season_id"] for item in report["published"]]
        self.assertEqual(set(published_ids) & set(ended_ids), set(ended_ids))
        self.assertIn("unknown", published_ids)

        unknown_reads = _read_summary(captured, "unknown")
        self.assertGreater(unknown_reads["n_events"], 0)

        for season_id, start, end in _ENDED_OPTICAL:
            with self.subTest(season_id=season_id):
                result = next(
                    item
                    for item in captured
                    if item.get("season_id") == season_id
                )
                as_of = datetime.fromisoformat(result["as_of"]).astimezone(SHANGHAI).date()
                self.assertEqual(as_of, date.fromisoformat(end))
                windows = (result.get("attribution") or {}).get("windows") or []
                self.assertTrue(
                    any(item.get("season_id") == season_id for item in windows),
                    f"{season_id} 未进入 attribution，季快照无法落库",
                )
                read = _read_summary(captured, season_id)
                self.assertGreater(read["n_events"], 0)
                # 无已发布事件时读路才是这句；算法本身给出的「等待输入」是已发布结论。
                self.assertNotEqual(read["summary"], "还没有已发布的本季风险结果")

        gap = next(item for item in captured if item.get("season_id") == "unknown")
        gap_as_of = datetime.fromisoformat(gap["as_of"]).astimezone(SHANGHAI).date()
        self.assertEqual(gap_as_of, today)
        gap_ids = {
            item.get("season_id")
            for item in (gap.get("attribution") or {}).get("windows") or []
        }
        self.assertTrue(set(ended_ids).issubset(gap_ids))

    def test_in_progress_season_uses_today_and_keeps_optical_id(self):
        windows = _window_docs(
            [
                ("optical:2025-11-22", "2025-11-22", "2026-05-11"),
                ("optical:2026-10-01", "2026-10-01", "2027-05-15"),
            ]
        )
        today = date(2026, 12, 1)
        report, captured, calls = _run_replay(windows, today)
        current = next(
            item for item in captured if item.get("season_id") == "optical:2026-10-01"
        )
        as_of = datetime.fromisoformat(current["as_of"]).astimezone(SHANGHAI).date()
        self.assertEqual(as_of, today)
        self.assertNotEqual(as_of, date(2027, 5, 15))
        self.assertFalse(any(item.kind == "gap" for item in list_replay_targets(windows, today)))
        for bundle in calls:
            self.assertLessEqual(
                bundle.as_of.astimezone(SHANGHAI).date(),
                today,
            )
        read = _read_summary(captured, "optical:2026-10-01")
        self.assertGreater(read["n_events"], 0)
        self.assertNotEqual(read["summary"], "还没有已发布的本季风险结果")
        ended = next(
            item for item in captured if item.get("season_id") == "optical:2025-11-22"
        )
        self.assertEqual(
            datetime.fromisoformat(ended["as_of"]).astimezone(SHANGHAI).date(),
            date(2026, 5, 11),
        )

    def test_same_hash_published_season_is_not_reevaluated(self):
        today = date(2026, 12, 1)
        skip = season_stamp_signature(
            "optical:2023-02-16",
            date(2023, 2, 16),
            date(2023, 6, 1),
            "stamp",
        )
        report, captured, calls = _run_replay(
            _window_docs(),
            today,
            published_signatures={skip},
            seasons_with_events={"optical:2023-02-16"},
        )
        self.assertIn("optical:2023-02-16", report["skipped"])
        self.assertFalse(
            any(item.get("season_id") == "optical:2023-02-16" for item in captured)
        )
        self.assertFalse(
            any(getattr(bundle, "season_id", None) == "optical:2023-02-16" for bundle in calls)
        )
        self.assertTrue(
            any(item.get("season_id") == "optical:2023-07-06" for item in captured)
        )


if __name__ == "__main__":
    unittest.main()
