"""Single-concurrency live runner for ENVI vector/ROI/pointcloud/conversion tasks."""
from __future__ import annotations

import json
import os
from pathlib import Path
import sys
from tempfile import TemporaryDirectory
import time

import geopandas as gpd
import numpy as np
import rasterio
from rasterio.transform import from_bounds
from shapely.geometry import Polygon

HERE = Path(__file__).resolve().parent
sys.path.insert(0, str(HERE))

import vector_tasks

OUT_JSON = HERE / "vector_live.json"


def _atomic_write(data: dict) -> None:
    tmp = OUT_JSON.with_suffix(".tmp")
    tmp.write_text(json.dumps(data, ensure_ascii=False, indent=2), encoding="utf-8")
    tmp.replace(OUT_JSON)


def _make_fixtures(root: Path) -> dict[str, Path]:
    transform = from_bounds(115.8, 39.0, 115.85, 39.05, 32, 32)
    cls_dat = root / "cls_envi.dat"
    cls_hdr = root / "cls_envi.hdr"
    arr = np.ones((1, 32, 32), dtype=np.uint8)
    arr[0, 16:, :] = 2
    arr.tofile(cls_dat)
    cls_hdr.write_text(
        "ENVI\n"
        "samples = 32\n"
        "lines = 32\n"
        "bands = 1\n"
        "header offset = 0\n"
        "file type = ENVI Classification\n"
        "data type = 1\n"
        "interleave = bsq\n"
        "byte order = 0\n"
        "map info = {Geographic Lat/Lon, 1, 1, 115.8, 39.05, 0.0015625, 0.0015625, WGS-84, units=Degrees}\n"
        "classes = 3\n"
        "class lookup = {0, 0, 0, 255, 0, 0, 0, 255, 0}\n"
        "class names = {Unclassified, ClassA, ClassB}\n",
        encoding="utf-8",
    )
    cls_tif = cls_dat

    rgb_tif = root / "rgb.tif"
    rgb = np.full((3, 32, 32), 120, dtype=np.uint8)
    rgb[0, :16, :] = 200
    rgb[1, 16:, :] = 200
    with rasterio.open(
        rgb_tif, "w", driver="GTiff", height=32, width=32, count=3,
        dtype="uint8", crs="EPSG:4326", transform=transform,
    ) as dst:
        dst.write(rgb)

    gdf = gpd.GeoDataFrame(
        [
            {"CODE": "1", "NAME": "A", "VALUE": 10.0, "geometry": Polygon([(115.805, 39.005), (115.820, 39.005), (115.820, 39.020), (115.805, 39.020)])},
            {"CODE": "2", "NAME": "B", "VALUE": 20.0, "geometry": Polygon([(115.825, 39.025), (115.845, 39.025), (115.845, 39.045), (115.825, 39.045)])},
        ],
        crs="EPSG:4326",
    )
    shp = root / "sample.shp"
    gdf.to_file(shp)
    geojson = root / "sample.geojson"
    gdf.to_file(geojson, driver="GeoJSON")
    envi_gpkg = Path(r"D:\Harris\ENVI56\data\geopackage\simple_sewer_features.gpkg")
    gpkg = root / "sample.gpkg"
    if envi_gpkg.is_file():
        import shutil
        shutil.copy2(envi_gpkg, gpkg)
    else:
        gdf.to_file(gpkg, driver="GPKG", layer="parcels")

    ascii_txt = root / "points.txt"
    ascii_txt.write_text(
        "115.81 39.01\n115.82 39.01\n115.82 39.02\n115.81 39.02\n115.81 39.01\n",
        encoding="utf-8",
    )
    return {
        "cls": cls_tif,
        "rgb": rgb_tif,
        "shp": shp,
        "geojson": geojson,
        "gpkg": gpkg,
        "ascii": ascii_txt,
    }


def main() -> None:
    results: dict[str, dict] = {}
    items = vector_tasks.catalog()
    with TemporaryDirectory(prefix="tj_veclive_") as tmp:
        root = Path(tmp)
        fix = _make_fixtures(root)
        generated_roi: Path | None = None
        generated_efc: Path | None = None

        # Run prerequisite tasks first so ROI/EFC fixtures exist for downstream tasks
        order = sorted(
            items,
            key=lambda x: (
                0 if x["name"] in ("ClassificationToPolygonROI", "VectorToFeatureCount") else 1,
                x["name"],
            ),
        )

        for item in order:
            name = item["name"]
            out_dir = root / f"out_{name}"
            out_dir.mkdir(parents=True, exist_ok=True)
            t0 = time.monotonic()

            try:
                params: dict = {}
                src: Path | None = None
                sec: Path | None = None
                vec: Path | None = None

                if name in ("ClassificationToPixelROI", "ClassificationToPolygonROI", "ClassificationToShapefile"):
                    src = fix["cls"]
                elif name == "ImageThresholdToROI":
                    src = fix["rgb"]
                    params = {"THRESHOLD": [[150.0, 255.0, 0]], "ROI_NAME": ["High"], "ROI_COLOR": [[255, 0, 0]]}
                elif name in ("FilterVector", "SmoothVector", "VectorRecordsToBoundingBox", "VectorRecordsToCentroid", "VectorRecordsToROI", "VectorRecordsToSeparateROI", "ReprojectVector"):
                    vec = fix["shp"]
                    if name == "FilterVector":
                        params = {"MINIMUM_VALUE": 0.0, "MAXIMUM_VALUE": 100.0}
                    elif name == "SmoothVector":
                        params = {"SMOOTH_FACTOR": 1.0}
                elif name == "VectorAttributeToROIs":
                    vec = fix["shp"]
                    params = {"ATTRIBUTE_NAME": "NAME", "ATTRIBUTE_VALUE": "A"}
                elif name == "CreateSubrectsFromVector":
                    sec = fix["rgb"]
                    vec = fix["shp"]
                elif name == "VectorToFeatureCount":
                    sec = fix["rgb"]
                    vec = fix["shp"]
                    params = {"ATTRIBUTE_FEATURE_NAME": "NAME"}
                elif name in ("ROIToGeoJSON", "ExtractROIsFromFile"):
                    if not generated_roi:
                        raise RuntimeError("缺少前置 ROI 样本")
                    vec = generated_roi
                elif name == "ROIStatistics":
                    if not generated_roi:
                        raise RuntimeError("缺少前置 ROI 样本")
                    sec = fix["rgb"]
                    vec = generated_roi
                elif name == "CreateSubrectsFromROI":
                    if not generated_roi:
                        raise RuntimeError("缺少前置 ROI 样本")
                    sec = fix["rgb"]
                    vec = generated_roi
                elif name in ("GeoJSONToROI", "ExtractGeoJSONFromFile"):
                    vec = fix["geojson"]
                elif name in ("ASCIIToROI", "ASCIIToVector"):
                    vec = fix["ascii"]
                    params = {"DATA_COLUMNS": [0, 1], "LINES_TO_SKIP": 0, "GEOMETRY_TYPE": "Polygon"}
                elif name == "GeoPackageToShapefile":
                    vec = fix["gpkg"]
                    params = {}
                elif name == "FeatureCountToROI":
                    if not generated_efc:
                        raise RuntimeError("缺少前置 EFC 样本")
                    vec = generated_efc
                else:
                    raise RuntimeError("未配置测试夹具")

                res = vector_tasks.execute(name, src, out_dir, params, secondary=sec, vector=vec)
                files = res.get("files") or []
                if name == "ClassificationToPolygonROI":
                    generated_roi = next((p for p in files if p.suffix.lower() == ".xml"), None)
                elif name == "VectorToFeatureCount":
                    generated_efc = next((p for p in files if p.suffix.lower() == ".efc"), None)

                results[name] = {
                    "status": "passed",
                    "detail": res.get("summary", "ok"),
                    "seconds": round(time.monotonic() - t0, 3),
                }
            except RuntimeError as exc:
                results[name] = {
                    "status": "blocked",
                    "detail": str(exc),
                    "seconds": round(time.monotonic() - t0, 3),
                }
            except Exception as exc:
                msg = str(exc)
                status = "blocked" if "许可" in msg else "failed"
                results[name] = {
                    "status": status,
                    "detail": msg[:300],
                    "seconds": round(time.monotonic() - t0, 3),
                }
            _atomic_write(results)
            print(f"[{results[name]['status']}] {name} ({results[name]['seconds']}s): {results[name]['detail']}", flush=True)


if __name__ == "__main__":
    main()
