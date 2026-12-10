"""S2 波段辐射定标：Earth Search 已扣 BOA 偏移的条目不得重复扣除。"""

from __future__ import annotations

import unittest
from types import SimpleNamespace

import numpy as np

from app.tasks.agri_lonlat import agri_optical_index_defs
from app.tasks.indices import get_index
from unittest.mock import patch

from app.core.project_cogs import band_radiometry
from app.core.s2_boa_offset import classify_s2_source
from app.tasks.pipeline import _boa_offset_already_applied, _resolve_band_radiometry

_RB = [{"scale": 0.0001, "offset": -0.1, "nodata": 0}]


def _item(properties: dict, raster_bands=_RB):
    defs = agri_optical_index_defs()
    assets = {}
    for d in defs:
        for band in d.bands:
            for name in d.stac_asset_map.get(band, (band,)):
                extra = {"raster:bands": raster_bands} if raster_bands else {}
                assets[name] = SimpleNamespace(
                    href=f"s3://x/{name}.tif", extra_fields=extra
                )
    return SimpleNamespace(properties=properties, assets=assets), defs


class BoaOffsetTests(unittest.TestCase):
    def test_earth_search_l2a_offset_not_applied_twice(self) -> None:
        item, defs = _item(
            {"s2:processing_baseline": "05.12", "earthsearch:boa_offset_applied": True}
        )
        radiometry, source, sources, reason = _resolve_band_radiometry(item, defs)
        self.assertIsNone(reason)
        self.assertTrue(radiometry)
        for band, cal in radiometry.items():
            self.assertEqual(cal["offset"], 0.0, band)
            self.assertEqual(cal["scale"], 0.0001, band)
            self.assertTrue(sources[band].endswith("+boa_offset_already_applied"))

    def test_unharmonized_items_keep_offset(self) -> None:
        # PC / Earth Search c1：DN 仍含 +1000，必须扣 0.1。
        for props in (
            {"s2:processing_baseline": "05.12"},
            {
                "s2:processing_baseline": "05.12",
                "earthsearch:boa_offset_applied": False,
            },
        ):
            item, defs = _item(props)
            radiometry, _, sources, reason = _resolve_band_radiometry(item, defs)
            self.assertIsNone(reason)
            self.assertTrue(all(c["offset"] == -0.1 for c in radiometry.values()))
            self.assertFalse(any("already_applied" in s for s in sources.values()))

    def test_baseline_fallback_also_respects_flag(self) -> None:
        item, defs = _item(
            {
                "s2:processing_baseline": "04.00",
                "earthsearch:boa_offset_applied": "true",
            },
            raster_bands=None,
        )
        radiometry, _, sources, reason = _resolve_band_radiometry(item, defs)
        self.assertIsNone(reason)
        self.assertTrue(all(c["offset"] == 0.0 for c in radiometry.values()))

    def test_flag_parsing(self) -> None:
        f = _boa_offset_already_applied
        self.assertTrue(
            f(SimpleNamespace(properties={"earthsearch:boa_offset_applied": True}))
        )
        self.assertTrue(
            f(SimpleNamespace(properties={"earthsearch:boa_offset_applied": "TRUE"}))
        )
        self.assertFalse(
            f(SimpleNamespace(properties={"earthsearch:boa_offset_applied": "no"}))
        )
        self.assertFalse(f(SimpleNamespace(properties={})))
        self.assertFalse(f(SimpleNamespace()))

    def test_real_dn_example_gives_physical_ndvi(self) -> None:
        # 2026-07-15 地块 61251 中心像元：Earth Search l2a DN（已扣偏移）红 260、近红外 4175；
        # 同一景未协调 DN（PC / c1）为 1260 / 5175。两条路径应得到同一 NDVI≈0.88。
        ndvi = get_index("ndvi").formula
        es_item, defs = _item(
            {"s2:processing_baseline": "05.12", "earthsearch:boa_offset_applied": True}
        )
        pc_item, _ = _item({"s2:processing_baseline": "05.12"}, raster_bands=None)
        es_rad = _resolve_band_radiometry(es_item, defs)[0]
        pc_rad = _resolve_band_radiometry(pc_item, defs)[0]
        es = ndvi(
            {"B04": np.array([260.0]), "B08": np.array([4175.0])},
            band_radiometry=es_rad,
        )
        pc = ndvi(
            {"B04": np.array([1260.0]), "B08": np.array([5175.0])},
            band_radiometry=pc_rad,
        )
        self.assertAlmostEqual(float(es[0]), 0.8828, places=3)
        self.assertAlmostEqual(float(es[0]), float(pc[0]), places=6)


if __name__ == "__main__":
    unittest.main()


def _named(item_id: str, properties: dict, href: str = "s3://x/red.tif"):
    item, defs = _item(properties)
    item.id = item_id
    for asset in item.assets.values():
        asset.href = href
    return item, defs


class SourceAwareOffsetTests(unittest.TestCase):
    def test_classify_three_sources(self) -> None:
        es, _ = _named("S2A_49TEF_20260708_1_L2A", {})
        pc, _ = _named(
            "S2A_MSIL2A_20260708T033201_R018_T49TEF_20260708T071533",
            {},
            "https://sentinel2l2a01.blob.core.windows.net/sentinel2-l2/a.tif",
        )
        c1, _ = _named(
            "S2A_T49TEF_20260708T033155_L2A",
            {},
            "https://e84-earth-search-sentinel-data.s3.us-west-2.amazonaws.com/a.tif",
        )
        self.assertEqual(classify_s2_source(es), "earth_search_l2a")
        self.assertEqual(classify_s2_source(pc), "planetary_computer")
        self.assertEqual(classify_s2_source(c1), "earth_search_c1")

    def test_pc_and_c1_keep_boa_offset_even_if_flag_false(self) -> None:
        for item_id, href in (
            (
                "S2A_MSIL2A_20260708T033201_R018_T49TEF_20260708T071533",
                "https://sentinel2l2a01.blob.core.windows.net/sentinel2-l2/a.tif",
            ),
            (
                "S2A_T49TEF_20260708T033155_L2A",
                "https://e84-earth-search-sentinel-data.s3.us-west-2.amazonaws.com/a.tif",
            ),
        ):
            item, defs = _named(
                item_id,
                {
                    "s2:processing_baseline": "05.11",
                    "earthsearch:boa_offset_applied": False,
                },
                href,
            )
            radiometry, _, _, reason = _resolve_band_radiometry(item, defs)
            self.assertIsNone(reason)
            self.assertTrue(all(c["offset"] == -0.1 for c in radiometry.values()), item_id)

    def test_earth_search_false_flag_uses_pixel_probe(self) -> None:
        item, defs = _named(
            "S2A_49TEF_20260708_1_L2A",
            {
                "s2:processing_baseline": "05.11",
                "earthsearch:boa_offset_applied": False,
                "datetime": "2026-07-08T03:36:53Z",
                "s2:mgrs_tile": "49TEF",
            },
            "https://sentinel-cogs.s3.us-west-2.amazonaws.com/red.tif",
        )
        with patch(
            "app.core.s2_boa_offset.probe_earthsearch_offset_removed",
            return_value=True,
        ):
            radiometry, _, sources, reason = _resolve_band_radiometry(item, defs)
        self.assertIsNone(reason)
        self.assertTrue(all(c["offset"] == 0.0 for c in radiometry.values()))
        self.assertTrue(any("already_applied" in s for s in sources.values()))

        with patch(
            "app.core.s2_boa_offset.probe_earthsearch_offset_removed",
            return_value=False,
        ):
            radiometry, _, sources, reason = _resolve_band_radiometry(item, defs)
        self.assertIsNone(reason)
        self.assertTrue(all(c["offset"] == -0.1 for c in radiometry.values()))

    def test_earth_search_false_flag_skips_when_unverified(self) -> None:
        item, defs = _named(
            "S2B_49TEF_20220209_0_L2A",
            {
                "s2:processing_baseline": "04.00",
                "earthsearch:boa_offset_applied": False,
            },
            "https://sentinel-cogs.s3.us-west-2.amazonaws.com/red.tif",
        )
        with patch(
            "app.core.s2_boa_offset.probe_earthsearch_offset_removed",
            return_value=None,
        ):
            radiometry, _, _, reason = _resolve_band_radiometry(item, defs)
        self.assertIsNone(radiometry)
        self.assertEqual(reason, "boa_offset_unverified")

    def test_project_cogs_string_false_does_not_zero_offset(self) -> None:
        props = {
            "s2:processing_baseline": "05.11",
            "earthsearch:boa_offset_applied": "false",
        }
        asset = {"raster:bands": [{"scale": 0.0001, "offset": -0.1}]}
        item = {
            "id": "S2A_MSIL2A_20260708T033201_R018_T49TEF_20260708T071533",
            "properties": props,
            "assets": {
                "red": {
                    "href": "https://sentinel2l2a01.blob.core.windows.net/x.tif"
                }
            },
        }
        scale, offset = band_radiometry(props, asset, item=item)
        self.assertEqual(scale, 0.0001)
        self.assertEqual(offset, -0.1)
