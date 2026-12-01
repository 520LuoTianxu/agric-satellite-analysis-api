"""User-triggered weather backfill must forward the schedule-filter bypass."""

from __future__ import annotations

import sys
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch

from agric_satellite_analysis_common.mq_schemas import TaskMessage

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))

from app import handler as handler_mod  # noqa: E402


class WeatherBypassExtrasTests(unittest.TestCase):
    def test_bypass_flag_is_forwarded_to_celery(self) -> None:
        with patch.object(
            handler_mod,
            "_send_task",
            return_value=SimpleNamespace(id="celery-1"),
        ) as send:
            info = handler_mod._dispatch_weather_backfill(
                TaskMessage(
                    task_id="t-weather",
                    type="weather_backfill",
                    land_id="33118",
                    extras={
                        "date_from": "2024-03-01",
                        "date_to": "2024-04-01",
                        "bypass_schedule_land_filter": True,
                    },
                ),
                "33118",
            )
        kwargs = send.call_args.kwargs["kwargs"]
        self.assertEqual(kwargs["date_from"], "2024-03-01")
        self.assertEqual(kwargs["date_to"], "2024-04-01")
        self.assertTrue(kwargs["bypass_schedule_land_filter"])
        self.assertEqual(info["date_from"], "2024-03-01")

    def test_scheduled_weather_does_not_bypass_by_default(self) -> None:
        with patch.object(
            handler_mod,
            "_send_task",
            return_value=SimpleNamespace(id="celery-2"),
        ) as send:
            handler_mod._dispatch_weather_backfill(
                TaskMessage(
                    task_id="t-weather",
                    type="weather_backfill",
                    land_id="33118",
                    extras={"date_from": "2024-03-01", "date_to": "2024-04-01"},
                ),
                "33118",
            )
        kwargs = send.call_args.kwargs["kwargs"]
        self.assertNotIn("bypass_schedule_land_filter", kwargs)

    def test_claimed_bootstrap_weather_carries_internal_job_id(self):
        with patch.object(
            handler_mod, "_send_task", return_value=SimpleNamespace(id="celery-3")
        ) as send:
            handler_mod._dispatch_weather_backfill(
                TaskMessage(
                    task_id="work-task",
                    type="weather_backfill",
                    land_id="33118",
                    extras={
                        "bootstrap_weather_job": True,
                        "job_id": "bootstrap-job",
                        "date_from": "2024-03-01",
                        "date_to": "2024-03-01",
                    },
                ),
                "33118",
            )
        kwargs = send.call_args.kwargs["kwargs"]
        self.assertEqual(kwargs["job_id"], "bootstrap-job")
        self.assertNotIn("mq_task_id", kwargs)


if __name__ == "__main__":
    unittest.main()
