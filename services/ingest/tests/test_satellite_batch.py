"""验证共享下载、HTTP边界及逐地块像元隔离。"""

import unittest
import uuid
from contextlib import nullcontext
from datetime import date
from unittest.mock import patch

import numpy as np
from rasterio.transform import xy
from rasterio.warp import transform as warp_xy
from shapely.geometry import Point, box, mapping
from shapely.ops import unary_union

from agric_satellite_analysis_common.lonlat_pixels import extract_pixels
from app.tasks import satellite_batch as batch
from app.tasks.pipeline import compute_target_grid


def remote_land(land_id):
    offset = 0 if land_id == "A" else 0.01
    return {
        "land_id": land_id,
        "tile_id": "tile",
        "boundary_geojson": mapping(box(110 + offset, 35, 110.002 + offset, 35.002)),
    }


def make_lands(sensor="S2"):
    with (
        patch.object(
            batch, "internal_client", return_value=nullcontext(object())
        ),
        patch.object(
            batch,
            "agri_satellite_batch_inputs",
            side_effect=lambda **kwargs: [
                {**remote_land(land_id), "existing_dates": []}
                for land_id in kwargs["land_ids"]
            ],
        ),
    ):
        return batch._load_lands(["A", "B"], sensor, False)


class LandInputBatchTests(unittest.TestCase):
    def test_load_lands_chunks_at_limit_and_reuses_one_http_client(self):
        land_ids = [f"L{index}" for index in range(51)]
        client = object()
        with (
            patch.object(
                batch, "internal_client", return_value=nullcontext(client)
            ) as open_client,
            patch.object(
                batch,
                "agri_satellite_batch_inputs",
                side_effect=lambda **kwargs: [
                    {**remote_land(land_id), "existing_dates": []}
                    for land_id in kwargs["land_ids"]
                ],
            ) as batch_inputs,
        ):
            lands = batch._load_lands(land_ids, "S2", False)

        self.assertEqual(open_client.call_count, 1)
        self.assertEqual(
            [len(call.kwargs["land_ids"]) for call in batch_inputs.call_args_list],
            [50, 1],
        )
        self.assertTrue(
            all(call.kwargs["client"] is client for call in batch_inputs.call_args_list)
        )
        self.assertEqual([land["meta"]["land_id"] for land in lands], land_ids)


    def test_load_lands_honors_biweekly_bypass_for_oversized_parcel(self):
        def inputs(**kwargs):
            return [
                {
                    **remote_land(land_id),
                    "base_id": "10",
                    "land_area_mu": 5105.41,
                    "existing_dates": [],
                }
                for land_id in kwargs["land_ids"]
            ]

        with (
            patch.object(batch, "internal_client", return_value=nullcontext(object())),
            patch.object(batch, "agri_satellite_batch_inputs", side_effect=inputs),
        ):
            filtered = batch._load_lands(["19994"], "S2", False)
            allowed = batch._load_lands(
                ["19994"], "S2", False, bypass_schedule_land_filter=True
            )
            still_filtered = batch._load_lands(
                ["19994"], "S2", False, bypass_schedule_land_filter=False
            )

        self.assertEqual(filtered, [])
        self.assertEqual(still_filtered, [])
        self.assertEqual([land["meta"]["land_id"] for land in allowed], ["19994"])


class SharedWindowTests(unittest.TestCase):
    def test_bootstrap_catalog_only_processes_requested_missing_dates(self):
        requested = date(2026, 8, 3)
        parcel = "A"
        job = {"status": "pending", "params_json": {
            "land_ids": [parcel], "sensor": "S2",
            "date_from": "2026-08-01", "date_to": "2026-08-04",
            "bootstrap_scan_dates": [requested.isoformat()],
        }}
        scenes = [{
            "id": f"scene-{day}", "date": day, "cloud_cover": 0,
            "band_hrefs": {"B04": "red", "B08": "nir"},
            "geometry": mapping(box(109, 34, 111, 36)),
        } for day in (date(2026, 8, 2), requested)]

        def read_bands(hrefs, bounds, target_shape, target_transform, **kwargs):
            return {key: np.ones(target_shape, dtype=np.float32) for key in hrefs}

        with (
            patch.object(batch, "get_job", return_value=job),
            patch.object(batch, "patch_job") as progress,
            patch.object(batch, "internal_client", return_value=nullcontext(object())),
            patch.object(batch, "agri_satellite_batch_inputs", return_value=[
                {**remote_land(parcel), "existing_dates": []}
            ]),
            patch.object(batch, "_search_s2_scenes", side_effect=[scenes, []]) as search,
            patch.object(batch, "read_bands_windowed_parallel", side_effect=read_bands),
            patch.object(batch, "_publish_land", return_value=True),
            patch.object(batch, "decloud_enabled", return_value=False),
        ):
            result = batch.process_satellite_batch.run("job")
            self.assertEqual(search.call_args.args[1:], (requested, requested))
            self.assertEqual([row["date"] for row in result["published_products"]], [requested.isoformat()])
            self.assertTrue(progress.call_args.args[1]["progress_json"]["bootstrap_catalog_complete"])
            empty = batch.process_satellite_batch.run("job")
            self.assertEqual(empty["status"], "completed")
            self.assertTrue(progress.call_args.args[1]["progress_json"]["bootstrap_catalog_complete"])

    def test_scl_is_read_with_spectral_bands_from_remote_cog(self):
        from rasterio.transform import from_origin

        grid = (
            from_origin(110, 35.01, 0.001, 0.001),
            (4, 5),
            np.ones((4, 5), dtype=bool),
            (110, 35.006, 110.005, 35.01),
        )
        scene = {
            "id": "scene",
            "date": date(2026, 8, 1),
            "band_hrefs": {
                "B04": "https://example.test/red.tif",
                "SCL": "https://example.test/scl.tif",
                "visual": "https://example.test/visual.tif",
            },
        }

        def _read(hrefs, _bounds, target_shape, _transform, **_kwargs):
            return {
                key: np.full(target_shape, 9 if key == "SCL" else 2, dtype=np.float32)
                for key in hrefs
            }

        with patch.object(
            batch, "read_bands_windowed_parallel", side_effect=_read
        ) as read:
            bands, scl = batch._download_scene(scene, "S2", grid, job_id="job")

        self.assertEqual(set(read.call_args.args[0]), {"B04", "SCL"})
        self.assertEqual(
            read.call_args.kwargs["resampling_by_band"]["SCL"],
            batch.Resampling.nearest,
        )
        self.assertEqual(set(bands), {"B04"})
        self.assertTrue(np.all(scl == 9))
        read.assert_called_once()

    def test_remote_window_is_read_directly_without_local_or_oss_cache(self):
        from rasterio.transform import from_origin

        grid = (
            from_origin(110, 35.01, 0.001, 0.001),
            (2, 2),
            np.ones((2, 2), dtype=bool),
            (110, 35.008, 110.002, 35.01),
        )
        downloaded = {
            "B04": np.ones((2, 2), dtype=np.float32),
            "SCL": np.full((2, 2), 4, dtype=np.float32),
        }
        scene = {
            "id": "scene",
            "date": date(2026, 8, 1),
            "band_hrefs": {"B04": "red", "SCL": "scl"},
        }
        with patch.object(
            batch, "read_bands_windowed_parallel", return_value=downloaded
        ) as remote:
            bands, scl = batch._download_scene(scene, "S2", grid, job_id="job")

        remote.assert_called_once()
        self.assertEqual(set(bands), {"B04"})
        self.assertTrue(np.all(scl == 4))

    def test_s2_stac_search_uses_planetary_computer_after_element84_failure(self):
        fallback = [{"id": "pc-scene", "source_catalog": "planetary_computer"}]
        with patch.object(
            batch,
            "search_scenes_for_defs",
            side_effect=[RuntimeError("Element84 unavailable"), fallback],
        ) as search:
            result = batch._search_s2_scenes(
                box(110, 35, 110.01, 35.01), date(2026, 8, 1), date(2026, 8, 2)
            )

        self.assertEqual(result, fallback)
        self.assertEqual(search.call_count, 2)
        self.assertEqual(search.call_args.kwargs["catalog_url"], batch.S2_PC_STAC_API_URL)
        self.assertTrue(search.call_args.kwargs["planetary_computer_signing"])
        self.assertEqual(
            search.call_args.kwargs["source_catalog"], "planetary_computer"
        )

    def test_s2_stac_search_uses_planetary_computer_when_aws_has_no_scene(self):
        with patch.object(
            batch,
            "search_scenes_for_defs",
            side_effect=[[], [{"id": "pc-scene"}]],
        ) as search:
            result = batch._search_s2_scenes(
                box(110, 35, 110.01, 35.01), date(2026, 8, 1), date(2026, 8, 1)
            )

        self.assertEqual(result[0]["id"], "pc-scene")
        self.assertEqual(search.call_count, 2)


    def test_partial_complete_ok_high_ratio_skips_more_compensation(self):
        self.assertTrue(
            batch._partial_complete_ok(
                {"scenes_total": 20, "scenes_done": 18, "failed": 2}
            )
        )
        self.assertFalse(
            batch._partial_complete_ok(
                {"scenes_total": 20, "scenes_done": 10, "failed": 10}
            )
        )
        self.assertTrue(
            batch._partial_complete_ok(
                {
                    "scenes_total": 10,
                    "scenes_done": 10,
                    "failed": 1,
                    "straggler_abandoned_scene_ids": ["s1"],
                    "failed_scene_ids": ["s1"],
                }
            )
        )
        # scenes_done 含失败景时，不能把 20/20 当成全部成功。
        self.assertFalse(
            batch._partial_complete_ok(
                {
                    "scenes_total": 20,
                    "scenes_done": 20,
                    "failed": 10,
                    "failed_scene_ids": [f"s{i}" for i in range(10)],
                }
            )
        )
        self.assertTrue(
            batch._partial_complete_ok(
                {
                    "scenes_total": 20,
                    "scenes_done": 20,
                    "failed": 2,
                    "failed_scene_ids": ["s1", "s2"],
                }
            )
        )

    def test_assessment_batch_download_is_compensated_twice_then_stays_failed(self):
        job_id = str(uuid.uuid4())
        job = {
            "parent_job_id": str(uuid.uuid4()),
            "status": "failed",
            "params_json": {},
            "progress_json": {},
        }

        def update_job(_job_id, body):
            job.update(
                {
                    "status": body.get("status", job["status"]),
                    "progress_json": body.get(
                        "progress_json", job.get("progress_json")
                    ),
                }
            )

        with (
            patch.object(batch, "patch_job", side_effect=update_job),
            patch.object(batch.process_satellite_batch, "apply_async") as enqueue,
        ):
            self.assertTrue(
                batch._schedule_satellite_compensation(
                    job_id,
                    job,
                    compensation_attempt=0,
                    error="first failure",
                )
            )
            self.assertTrue(
                batch._schedule_satellite_compensation(
                    job_id,
                    job,
                    compensation_attempt=1,
                    error="second failure",
                )
            )
            self.assertFalse(
                batch._schedule_satellite_compensation(
                    job_id,
                    job,
                    compensation_attempt=2,
                    error="third failure",
                )
            )

        self.assertEqual(enqueue.call_count, 2)
        self.assertEqual(
            [
                call.kwargs["kwargs"]["compensation_attempt"]
                for call in enqueue.call_args_list
            ],
            [1, 2],
        )
        self.assertEqual(job["status"], "failed")
        self.assertEqual(job["progress_json"]["compensation_count"], 2)
        self.assertIsNone(job["progress_json"]["compensation_active_attempt"])

    def test_optical_download_once_and_publish_only_requested_lands(self):
        job = {
            "status": "pending",
            "params_json": {
                "land_ids": ["A", "B"],
                "sensor": "S2",
                "date_from": "2026-08-01",
                "date_to": "2026-08-01",
            },
        }
        scene = {
            "id": "scene",
            "date": date(2026, 8, 1),
            "cloud_cover": 0,
            "band_hrefs": {"B04": "red", "B08": "nir"},
            "geometry": mapping(box(109, 34, 111, 36)),
        }

        def read_bands(hrefs, bounds, target_shape, target_transform, **kwargs):
            return {key: np.ones(target_shape, dtype=np.float32) for key in hrefs}

        with (
            patch.object(batch, "get_job", return_value=job),
            patch.object(batch, "patch_job") as progress,
            patch.object(
                batch, "internal_client", return_value=nullcontext(object())
            ),
            patch.object(
                batch,
                "agri_satellite_batch_inputs",
                return_value=[
                    {**remote_land(land_id), "existing_dates": []}
                    for land_id in ["A", "B"]
                ],
            ),
            patch.object(batch, "search_scenes_for_defs", return_value=[scene, scene]),
            patch.object(
                batch, "read_bands_windowed_parallel", side_effect=read_bands
            ) as read,
            patch.object(batch, "_publish_land", return_value=True) as publish,
            patch.object(batch, "decloud_enabled", return_value=False),
            patch("app.tasks.pipeline.get_db_session") as db,
        ):
            result = batch.process_satellite_batch.run("job")
        read.assert_called_once()
        self.assertEqual(
            [call.args[2]["meta"]["land_id"] for call in publish.call_args_list],
            ["A", "B"],
        )
        self.assertEqual(result["products_published"], 2)
        self.assertEqual(
            result["published_products"],
            [
                {"land_id": "A", "date": "2026-08-01", "scene_id": "scene"},
                {"land_id": "B", "date": "2026-08-01", "scene_id": "scene"},
            ],
        )
        self.assertEqual(result["status"], "completed")
        self.assertEqual(progress.call_args.args[1]["status"], "completed")
        db.assert_not_called()

    def test_existing_dates_and_sensor_footprint_skip_before_download(self):
        lands = make_lands()
        scene = {
            "date": date(2026, 8, 1),
            "cloud_cover": 0,
            "geometry": mapping(box(109.99, 34.99, 110.004, 35.004)),
        }
        selected = batch._scene_lands(scene, lands, "S2")
        self.assertEqual([land["meta"]["land_id"] for land in selected], ["A"])
        lands[0]["existing"].add(scene["date"])
        self.assertEqual(batch._scene_lands(scene, lands, "S2"), [])

    def test_http_scene_dates_are_a_list_and_force_skips_lookup(self):
        with (
            patch.object(
                batch, "internal_client", return_value=nullcontext(object())
            ),
            patch.object(
                batch,
                "agri_satellite_batch_inputs",
                side_effect=lambda **kwargs: [
                    {
                        **remote_land(land_id),
                        "existing_dates": (
                            ["2026-08-01"]
                            if kwargs["include_existing_dates"]
                            else []
                        ),
                    }
                    for land_id in kwargs["land_ids"]
                ],
            ) as batch_inputs,
        ):
            lands = batch._load_lands(["A"], "S2", False)
            self.assertEqual(lands[0]["existing"], {date(2026, 8, 1)})
            forced = batch._load_lands(["A"], "S2", True)
        self.assertEqual(forced[0]["existing"], set())
        self.assertEqual(batch_inputs.call_count, 2)
        self.assertTrue(batch_inputs.call_args_list[0].kwargs["include_existing_dates"])
        self.assertFalse(batch_inputs.call_args_list[1].kwargs["include_existing_dates"])

    def test_existing_algorithm_version_forwarded_for_s2_only(self):
        with (
            patch.object(batch, "internal_client", return_value=nullcontext(object())),
            patch.object(
                batch,
                "agri_satellite_batch_inputs",
                side_effect=lambda **kwargs: [
                    {**remote_land(land_id), "existing_dates": []}
                    for land_id in kwargs["land_ids"]
                ],
            ) as batch_inputs,
        ):
            batch._load_lands(["A"], "S2", False, existing_algorithm_version="v5")
            batch._load_lands(["A"], "S1", False, existing_algorithm_version="v5")
            batch._load_lands(["A"], "S2", True, existing_algorithm_version="v5")
            batch._load_lands(["A"], "S2", False)
        calls = [c.kwargs for c in batch_inputs.call_args_list]
        self.assertEqual(calls[0].get("existing_algorithm_version"), "v5")
        self.assertNotIn("existing_algorithm_version", calls[1])
        self.assertNotIn("existing_algorithm_version", calls[2])
        self.assertNotIn("existing_algorithm_version", calls[3])

    def test_failed_scene_is_reported_as_failed(self):
        job = {
            "status": "pending",
            "params_json": {
                "land_ids": ["A"],
                "sensor": "S1",
                "date_from": "2026-08-01",
                "date_to": "2026-08-01",
            },
        }
        scene = {"id": "s1", "date": date(2026, 8, 1)}
        with (
            patch.object(batch, "get_job", return_value=job),
            patch.object(batch, "patch_job") as progress,
            patch.object(batch, "_load_lands", return_value=make_lands("S1")[:1]),
            patch.object(batch, "search_s1_scenes", return_value=[scene]) as search,
            patch.object(
                batch, "_download_scene", side_effect=RuntimeError("read failed")
            ),
        ):
            result = batch.process_satellite_batch.run("job")
        self.assertEqual(result["status"], "failed")
        self.assertEqual(progress.call_args.args[1]["status"], "failed")
        self.assertFalse(search.call_args.kwargs["dedupe_week"])

    def test_completed_job_does_not_download_again(self):
        with (
            patch.object(batch, "get_job", return_value={"status": "completed"}),
            patch.object(batch, "_load_lands") as lands,
        ):
            result = batch.process_satellite_batch.run("job")
        self.assertEqual(result["status"], "already_handled")
        lands.assert_not_called()

    def test_categorical_crop_preserves_classes_and_source(self):
        from rasterio.transform import from_origin

        source = np.array([[4, 9], [4, 9]], dtype=np.float32)
        result = batch.crop_shared_array(
            source,
            from_origin(0, 2, 1, 1),
            (4, 4),
            from_origin(0, 2, 0.5, 0.5),
            categorical=True,
        )
        self.assertEqual(set(np.unique(result)), {4, 9})
        result[0, 0] = np.nan
        self.assertEqual(source[0, 0], 4)


class ParcelProductTests(unittest.TestCase):
    def setUp(self):
        self.lands = make_lands()
        union = unary_union([land["geom"] for land in self.lands])
        self.grid = compute_target_grid(union.bounds, union)
        rows, cols = np.indices(self.grid[1])
        eastings, northings = xy(self.grid[0], rows, cols)
        longitudes, _ = warp_xy(
            batch.analysis_crs_for_bounds(union.bounds),
            "EPSG:4326",
            np.asarray(eastings).reshape(-1).tolist(),
            np.asarray(northings).reshape(-1).tolist(),
        )
        self.left = np.asarray(longitudes).reshape(self.grid[1]) < 110.006

    def test_optical_pixels_and_statistics_are_isolated(self):
        keys = {
            key
            for definition in batch.agri_optical_index_defs()
            for key in definition.bands
        }
        bands = {key: np.full(self.grid[1], 0.2, dtype=np.float32) for key in keys}
        bands["B08"][self.left] = 0.6
        original = bands["B08"].copy()
        scene = {"id": "scene", "date": date(2026, 8, 1), "cloud_cover": 0}
        products = []

        def publish(row, **kwargs):
            products.append((row, kwargs))
            return "oss-url"

        with (
            patch.object(batch, "upload_field_rgb_preview", return_value={}),
            patch.object(batch, "decloud_enabled", return_value=False),
            patch(
                "app.tasks.agri_lonlat.publish_optical_lonlat_to_oss_mq",
                side_effect=publish,
            ),
        ):
            for land in self.lands:
                self.assertTrue(
                    batch._publish_land(
                        scene, "S2", land, bands, None, self.grid, "parent"
                    )
                )
        self.assertAlmostEqual(products[0][0]["ndvi_avg"], 0.5, places=5)
        self.assertAlmostEqual(products[1][0]["ndvi_avg"], 0, places=5)
        self.assertEqual(
            [kwargs["mq_task_id"] for _, kwargs in products],
            ["parent:A", "parent:B"],
        )
        self.assertEqual(
            [kwargs["result_delivery"] for _, kwargs in products],
            ["http", "http"],
        )
        for (row, _), land in zip(products, self.lands):
            for pixel in extract_pixels(row["_pixel_data_obj"]):
                self.assertTrue(land["geom"].covers(Point(pixel["lon"], pixel["lat"])))
        np.testing.assert_array_equal(bands["B08"], original)

    def test_s1_statistics_do_not_include_neighbor(self):
        bands = {
            "vv": np.where(self.left, -10.0, -20.0).astype(np.float32),
            "vh": np.full(self.grid[1], -25.0, dtype=np.float32),
        }
        original = bands["vv"].copy()
        scene = {"id": "S1", "date": date(2026, 8, 1)}
        with patch.object(batch, "_upsert_agri_s1", return_value="oss") as publish:
            for land in self.lands:
                self.assertTrue(
                    batch._publish_land(
                        scene, "S1", land, bands, None, self.grid, "parent"
                    )
                )
        self.assertAlmostEqual(publish.call_args_list[0].args[6]["mean"], -10.0)
        self.assertAlmostEqual(publish.call_args_list[1].args[6]["mean"], -20.0)
        self.assertEqual(
            [call.kwargs["mq_task_id"] for call in publish.call_args_list],
            ["parent:A", "parent:B"],
        )
        self.assertEqual(
            [call.kwargs["result_delivery"] for call in publish.call_args_list],
            ["http", "http"],
        )
        np.testing.assert_array_equal(bands["vv"], original)


if __name__ == "__main__":
    unittest.main()
