"""用正式评估/发布/读路，在本地假数据上打通按季回放链路。"""

from __future__ import annotations

import unittest
import uuid
from datetime import date, datetime, time, timedelta, timezone
from zoneinfo import ZoneInfo
from contextlib import ExitStack
from unittest.mock import patch

from sqlalchemy import create_engine
from sqlalchemy.dialects.postgresql import JSONB, UUID
from sqlalchemy.ext.compiler import compiles
from sqlalchemy.orm import Session

from app.models.land_risk import (
    LandRiskEvent,
    LandRiskEvidenceScene,
    LandRiskJob,
    LandRiskRevision,
    LandRiskSeasonSnapshot,
)
from app.models.tables import LandParcel
from app.routers.internal_land_risk import run_internal_land_risk_evaluate
from app.services.land_risk.constants import ALGORITHM_VERSION, CAP_BUNDLE
from app.services.land_risk.evaluate import BundleInput, SHANGHAI, evaluate_bundle
from app.services.land_risk.persist import persist_bundle
from app.services.land_risk.reads import risk_summary
from app.services.land_risk.season_replay import (
    register_season_stamp,
    replay_seasons_from_stored,
    season_stamp_signature,
)
from app.services.land_risk.types import FieldObservation, OpticalWindow


# 仅测试数据：33118 经越冬合并后的六个光学季，不写进业务代码。
ENDED_OPTICAL = [
    ("optical:2023-02-16", "2023-02-16", "2023-06-01"),
    ("optical:2023-07-06", "2023-07-06", "2023-09-14"),
    ("optical:2023-11-08", "2023-11-08", "2024-05-26"),
    ("optical:2024-11-02", "2024-11-02", "2025-05-26"),
    ("optical:2025-07-05", "2025-07-05", "2025-10-13"),
    ("optical:2025-11-22", "2025-11-22", "2026-05-11"),
]
TODAY = date(2026, 12, 1)
BOOTSTRAP = (date(2021, 12, 1), TODAY)


@compiles(JSONB, "sqlite")
def _jsonb_sqlite(type_, compiler, **kw):
    return "JSON"


@compiles(UUID, "sqlite")
def _uuid_sqlite(type_, compiler, **kw):
    return "CHAR(36)"


def _window_docs(rows=None):
    rows = rows or ENDED_OPTICAL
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
    return [_obs(day, median) for day, median in zip(days, (0.35, 0.62, 0.48))]


def _bundle(land_id: str, start: date, end: date, now: datetime, season_id=None) -> BundleInput:
    as_of = min(now, datetime.combine(end, time.max, SHANGHAI))
    return BundleInput(
        land_id,
        as_of,
        observations=_obs_in(start, end),
        observation_start=start,
        availability_cutoff=now,
        season_id=season_id,
        optical_windows=[],
    )


class _AsyncSession:
    """把同步 Session 接到官方异步 risk_summary，不另写读路。"""

    def __init__(self, session: Session):
        self._session = session

    async def get(self, model, key):
        return self._session.get(model, key)

    async def execute(self, statement):
        return self._session.execute(statement)


class OfficialReplayPipelineTests(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        self.engine = create_engine("sqlite://")
        self.connection = self.engine.connect()

        def _uuid():
            return str(uuid.uuid4())

        self.connection.connection.create_function("uuid_generate_v4", 0, _uuid)

        def _timezone(zone, value):
            if value is None:
                return None
            if isinstance(value, str):
                value = datetime.fromisoformat(value.replace("Z", "+00:00"))
            if getattr(value, "tzinfo", None) is None:
                value = value.replace(tzinfo=timezone.utc)
            return value.astimezone(ZoneInfo(zone if isinstance(zone, str) else "UTC")).replace(tzinfo=None)

        self.connection.connection.create_function("timezone", 2, _timezone)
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
        self.now = datetime(2026, 12, 1, 16, 28, 27, tzinfo=SHANGHAI)
        self.windows = _window_docs()
        self.evaluate_calls: list[BundleInput] = []

    def tearDown(self):
        self.session.close()
        self.connection.close()
        self.engine.dispose()

    def _load(self, _session, land, as_of, *, window=None):
        start, end = window
        return _bundle(land.land_id, start, end, as_of)

    def _evaluate(self, bundle):
        self.evaluate_calls.append(bundle)
        return evaluate_bundle(bundle)

    def _patches(self, windows=None, stamp="stamp"):
        docs = windows if windows is not None else self.windows
        return (
            patch(
                "app.services.land_risk.season_replay.infer_replay_windows",
                return_value=docs,
            ),
            patch(
                "app.services.land_risk.worker.load_stored_bundle",
                side_effect=self._load,
            ),
            patch(
                "app.services.land_risk.season_replay.evaluate_bundle",
                side_effect=self._evaluate,
            ),
            patch(
                "app.services.land_risk.season_replay.product_stamp",
                return_value=stamp,
            ),
            patch(
                "app.services.land_risk.worker.manual_risk_windows",
                return_value={BOOTSTRAP},
            ),
            patch(
                "app.routers.internal_land_risk.manual_risk_windows",
                return_value={BOOTSTRAP},
            ),
        )

    def _replay(self, windows=None, stamp="stamp", window=BOOTSTRAP):
        with ExitStack() as stack:
            for ctx in self._patches(windows, stamp):
                stack.enter_context(ctx)
            return replay_seasons_from_stored(
                self.session,
                self.session.get(LandParcel, "33118"),
                self.now.astimezone(timezone.utc),
                window=window,
            )

    def _evaluate_entry(self, payload, windows=None, stamp="stamp"):
        with ExitStack() as stack:
            for ctx in self._patches(windows, stamp):
                stack.enter_context(ctx)
            return run_internal_land_risk_evaluate(
                self.session,
                "33118",
                payload,
                now=self.now.astimezone(timezone.utc),
                eval_enabled=True,
            )

    async def _summary(self, season_id=None):
        return await risk_summary(_AsyncSession(self.session), "33118", "10", season_id)

    async def test_a_first_replay_publishes_six_optical_seasons(self):
        report = self._replay()
        published = {item["season_id"] for item in report["published"]}
        ended_ids = [item[0] for item in ENDED_OPTICAL]
        self.assertTrue(set(ended_ids).issubset(published))
        self.assertIn("unknown", published)

        current = await self._summary(None)
        self.assertEqual(current["headline"]["summary"] != "还没有已发布的本季风险结果", True)
        current_ids = {item["season_id"] for item in current.get("events") or []}
        self.assertEqual(current_ids, {"unknown"})

        for season_id, start, end in ENDED_OPTICAL:
            with self.subTest(season_id=season_id):
                body = await self._summary(season_id)
                events = body.get("events") or []
                self.assertGreater(len(events), 0)
                self.assertTrue(all(item["season_id"] == season_id for item in events))
                self.assertNotEqual(body["headline"]["summary"], "还没有已发布的本季风险结果")
                as_of = datetime.fromisoformat(events[0]["as_of"]).astimezone(SHANGHAI).date()
                self.assertEqual(as_of, date.fromisoformat(end))
                print(
                    f"A {season_id}: card={body['headline'].get('card_status_label')} "
                    f"summary={body['headline']['summary']} n={len(events)}"
                )
        print(
            f"A current: card={current['headline'].get('card_status_label')} "
            f"summary={current['headline']['summary']}"
        )

    async def test_b_stale_stamps_without_optical_events_are_replayed(self):
        now = self.now.astimezone(timezone.utc)
        # 先写入 unknown 事件，并给各 optical 季打上去重戳（复现 16:28 生产故障）。
        empty = BundleInput(
            "33118",
            self.now,
            observations=_obs_in(date(2026, 5, 12), TODAY),
            observation_start=date(2026, 5, 12),
            availability_cutoff=self.now,
            optical_windows=[
                OpticalWindow(date.fromisoformat(start), date.fromisoformat(end))
                for _, start, end in ENDED_OPTICAL
            ],
        )
        # 事件落在 unknown，但快照里已有 6 个 optical 季，与生产读路一致。
        persist_bundle(self.session, evaluate_bundle(empty))
        for season_id, start, end in ENDED_OPTICAL:
            register_season_stamp(
                self.session,
                "33118",
                season_id,
                season_stamp_signature(
                    season_id,
                    date.fromisoformat(start),
                    date.fromisoformat(end),
                    "stamp",
                ),
                now,
            )
        self.session.flush()

        before = await self._summary("optical:2023-02-16")
        self.assertEqual(before["headline"]["summary"], "还没有已发布的本季风险结果")
        self.assertEqual(before.get("events") or [], [])

        result = self._evaluate_entry({"as_of": self.now.isoformat()})
        self.assertEqual(result.get("persist", {}).get("status"), "skipped_empty_payload")
        published = {
            item["season_id"]
            for item in (result.get("season_replay") or {}).get("published") or []
        }
        ended_ids = [item[0] for item in ENDED_OPTICAL]
        self.assertTrue(set(ended_ids).issubset(published))
        self.assertNotIn("optical:2023-02-16", (result.get("season_replay") or {}).get("skipped") or [])

        for season_id, _, _ in ENDED_OPTICAL:
            with self.subTest(season_id=season_id):
                body = await self._summary(season_id)
                self.assertGreater(len(body.get("events") or []), 0)
                self.assertNotEqual(body["headline"]["summary"], "还没有已发布的本季风险结果")
                self.assertTrue(
                    all(item["season_id"] == season_id for item in body["events"])
                )
                print(
                    f"B {season_id}: card={body['headline'].get('card_status_label')} "
                    f"summary={body['headline']['summary']}"
                )

    async def test_c_empty_payload_does_not_overwrite_current_section(self):
        self._replay()
        before = await self._summary(None)
        before_summary = before["headline"]["summary"]
        self.assertNotEqual(before_summary, "还没有已发布的本季风险结果")
        self.assertNotEqual(before_summary, "还没有合格观测，正在等待影像")
        before_rev = {
            (item["risk_type"], item.get("revision_no"))
            for item in before.get("events") or []
        }

        result = self._evaluate_entry({"as_of": self.now.isoformat()})
        self.assertEqual(result.get("persist", {}).get("status"), "skipped_empty_payload")

        after = await self._summary(None)
        self.assertNotEqual(after["headline"]["summary"], "还没有合格观测，正在等待影像")
        self.assertEqual(after["headline"]["summary"], before_summary)
        after_rev = {
            (item["risk_type"], item.get("revision_no"))
            for item in after.get("events") or []
        }
        self.assertEqual(after_rev, before_rev)
        print(
            f"C current kept: card={after['headline'].get('card_status_label')} "
            f"summary={after['headline']['summary']}"
        )

    async def test_d_same_hash_with_published_events_is_not_reevaluated(self):
        self._replay()
        first_calls = len(self.evaluate_calls)
        self.assertGreater(first_calls, 0)
        before = {
            season_id: (await self._summary(season_id))["headline"]["summary"]
            for season_id, _, _ in ENDED_OPTICAL
        }

        report = self._replay()
        self.assertEqual(report["published"], [])
        self.assertTrue(set(item[0] for item in ENDED_OPTICAL).issubset(set(report["skipped"])))
        self.assertEqual(len(self.evaluate_calls), first_calls)

        for season_id, _, _ in ENDED_OPTICAL:
            body = await self._summary(season_id)
            self.assertEqual(body["headline"]["summary"], before[season_id])
            self.assertGreater(len(body.get("events") or []), 0)
        print(f"D skipped={report['skipped']} evaluate_calls stayed {first_calls}")

    async def test_e_in_progress_season_uses_today_not_future_end(self):
        windows = _window_docs(
            [
                ("optical:2025-11-22", "2025-11-22", "2026-05-11"),
                ("optical:2026-10-01", "2026-10-01", "2027-05-15"),
            ]
        )
        self.evaluate_calls.clear()
        report = self._replay(windows=windows)
        current = next(
            item
            for item in report["published"]
            if item["season_id"] == "optical:2026-10-01"
        )
        self.assertEqual(current["as_of_date"], TODAY.isoformat())
        self.assertNotEqual(current["as_of_date"], "2027-05-15")
        body = await self._summary("optical:2026-10-01")
        self.assertGreater(len(body.get("events") or []), 0)
        self.assertNotEqual(body["headline"]["summary"], "还没有已发布的本季风险结果")
        as_of = datetime.fromisoformat(body["events"][0]["as_of"]).astimezone(SHANGHAI).date()
        self.assertEqual(as_of, TODAY)
        for bundle in self.evaluate_calls:
            self.assertLessEqual(bundle.as_of.astimezone(SHANGHAI).date(), TODAY)
        ended = await self._summary("optical:2025-11-22")
        ended_as_of = datetime.fromisoformat(ended["events"][0]["as_of"]).astimezone(SHANGHAI).date()
        self.assertEqual(ended_as_of, date(2026, 5, 11))
        print(
            f"E in-progress as_of={as_of} summary={body['headline']['summary']}; "
            f"ended as_of={ended_as_of}"
        )


if __name__ == "__main__":
    unittest.main()
