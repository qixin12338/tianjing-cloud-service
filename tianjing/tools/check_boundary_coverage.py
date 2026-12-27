import argparse
import json
import pathlib
import struct
from typing import Any

import numpy as np
import rasterio
from pyproj import CRS, Transformer
from shapely.geometry import MultiPolygon, Point, Polygon, box
from shapely.ops import transform as shapely_transform
from shapely.prepared import prep


def read_dbf_records(dbf_path: pathlib.Path, encoding: str = "utf-8") -> list[dict[str, str]]:
    if not dbf_path.exists():
        return []
    data = dbf_path.read_bytes()
    num_records, header_len, record_len = struct.unpack("<IHH", data[4:12])
    fields: list[tuple[str, int]] = []
    pos = 32
    while pos < header_len - 1 and data[pos] != 0x0D:
        raw_name = data[pos : pos + 11].split(b"\x00", 1)[0]
        field_name = raw_name.decode(encoding, errors="replace").strip()
        field_len = data[pos + 16]
        fields.append((field_name, field_len))
        pos += 32

    records: list[dict[str, str]] = []
    rec_start = header_len
    for i in range(num_records):
        rec = data[rec_start + i * record_len : rec_start + (i + 1) * record_len]
        if not rec or rec[0:1] == b"*":
            continue
        offset = 1
        row: dict[str, str] = {}
        for fname, flen in fields:
            val = rec[offset : offset + flen].decode(encoding, errors="replace").strip()
            row[fname] = val
            offset += flen
        records.append(row)
    return records


def read_shp_polygons(shp_path: pathlib.Path) -> list[Polygon | MultiPolygon]:
    data = shp_path.read_bytes()
    pos = 100
    geoms: list[Polygon | MultiPolygon] = []
    while pos + 8 <= len(data):
        _, content_words = struct.unpack(">2i", data[pos : pos + 8])
        content_len = content_words * 2
        content = data[pos + 8 : pos + 8 + content_len]
        pos += 8 + content_len
        shape_type = struct.unpack("<i", content[0:4])[0]
        if shape_type == 0:
            continue
        if shape_type not in (5, 15, 25):
            raise ValueError(f"Unsupported Shapefile shape type: {shape_type}")
        num_parts, num_points = struct.unpack("<2i", content[36:44])
        parts = list(struct.unpack(f"<{num_parts}i", content[44 : 44 + 4 * num_parts]))
        pts_offset = 44 + 4 * num_parts
        pts: list[tuple[float, float]] = []
        for idx in range(num_points):
            px, py = struct.unpack("<2d", content[pts_offset + idx * 16 : pts_offset + (idx + 1) * 16])
            pts.append((px, py))

        rings: list[list[tuple[float, float]]] = []
        for p_idx, start in enumerate(parts):
            end = parts[p_idx + 1] if p_idx + 1 < len(parts) else num_points
            rings.append(pts[start:end])

        if len(rings) == 1:
            geoms.append(Polygon(rings[0]))
        else:
            geoms.append(Polygon(rings[0], rings[1:]))
    return geoms


def read_source_crs(shp_path: pathlib.Path) -> tuple[CRS, str]:
    prj_path = shp_path.with_suffix(".prj")
    if prj_path.exists():
        wkt = prj_path.read_text(encoding="utf-8", errors="replace").strip()
        crs = CRS.from_wkt(wkt)
        epsg = crs.to_epsg()
        label = f"EPSG:{epsg}" if epsg else (crs.name or "CUSTOM_WKT")
        return crs, label
    return CRS.from_epsg(4490), "EPSG:4490"


def check_boundary_coverage(
    shp_path: str | pathlib.Path,
    cog_path: str | pathlib.Path,
    grid_n: int = 25,
    target_name: str = "容城县",
) -> dict[str, Any]:
    shp = pathlib.Path(shp_path)
    cog = pathlib.Path(cog_path)

    cpg_path = shp.with_suffix(".cpg")
    encoding = cpg_path.read_text(encoding="utf-8", errors="replace").strip() if cpg_path.exists() else "utf-8"
    records = read_dbf_records(shp.with_suffix(".dbf"), encoding=encoding)
    geoms = read_shp_polygons(shp)
    if not geoms:
        raise ValueError("Shapefile contains no polygon features")

    matched_idx = 0
    if records:
        for idx, rec in enumerate(records):
            if any(target_name in v for v in rec.values()):
                matched_idx = idx
                break

    src_geom = geoms[matched_idx]
    src_crs, src_crs_label = read_source_crs(shp)

    with rasterio.open(cog) as ds:
        dst_crs = ds.crs
        dst_crs_label = str(dst_crs) if dst_crs else "UNKNOWN"
        transformer = Transformer.from_crs(src_crs, dst_crs, always_xy=True)
        dst_geom = shapely_transform(transformer.transform, src_geom)
        if not dst_geom.is_valid:
            dst_geom = dst_geom.buffer(0)

        r_minx, r_miny, r_maxx, r_maxy = ds.bounds
        raster_box = box(r_minx, r_miny, r_maxx, r_maxy)
        g_minx, g_miny, g_maxx, g_maxy = dst_geom.bounds
        geom_box = box(g_minx, g_miny, g_maxx, g_maxy)

        bbox_intersects = bool(geom_box.intersects(raster_box))
        polygon_intersects = bool(dst_geom.intersects(raster_box))
        boundary_fully_inside_raster_bbox = bool(raster_box.contains(dst_geom))

        # Regular grid sampling inside boundary polygon
        prepared = prep(dst_geom)
        xs = np.linspace(g_minx, g_maxx, max(2, grid_n))
        ys = np.linspace(g_miny, g_maxy, max(2, grid_n))
        inside_pts: list[tuple[float, float]] = []
        for xv in xs:
            for yv in ys:
                if prepared.contains(Point(float(xv), float(yv))):
                    inside_pts.append((float(xv), float(yv)))

        def classify_points(points: list[tuple[float, float]]) -> tuple[int, int, int]:
            in_bounds: list[tuple[float, float]] = []
            outside_cnt = 0
            for px, py in points:
                if r_minx <= px <= r_maxx and r_miny <= py <= r_maxy:
                    in_bounds.append((px, py))
                else:
                    outside_cnt += 1

            valid_cnt = 0
            nodata_cnt = 0
            if in_bounds:
                if ds.count >= 4:
                    samples = list(ds.sample(in_bounds, indexes=[4]))
                    for s in samples:
                        if int(s[0]) > 0:
                            valid_cnt += 1
                        else:
                            nodata_cnt += 1
                else:
                    samples = list(ds.sample(in_bounds, indexes=[1], masked=True))
                    for s in samples:
                        if np.ma.is_masked(s[0]):
                            nodata_cnt += 1
                        else:
                            valid_cnt += 1
            return valid_cnt, outside_cnt, nodata_cnt

        sample_valid, sample_outside, sample_nodata = classify_points(inside_pts)
        sample_total = len(inside_pts)
        coverage_ratio = round(sample_valid / sample_total, 6) if sample_total > 0 else 0.0

        # Boundary ring vertices coverage
        ring_coords: list[tuple[float, float]] = []
        if isinstance(dst_geom, Polygon):
            ring_coords = [(float(c[0]), float(c[1])) for c in dst_geom.exterior.coords[:-1]]
        elif isinstance(dst_geom, MultiPolygon):
            for poly in dst_geom.geoms:
                ring_coords.extend((float(c[0]), float(c[1])) for c in poly.exterior.coords[:-1])

        v_valid, v_outside, v_nodata = classify_points(ring_coords)
        v_total = len(ring_coords)
        v_ratio = round(v_valid / v_total, 6) if v_total > 0 else 0.0

    return {
        "boundary_name": target_name,
        "feature_count": len(geoms),
        "matched_feature_index": matched_idx,
        "source_crs": src_crs_label,
        "raster_crs": dst_crs_label,
        "grid_n": grid_n,
        "bbox_intersects": bbox_intersects,
        "polygon_intersects": polygon_intersects,
        "boundary_fully_inside_raster_bbox": boundary_fully_inside_raster_bbox,
        "sample_total": sample_total,
        "sample_valid": sample_valid,
        "sample_outside_raster": sample_outside,
        "sample_masked_nodata": sample_nodata,
        "coverage_ratio": coverage_ratio,
        "boundary_vertex_total": v_total,
        "boundary_vertex_valid": v_valid,
        "boundary_vertex_outside": v_outside,
        "boundary_vertex_masked_nodata": v_nodata,
        "boundary_vertex_ratio": v_ratio,
        "limitations": [
            "仅核对几何范围与栅格有效像元掩膜覆盖，不代表配准精度",
            "严禁从覆盖比例推断配准精度、几何误差或正式业务统计",
            "采样受网格密度与重投影近似影响，边界未作业务核准",
        ],
    }


def main() -> None:
    parser = argparse.ArgumentParser(description="只读核对县界 Shapefile 与 COG 栅格有效像元覆盖（仅输出汇总，不含坐标序列）")
    parser.add_argument("--shp", required=True, help="县界 .shp 路径（只读）")
    parser.add_argument("--cog", required=True, help="COG .tif 路径（只读）")
    parser.add_argument("--grid", type=int, default=25, help="规则采样网格密度 N x N")
    parser.add_argument("--name", default="容城县", help="目标县界名称")
    args = parser.parse_args()

    summary = check_boundary_coverage(args.shp, args.cog, grid_n=args.grid, target_name=args.name)
    print(json.dumps(summary, ensure_ascii=False, indent=2))


if __name__ == "__main__":
    main()
