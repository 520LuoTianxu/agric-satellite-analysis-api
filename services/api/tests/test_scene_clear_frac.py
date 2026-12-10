"""Scene list returns a scalar parcel pixel clear fraction (clear_frac)."""

import json
import os
from datetime import date

import pytest

from agric_satellite_analysis_common.lonlat_pixels import (
    SQL_LONLAT_CLEAR_FLAGS,
    clear_fraction_from_flags,
)
from app.routers.agri import _SCENE_COLS
from app.schemas.agri import SceneProductOut


def test_scene_cols_select_clear_flags_only():
    assert "AS lonlat_clear_flags" in _SCENE_COLS
    assert "columns'->'clear'" in _SCENE_COLS
    # 不把整份 pixel_data 放进列表列
    assert ", pixel_data\n" not in _SCENE_COLS
    assert _SCENE_COLS.strip().endswith("AS lonlat_clear_flags")


def test_clear_fraction_from_flags_matches_lonlat_rule():
    # 4196 / 2026-07-18: 1429 clear of 1709 → 0.836161
    flags = [1] * 1429 + [0] * 280
    assert clear_fraction_from_flags(flags) == pytest.approx(0.8361614979520188)
    # 无效标记（None / 非法编码）不进分母
    assert clear_fraction_from_flags([1, 0, None, "1", "x", True]) == pytest.approx(0.75)
    assert clear_fraction_from_flags(json.dumps([1, 1, 0, 0])) == pytest.approx(0.5)
    assert clear_fraction_from_flags([]) is None
    assert clear_fraction_from_flags(None) is None
    assert clear_fraction_from_flags([None, "x"]) is None


def test_scene_out_has_clear_frac_and_hides_flags():
    out = SceneProductOut.model_validate(
        {
            "land_id": "4196",
            "tile_id": "t",
            "date": date(2026, 7, 18),
            "sensor": "S2",
            "scene_id": "stac_bridge_2026-07-18_S2",
            "clear_frac": 0.8361614979520188,
            "lonlat_clear_flags": [1, 0],
        }
    )
    dumped = out.model_dump(mode="json")
    assert dumped["clear_frac"] == pytest.approx(0.8361614979520188)
    assert "lonlat_clear_flags" not in dumped


def _pg_url():
    return os.environ.get("CLEAR_FRAC_TEST_PG_URL")


@pytest.mark.skipif(not _pg_url(), reason="需要 CLEAR_FRAC_TEST_PG_URL 指向本地测试库")
def test_sql_clear_flags_both_encodings_local_pg():
    import psycopg2

    cols = {"lon": [1, 2, 3, 4], "clear": [1, 1, 1, 0]}
    legacy = {
        "format": "lonlat_v1",
        "pixels": [{"clear": 1}, {"clear": 1}, {"clear": 1}, {"clear": 0}],
    }
    conn = psycopg2.connect(_pg_url())
    try:
        cur = conn.cursor()
        cur.execute(
            f"""
            SELECT {SQL_LONLAT_CLEAR_FLAGS} FROM (VALUES (%s::jsonb)) AS t(pixel_data)
            """,
            (json.dumps({"format": "lonlat_columns_v1", "columns": cols}),),
        )
        columnar = cur.fetchone()[0]
        cur.execute(
            f"SELECT {SQL_LONLAT_CLEAR_FLAGS} FROM (VALUES (%s::jsonb)) AS t(pixel_data)",
            (json.dumps(legacy),),
        )
        legacy_flags = cur.fetchone()[0]
    finally:
        conn.close()
    assert clear_fraction_from_flags(columnar) == pytest.approx(0.75)
    assert clear_fraction_from_flags(legacy_flags) == pytest.approx(0.75)
