"""Prepare vector datasets (GeoJSON/SHP/GPKG) as safe EPSG:4326 layer.geojson."""
from __future__ import annotations

import json
import math
from pathlib import Path
from typing import Any

import geopandas as gpd
import pyproj
import shapely

SUPPORTED_EXTS = frozenset({".geojson", ".json", ".shp", ".gpkg"})
MAX_SOURCE_BYTES = 100 * 1024 * 1024   # 100 MiB
MAX_OUTPUT_BYTES = 100 * 1024 * 1024   # 100 MiB
MAX_FEATURES = 100_000


def _sanitize_value(val: Any) -> Any:
    if val is None or isinstance(val, (bool, int, str)):
        return val
    if isinstance(val, float):
        return val if math.isfinite(val) else None
    if hasattr(val, "item"):
        try:
            return _sanitize_value(val.item())
        except Exception:
            pass
    if hasattr(val, "isoformat"):
        return val.isoformat()
    return str(val)


def prepare(source: Path, folder: Path) -> dict[str, Any]:
    src = Path(source)
    dst_dir = Path(folder)

    if src.is_symlink() or not src.is_file():
        raise ValueError("输入矢量文件无效或为符号链接")
    ext = src.suffix.lower()
    if ext not in SUPPORTED_EXTS:
        raise ValueError("仅支持 GeoJSON、SHP 或 GPKG 矢量格式")
    size = src.stat().st_size
    if size <= 0:
        raise ValueError("输入矢量文件为空")
    if size > MAX_SOURCE_BYTES:
        raise ValueError("输入矢量文件超过 100 MiB 上限")

    if dst_dir.exists():
        if not dst_dir.is_dir() or dst_dir.is_symlink():
            raise ValueError("目标目录无效或为符号链接")
        if any(dst_dir.iterdir()):
            raise ValueError("目标输出目录必须为空")
    else:
        dst_dir.mkdir(parents=True, exist_ok=True)

    # Read vector via geopandas/pyogrio
    try:
        gdf = gpd.read_file(src)
    except Exception as exc:
        raise ValueError("无法读取矢量文件，请检查格式与配套文件完整性") from exc

    if gdf.empty:
        raise ValueError("矢量文件不包含任何要素")

    # Drop null / empty geometries
    gdf = gdf.loc[gdf.geometry.notna() & ~gdf.geometry.is_empty].copy()
    if gdf.empty:
        raise ValueError("矢量文件不包含有效几何要素")
    if len(gdf) > MAX_FEATURES:
        raise ValueError(f"矢量要素数量超过上限（最多 {MAX_FEATURES} 条）")

    # Ensure EPSG:4326
    wgs84 = pyproj.CRS.from_epsg(4326)
    if gdf.crs is None:
        tb = gdf.total_bounds
        if (
            len(tb) == 4
            and all(math.isfinite(float(v)) for v in tb)
            and -180.0 <= tb[0] <= 180.0
            and -180.0 <= tb[2] <= 180.0
            and -90.0 <= tb[1] <= 90.0
            and -90.0 <= tb[3] <= 90.0
        ):
            gdf = gdf.set_crs(wgs84)
        else:
            raise ValueError("矢量文件缺少坐标系定义且坐标超出经纬度范围")
    else:
        src_crs = pyproj.CRS.from_user_input(gdf.crs)
        if not src_crs.equals(wgs84):
            try:
                gdf = gdf.to_crs(wgs84)
            except Exception as exc:
                raise ValueError("矢量坐标系转换至 EPSG:4326 失败") from exc

    tb = [float(v) for v in gdf.total_bounds]
    if (
        len(tb) != 4
        or not all(math.isfinite(v) for v in tb)
        or tb[0] < -180.001
        or tb[2] > 180.001
        or tb[1] < -90.001
        or tb[3] > 90.001
    ):
        raise ValueError("转换后的矢量经纬度范围无效")
    bounds = [
        round(max(-180.0, tb[0]), 7),
        round(max(-90.0, tb[1]), 7),
        round(min(180.0, tb[2]), 7),
        round(min(90.0, tb[3]), 7),
    ]

    prop_cols = [c for c in gdf.columns if c != gdf.geometry.name]
    geom_counts: dict[str, int] = {}
    features: list[dict[str, Any]] = []
    for _, row in gdf.iterrows():
        geom = row.geometry
        gtype = str(geom.geom_type)
        geom_counts[gtype] = geom_counts.get(gtype, 0) + 1
        props = {str(col): _sanitize_value(row[col]) for col in prop_cols}
        features.append({
            "type": "Feature",
            "geometry": json.loads(shapely.to_geojson(geom)),
            "properties": props,
        })

    fc = {"type": "FeatureCollection", "features": features}
    payload = json.dumps(fc, ensure_ascii=False, allow_nan=False).encode("utf-8")
    if len(payload) > MAX_OUTPUT_BYTES:
        raise ValueError("输出 layer.geojson 超过 100 MiB 上限")

    out_path = dst_dir / "layer.geojson"
    out_path.write_bytes(payload)

    type_desc = "、".join(f"{k} {v} 个" for k, v in sorted(geom_counts.items()))
    summary = f"已转换为 EPSG:4326 layer.geojson，共 {len(features)} 个要素（{type_desc}）"
    return {
        "filename": "layer.geojson",
        "bounds": bounds,
        "summary": summary,
    }
