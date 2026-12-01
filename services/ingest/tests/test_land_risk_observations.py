from __future__ import annotations

import unittest

from app.land_risk.observations import attach_risk_observations, build_risk_observations


class ObservationHookTests(unittest.TestCase):
    def test_disabled_hook_does_not_change_extras(self):
        extras = {"land_id": "24561", "greenup": {"midpoint_date": "2026-03-25"}}
        out = attach_risk_observations(extras, enabled=False)
        self.assertNotIn("risk_observations", out)
        self.assertEqual(out["land_id"], "24561")

    def test_enabled_hook_forwards_known_fields_and_marks_incomplete(self):
        extras = {
            "land_id": "24561",
            "greenup": {"midpoint_date": "2026-03-25", "spring_obs_count": 3},
            "ponding": {"rain_start": "2023-07-29", "rain_end": "2023-07-31"},
        }
        out = attach_risk_observations(extras, enabled=True)
        payload = out["risk_observations"]
        self.assertEqual(payload["greenup"]["midpoint_date"], "2026-03-25")
        self.assertEqual(payload["ponding"]["rain_start"], "2023-07-29")
        self.assertFalse(out["risk_observations_complete"])

    def test_builder_does_not_invent_empty_payload(self):
        self.assertIsNone(build_risk_observations({"land_id": "24561"}))

    def test_submit_flag_code_default_is_enabled(self):
        from app.core.config import Settings

        self.assertIs(Settings.model_fields["land_risk_submit_enabled"].default, True)


if __name__ == "__main__":
    unittest.main()
