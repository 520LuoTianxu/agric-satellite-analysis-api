"""按季回放：季末 as_of、进行中的季不用未来季末、按季去重。"""

from __future__ import annotations

import unittest
from datetime import date, datetime, timezone
from types import SimpleNamespace
from unittest.mock import MagicMock, patch

from app.services.land_risk.season_replay import (
    ReplayTarget,
    SEASON_WINDOW_PREFIX,
    list_replay_targets,
    season_stamp_signature,
    targets_needing_eval,
)
from app.services.land_risk.worker import (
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
        needed = targets_needing_eval(targets, stamps, published)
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


if __name__ == "__main__":
    unittest.main()
