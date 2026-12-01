"""正式观测计算 + evaluate_bundle + persist + risk-summary / history 读路。"""

from __future__ import annotations

import unittest
import uuid
from datetime import date, datetime, time, timezone
from zoneinfo import ZoneInfo

from sqlalchemy import create_engine
from sqlalchemy.dialects.postgresql import JSONB, UUID
from sqlalchemy.ext.compiler import compiles
from sqlalchemy.orm import Session

from agric_satellite_analysis_common.land_risk_stored import build_stored_observation_payload
from app.models.land_risk import (
    LandRiskEvent,
    LandRiskEvidenceScene,
    LandRiskJob,
    LandRiskRevision,
    LandRiskSeasonSnapshot,
)
from app.models.tables import LandParcel
from app.services.land_risk.evaluate import BundleInput, SHANGHAI, evaluate_bundle
from app.services.land_risk.persist import persist_bundle
from app.services.land_risk.reads import risk_history, risk_summary
from app.services.land_risk.stored_observations import enrich_bundle_from_products
from app.services.land_risk.types import (
    FieldObservation,
    OpticalWindow,
    PlantingRecord,
    QualityInput,
)


@compiles(JSONB, "sqlite")
def _jsonb_sqlite(type_, compiler, **kw):
    return "JSON"


@compiles(UUID, "sqlite")
def _uuid_sqlite(type_, compiler, **kw):
    return "CHAR(36)"


def _grid(ndvi, ndmi=None, mndwi=None):
    pixels = []
    for i, row in enumerate(ndvi):
        for j, val in enumerate(row):
            pixels.append(
                {
                    "lon": 116.0 + j * 0.0001,
                    "lat": 36.8 + i * 0.0001,
                    "clear": 1,
                    "NDVI": val,
                    "NDMI": (ndmi or ndvi)[i][j] if ndmi else 0.04,
                    "MNDWI": (mndwi or ndvi)[i][j] if mndwi else -0.35,
                }
            )
    return {
        "format": "lonlat_v1",
        "pixels": pixels,
        "analysis_grid": {"cell_size_m": {"x": 10.0, "y": 10.0}},
    }


class _AsyncSession:
    def __init__(self, session: Session):
        self._session = session

    async def get(self, model, key):
        return self._session.get(model, key)

    async def execute(self, statement):
        return self._session.execute(statement)


class Phase12StoredPipelineTests(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        self.engine = create_engine("sqlite://")
        self.connection = self.engine.connect()

        def _uuid():
            return str(uuid.uuid4())

        self.connection.connection.create_function("uuid_generate_v4", 0, _uuid)
        self.connection.exec_driver_sql("ATTACH DATABASE ':memory:' AS agric_satellite")
        for table in (
            LandParcel.__table__,
            LandRiskJob.__table__,
            LandRiskSeasonSnapshot.__table__,
            LandRiskEvent.__table__,
            LandRiskRevision.__table__,
            LandRiskEvidenceScene.__table__,
        ):
            table.create(bind=self.connection, checkfirst=True)
        self.session = Session(bind=self.connection)
        self.session.add(
            LandParcel(
                land_id="33118",
                tile_id="test-tile",
                base_id="10",
                land_name="霞渠村1号地块",
                group_id="8645",
                boundary_geojson={
                    "type": "Polygon",
                    "coordinates": [[[0, 0], [1, 0], [1, 1], [0, 0]]],
                },
                boundary_srid=4326,
                min_lon=0,
                min_lat=0,
                max_lon=1,
                max_lat=1,
                source_properties={},
                source_file="test",
                source_feature_index=0,
                autumn_emerged=False,
            )
        )
        self.session.flush()

    def tearDown(self):
        self.session.close()
        self.connection.close()
        self.engine.dispose()

    def _obs(self, day: date, median: float, p10: float, scene_id: str) -> FieldObservation:
        return FieldObservation(
            date=day,
            source_id=scene_id,
            source_type="s2_clear",
            observed_at=datetime(day.year, day.month, day.day, 3, tzinfo=SHANGHAI),
            available_at=datetime(day.year, day.month, day.day, 6, tzinfo=SHANGHAI),
            median=median,
            p10=p10,
            valid_fraction=0.95,
            qualified=True,
        )

    def test_thresholds_match_official_constants(self):
        from agric_satellite_analysis_common import land_risk_stored as stored
        from app.services.land_risk import constants as c
        self.assertEqual(stored.INTRAFIELD_P10_LAG, c.INTRAFIELD_P10_LAG)
        self.assertEqual(stored.PONDING_RAIN_DAILY_MM, c.PONDING_RAIN_DAILY_MM)
        self.assertEqual(stored.MNDWI_WATER, c.MNDWI_WATER)
        self.assertEqual(stored.FINGERPRINT_RATIO, c.FINGERPRINT_RATIO)

    async def test_rain_event_publishes_ponding_and_moisture_insufficient(self):
        start, end = date(2024, 7, 1), date(2024, 8, 15)
        now = datetime(2024, 8, 16, 10, tzinfo=SHANGHAI)
        dry = [[0.02, 0.01], [0.0, -0.01]]
        water = [[0.28, 0.31], [0.26, 0.3]]
        lag = [[0.62, 0.60], [0.28, 0.26]]
        scenes = [
            {
                "date": "2024-07-20",
                "scene_id": "S2-AFTER",
                "qualified": True,
                "pixel_data": _grid(lag, ndmi=dry, mndwi=water),
            }
        ]
        weather = [
            {"date": "2024-07-16", "precipitation_sum": 42, "et0_fao_mm": 4},
            {"date": "2024-07-17", "precipitation_sum": 0, "et0_fao_mm": 4},
        ]
        s1 = [
            {
                "date": "2024-07-10",
                "scene_id": "S1-PRE",
                "relative_orbit": 47,
                "pixel_data": {
                    "format": "lonlat_v1",
                    "pixels": [
                        {"lon": 116.0, "lat": 36.8, "VV_db": -8.0},
                        {"lon": 116.0001, "lat": 36.8, "VV_db": -8.2},
                    ],
                },
            },
            {
                "date": "2024-07-18",
                "scene_id": "S1-POST",
                "relative_orbit": 47,
                "pixel_data": {
                    "format": "lonlat_v1",
                    "pixels": [
                        {"lon": 116.0, "lat": 36.8, "VV_db": -12.0},
                        {"lon": 116.0001, "lat": 36.8, "VV_db": -12.4},
                    ],
                },
            },
        ]
        computed = build_stored_observation_payload(
            s2_scenes=scenes, s1_scenes=s1, weather=weather, as_of=end
        )
        self.assertTrue(computed["ponding_events"])
        self.assertIsNone(computed["moisture"]["ndmi_residual"])

        bundle = BundleInput(
            "33118",
            datetime.combine(end, time.max, SHANGHAI),
            observations=[
                self._obs(date(2024, 7, 12), 0.58, 0.50, "S2-BEFORE"),
                self._obs(date(2024, 7, 20), 0.55, 0.29, "S2-AFTER"),
            ],
            quality=[
                QualityInput(
                    source_id="S2-BEFORE",
                    source_type="s2_clear",
                    observed_at=datetime(2024, 7, 12, 3, tzinfo=SHANGHAI),
                    available_at=datetime(2024, 7, 12, 6, tzinfo=SHANGHAI),
                    valid_fraction=0.95,
                ),
                QualityInput(
                    source_id="S2-AFTER",
                    source_type="s2_clear",
                    observed_at=datetime(2024, 7, 20, 3, tzinfo=SHANGHAI),
                    available_at=datetime(2024, 7, 20, 6, tzinfo=SHANGHAI),
                    valid_fraction=0.95,
                ),
            ],
            optical_windows=[OpticalWindow(start, end, peak=date(2024, 7, 20))],
            season_id="optical:2024-07-01",
            observation_start=start,
            availability_cutoff=now,
        )
        bundle = enrich_bundle_from_products(
            bundle, s2_scenes=scenes, s1_scenes=s1, weather=weather
        )
        self.assertTrue(bundle.ponding_events)
        self.assertIsNotNone(bundle.moisture)
        self.assertIsNone(bundle.moisture.ndmi_residual)
        # 田内偏低斑块来自像元，不再是资料不足的空对照。
        after = next(obs for obs in bundle.observations if obs.source_id == "S2-AFTER")
        self.assertIsNotNone(after.patch_area_ha)

        result = evaluate_bundle(bundle)
        types = {event["risk_type"] for event in result["events"]}
        self.assertIn("post_rain_ponding", types)
        self.assertIn("canopy_moisture", types)
        self.assertIn("growth_lag", types)
        self.assertEqual(
            sum(1 for event in result["events"] if event["risk_type"] == "post_rain_ponding"),
            1,
        )
        persist_bundle(self.session, result)
        self.session.commit()

        summary = await risk_summary(_AsyncSession(self.session), "33118", "10", "optical:2024-07-01")
        summary_types = {event["risk_type"] for event in summary["events"]}
        self.assertIn("post_rain_ponding", summary_types)
        self.assertIn("canopy_moisture", summary_types)
        moisture = next(e for e in summary["events"] if e["risk_type"] == "canopy_moisture")
        self.assertEqual(moisture["card_status"], "insufficient_data")
        self.assertEqual((moisture.get("observed_at") or "")[:10], "2024-07-20")
        ponding = next(e for e in summary["events"] if e["risk_type"] == "post_rain_ponding")
        self.assertEqual(ponding["card_status"], "observed_anomaly")
        self.assertEqual((ponding.get("observed_at") or "")[:10], "2024-07-20")
        for event in summary["events"]:
            if event.get("season"):
                self.assertEqual(event["season"]["season_id"], "optical:2024-07-01")
                self.assertEqual(event["season"]["start_date"], "2024-07-01")
                self.assertEqual(event["season"]["end_date"], "2024-08-15")

        history = await risk_history(_AsyncSession(self.session), "33118", "10")
        # 资料不足出现在摘要事件里；history 只列出 judgment != none 的业务事件。
        self.assertTrue(history["items"])
        for item in history["items"]:
            observed = (item.get("observed_at") or item.get("as_of") or "")[:10]
            self.assertTrue(observed)
            self.assertNotEqual(observed, "2024-08-16")
            published = (item.get("published_at") or "")[:10]
            if published:
                self.assertNotEqual(published, observed)
            self.assertEqual(item["season"]["season_id"], "optical:2024-07-01")
            self.assertEqual(item["season"]["start_date"], "2024-07-01")
            self.assertEqual(item["season"]["end_date"], "2024-08-15")


if __name__ == "__main__":
    unittest.main()
