#!/usr/bin/env python3
"""
Offline converter for Rongcheng County boundary Shapefile (EPSG:4490 -> EPSG:4326 GeoJSON).

Constraints:
- Preserves all original vertices without simplification.
- Enforces single valid hole-free Polygon named '容城县' in EPSG:4490.
- Atomically writes output to .local-imagery/county.geojson.
- Only for local imagery preview; boundary version and registration are unverified.
"""

from __future__ import annotations

import argparse
import hashlib
import json
import os
import tempfile
from pathlib import Path
from typing import Any

import geopandas as gpd
from pyproj import Transformer

EXPECTED_NAME = "容城县"
EXPECTED_SOURCE_CRS = "EPSG:4490"
# Reasonable geographic bounding box for Rongcheng County area (lon, lat)
RONGCHENG_SANITY_BBOX = (114.0, 37.5, 118.0, 41.0)


def prepare_county_boundary(
    input_shp: str | Path,
    output_geojson: str | Path = Path(".local-imagery") / "county.geojson",
) -> dict[str, Any]:
    shp_path = Path(input_shp)
    if not shp_path.exists():
        raise FileNotFoundError(f"输入边界文件不存在: {shp_path}")

    gdf = gpd.read_file(shp_path)
    if len(gdf) != 1:
        raise ValueError(f"边界文件必须仅包含 1 个要素，当前为 {len(gdf)} 个")

    if gdf.crs is None or gdf.crs.to_epsg() != 4490:
        raise ValueError(f"源坐标系必须为 EPSG:4490，当前为 {gdf.crs}")

    if "name" not in gdf.columns:
        raise ValueError("边界属性缺少 name 字段")

    row = gdf.iloc[0]
    county_name = str(row["name"]).strip()
    if county_name != EXPECTED_NAME:
        raise ValueError(f"县名必须为 '{EXPECTED_NAME}'，当前为 '{county_name}'")

    geom = row.geometry
    if geom is None or geom.is_empty:
        raise ValueError("边界几何为空")
    if geom.geom_type != "Polygon":
        raise ValueError(f"仅支持单一 Polygon 面，当前为 {geom.geom_type}")
    if len(geom.interiors) > 0:
        raise ValueError(f"仅支持无洞简单面，当前包含 {len(geom.interiors)} 个内洞")
    if not geom.is_valid:
        raise ValueError("边界几何拓扑无效（存在自交或退化）")

    transformer = Transformer.from_crs(EXPECTED_SOURCE_CRS, "EPSG:4326", always_xy=True)
    ring_coords: list[list[float]] = []
    min_lon = float("inf")
    min_lat = float("inf")
    max_lon = float("-inf")
    max_lat = float("-inf")

    for coord in geom.exterior.coords:
        x, y = coord[0], coord[1]
        lon, lat = transformer.transform(x, y)
        lon_f = float(lon)
        lat_f = float(lat)
        if not (
            RONGCHENG_SANITY_BBOX[0] <= lon_f <= RONGCHENG_SANITY_BBOX[2]
            and RONGCHENG_SANITY_BBOX[1] <= lat_f <= RONGCHENG_SANITY_BBOX[3]
        ):
            raise ValueError(f"转换后坐标超出合理经纬度范围或轴序错误: ({lon_f}, {lat_f})")
        min_lon = min(min_lon, lon_f)
        min_lat = min(min_lat, lat_f)
        max_lon = max(max_lon, lon_f)
        max_lat = max(max_lat, lat_f)
        ring_coords.append([lon_f, lat_f])

    if len(ring_coords) < 4 or ring_coords[0] != ring_coords[-1]:
        raise ValueError("边界外环未形成有效闭环")

    bbox = [min_lon, min_lat, max_lon, max_lat]
    feature = {
        "type": "Feature",
        "bbox": bbox,
        "properties": {
            "name": EXPECTED_NAME,
            "sourceCrs": EXPECTED_SOURCE_CRS,
        },
        "geometry": {
            "type": "Polygon",
            "coordinates": [ring_coords],
        },
    }

    out_path = Path(output_geojson)
    out_path.parent.mkdir(parents=True, exist_ok=True)
    payload_bytes = (json.dumps(feature, ensure_ascii=False, separators=(",", ":")) + "\n").encode("utf-8")
    sha256 = hashlib.sha256(payload_bytes).hexdigest()

    fd, tmp_name = tempfile.mkstemp(prefix=".county_", suffix=".tmp", dir=str(out_path.parent))
    try:
        with os.fdopen(fd, "wb") as f:
            f.write(payload_bytes)
            f.flush()
            os.fsync(f.fileno())
        os.replace(tmp_name, out_path)
    except Exception:
        if os.path.exists(tmp_name):
            os.unlink(tmp_name)
        raise

    return {
        "output": str(out_path),
        "name": EXPECTED_NAME,
        "sourceCrs": EXPECTED_SOURCE_CRS,
        "targetCrs": "EPSG:4326",
        "bbox": bbox,
        "vertex_count": len(ring_coords),
        "bytes": len(payload_bytes),
        "sha256": sha256,
    }


def main() -> None:
    parser = argparse.ArgumentParser(description="Convert local county Shapefile to .local-imagery/county.geojson")
    parser.add_argument("--input", default=r"D:\AI项目\shp\县.shp", help="Input Shapefile path")
    parser.add_argument("--output", default=r".local-imagery\county.geojson", help="Output GeoJSON path")
    args = parser.parse_args()
    summary = prepare_county_boundary(args.input, args.output)
    print(json.dumps(summary, ensure_ascii=False, indent=2))


if __name__ == "__main__":
    main()
