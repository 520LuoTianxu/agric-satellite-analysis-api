"""Decide whether a Sentinel-2 L2A DN still contains the +1000 BOA offset.

Earth Search ``sentinel-2-l2a`` COGs are often already harmonized (offset
removed) even when ``earthsearch:boa_offset_applied`` is false, while
``raster:bands`` still declares ``offset=-0.1``. Planetary Computer and
Earth Search ``sentinel-2-c1-l2a`` keep the original ESA DN, so those
sources still need ``-0.1`` when the processing baseline is 04.00 or later.

The Earth Search flag is trusted only when it is true. When it is false
and the baseline is 04.00 or later, compare a small red-band window with
the same scene on Planetary Computer, then on Collection 1. A median
difference near 1000 means Earth Search already removed the offset.
"""

from __future__ import annotations

import json
import re
import threading
import urllib.parse
import urllib.request
from typing import Any, Mapping

import numpy as np

_EARTH_SEARCH_L2A_ID = re.compile(r"^S2[A-D]_\d{1,2}[A-Z]{3}_\d{8}_\d+_L2A$")
_EARTH_SEARCH_C1_ID = re.compile(r"^S2[A-D]_T\d{1,2}[A-Z]{3}_\d{8}T\d{6}_L2A$")

_PC_STAC = "https://planetarycomputer.microsoft.com/api/stac/v1/search"
_ES_STAC = "https://earth-search.aws.element84.com/v1/search"
_PC_SIGN = "https://planetarycomputer.microsoft.com/api/sas/v1/sign"

_REMOVED_LO, _REMOVED_HI = 700.0, 1300.0
_PRESENT_LO, _PRESENT_HI = -200.0, 200.0

_cache: dict[str, bool | None] = {}
_cache_lock = threading.Lock()


def _as_mapping(value: Any) -> Mapping[str, Any]:
    return value if isinstance(value, Mapping) else {}


def item_properties(item: Any) -> Mapping[str, Any]:
    if isinstance(item, Mapping):
        return _as_mapping(item.get("properties"))
    return _as_mapping(getattr(item, "properties", {}) or {})


def item_id(item: Any) -> str:
    if isinstance(item, Mapping):
        return str(item.get("id") or "")
    return str(getattr(item, "id", "") or "")


def _asset_hrefs(item: Any) -> list[str]:
    if isinstance(item, Mapping):
        assets = item.get("assets") or {}
    else:
        assets = getattr(item, "assets", {}) or {}
    hrefs: list[str] = []
    if isinstance(assets, Mapping):
        values = assets.values()
    else:
        values = []
    for asset in values:
        if isinstance(asset, Mapping):
            href = asset.get("href")
        else:
            href = getattr(asset, "href", None)
        if href:
            hrefs.append(str(href))
    return hrefs


def classify_s2_source(item: Any) -> str:
    """Return earth_search_l2a, planetary_computer, earth_search_c1, or unknown."""
    sid = item_id(item)
    hrefs = " ".join(_asset_hrefs(item))
    if _EARTH_SEARCH_L2A_ID.match(sid) or "sentinel-cogs" in hrefs:
        return "earth_search_l2a"
    if "_MSIL2A_" in sid or "blob.core.windows.net" in hrefs:
        return "planetary_computer"
    if _EARTH_SEARCH_C1_ID.match(sid) or "sentinel-2-c1-l2a" in hrefs:
        return "earth_search_c1"
    return "unknown"


def boa_flag_true(properties: Mapping[str, Any]) -> bool:
    raw = properties.get("earthsearch:boa_offset_applied")
    if isinstance(raw, str):
        return raw.strip().lower() in {"true", "1", "yes"}
    return raw is True


def baseline_major(properties: Mapping[str, Any]) -> int | None:
    baseline = properties.get("s2:processing_baseline")
    if baseline is None:
        return None
    try:
        major = int(str(baseline).strip().split(".", 1)[0])
    except (TypeError, ValueError):
        return None
    if not 0 <= major <= 99:
        return None
    return major


def _representative_lonlat(geom: Mapping[str, Any] | None) -> tuple[float, float] | None:
    if not geom:
        return None
    coords = geom.get("coordinates")
    points: list[tuple[float, float]] = []

    def walk(node: Any) -> None:
        if (
            isinstance(node, (list, tuple))
            and len(node) >= 2
            and isinstance(node[0], (int, float))
            and isinstance(node[1], (int, float))
        ):
            points.append((float(node[0]), float(node[1])))
            return
        if isinstance(node, (list, tuple)):
            for child in node:
                walk(child)

    walk(coords)
    if not points:
        return None
    lon = sum(p[0] for p in points) / len(points)
    lat = sum(p[1] for p in points) / len(points)
    return lon, lat


def _post_json(url: str, body: dict[str, Any], timeout: float = 30.0) -> dict[str, Any]:
    req = urllib.request.Request(
        url,
        data=json.dumps(body).encode(),
        headers={"Content-Type": "application/json"},
    )
    with urllib.request.urlopen(req, timeout=timeout) as resp:
        return json.load(resp)


def _sign_pc(href: str) -> str:
    if "blob.core.windows.net" not in href:
        return href
    url = _PC_SIGN + "?" + urllib.parse.urlencode({"href": href})
    with urllib.request.urlopen(url, timeout=30) as resp:
        return str(json.load(resp)["href"])


def _red_href(feature: Mapping[str, Any]) -> str | None:
    assets = feature.get("assets") or {}
    for name in ("red", "B04"):
        asset = assets.get(name)
        if isinstance(asset, Mapping) and asset.get("href"):
            return str(asset["href"])
    return None


def _read_windows(href: str, lonlat: tuple[float, float] | None) -> list[np.ndarray]:
    import rasterio
    from rasterio.windows import Window
    from rasterio.warp import transform as warp_transform

    windows: list[np.ndarray] = []
    with rasterio.Env(GDAL_DISABLE_READDIR_ON_OPEN="EMPTY_DIR"):
        with rasterio.open(href) as src:
            centers: list[tuple[int, int]] = []
            if lonlat is not None:
                xs, ys = warp_transform("EPSG:4326", src.crs, [lonlat[0]], [lonlat[1]])
                row, col = src.index(xs[0], ys[0])
                centers.append((int(row), int(col)))
            for frac_r, frac_c in ((0.5, 0.5), (0.35, 0.35), (0.65, 0.65), (0.35, 0.65), (0.65, 0.35)):
                centers.append((int(src.height * frac_r), int(src.width * frac_c)))
            seen: set[tuple[int, int]] = set()
            for row, col in centers:
                key = (row // 32, col // 32)
                if key in seen:
                    continue
                seen.add(key)
                win = Window(max(0, col - 32), max(0, row - 32), 64, 64)
                windows.append(src.read(1, window=win).astype(np.int32))
    return windows


def _window_votes(left: list[np.ndarray], right: list[np.ndarray]) -> list[str]:
    votes: list[str] = []
    for a, b in zip(left, right):
        if a.shape != b.shape:
            continue
        both = (a > 0) & (b > 0)
        if int(both.sum()) < 80:
            continue
        diff = float(np.median(b[both].astype(np.float64) - a[both].astype(np.float64)))
        if _REMOVED_LO <= diff <= _REMOVED_HI:
            votes.append("removed")
        elif _PRESENT_LO <= diff <= _PRESENT_HI:
            votes.append("present")
    return votes


def _reference_features(day: str, tile: str, platform: str) -> list[tuple[str, Mapping[str, Any]]]:
    found: list[tuple[str, Mapping[str, Any]]] = []
    queries = (
        ("planetary_computer", _PC_STAC, {"s2:mgrs_tile": {"eq": tile}}),
        ("earth_search_c1", _ES_STAC, {"grid:code": {"eq": f"MGRS-{tile}"}}),
    )
    for source, url, query in queries:
        collections = ["sentinel-2-l2a"] if source == "planetary_computer" else ["sentinel-2-c1-l2a"]
        try:
            payload = _post_json(
                url,
                {
                    "collections": collections,
                    "datetime": f"{day}T00:00:00Z/{day}T23:59:59Z",
                    "query": query,
                    "limit": 20,
                },
            )
        except Exception:
            continue
        for feature in payload.get("features") or []:
            sid = str(feature.get("id") or "")
            if tile not in sid:
                continue
            if not sid.startswith(platform):
                continue
            found.append((source, feature))
    return found


def probe_earthsearch_offset_removed(
    item: Any,
    sample_geojson: Mapping[str, Any] | None = None,
) -> bool | None:
    """True if the Earth Search COG already had +1000 removed, False if not, None if unknown."""
    sid = item_id(item)
    with _cache_lock:
        if sid in _cache:
            return _cache[sid]

    props = item_properties(item)
    day = str(props.get("datetime") or "")[:10]
    tile = str(props.get("s2:mgrs_tile") or props.get("grid:code") or "")
    tile = tile.replace("MGRS-", "")
    platform = sid.split("_", 1)[0] if sid else ""
    red = None
    hrefs_item = item
    if isinstance(hrefs_item, Mapping):
        assets = hrefs_item.get("assets") or {}
    else:
        assets = getattr(hrefs_item, "assets", {}) or {}
    if isinstance(assets, Mapping):
        for name in ("red", "B04"):
            asset = assets.get(name)
            if isinstance(asset, Mapping) and asset.get("href"):
                red = str(asset["href"])
                break
            href = getattr(asset, "href", None) if asset is not None else None
            if href:
                red = str(href)
                break

    result: bool | None = None
    if day and tile and platform and red:
        lonlat = _representative_lonlat(sample_geojson)
        try:
            aws_windows = _read_windows(red, lonlat)
        except Exception:
            aws_windows = []
        votes: list[str] = []
        if aws_windows:
            for _source, feature in _reference_features(day, tile, platform):
                href = _red_href(feature)
                if not href:
                    continue
                try:
                    ref_windows = _read_windows(_sign_pc(href), lonlat)
                except Exception:
                    continue
                votes.extend(_window_votes(aws_windows, ref_windows))
                if votes and len(set(votes)) == 1 and len(votes) >= 2:
                    break
        if votes and len(set(votes)) == 1:
            result = votes[0] == "removed"

    with _cache_lock:
        _cache[sid] = result
    return result


def earthsearch_offset_already_removed(
    item: Any,
    sample_geojson: Mapping[str, Any] | None = None,
) -> bool | None:
    """Whether applying raster offset=-0.1 would double-subtract the BOA offset.

    Returns:
      True: do not subtract 0.1
      False: subtract the declared/baseline offset
      None: Earth Search flag is false and the pixels could not be checked
    """
    props = item_properties(item)
    source = classify_s2_source(item)
    major = baseline_major(props)

    if source in {"planetary_computer", "earth_search_c1"}:
        return False

    if source == "earth_search_l2a":
        if major is not None and major < 4:
            return True
        if boa_flag_true(props):
            return True
        if major is None:
            return None
        return probe_earthsearch_offset_removed(item, sample_geojson)

    # Unknown catalog: trust an explicit true flag only.
    if boa_flag_true(props):
        return True
    return False
