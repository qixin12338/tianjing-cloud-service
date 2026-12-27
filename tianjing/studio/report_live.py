"""Single-concurrency live verification runner for report_tasks.py."""
from __future__ import annotations

import json
import os
from pathlib import Path
from tempfile import TemporaryDirectory
import time
from typing import Any

import numpy as np
import rasterio
from rasterio.transform import from_bounds

import report_tasks

HERE = Path(__file__).resolve().parent
REPORT_JSON = HERE / "report_live.json"


def _atomic_write_json(path: Path, data: dict[str, Any]) -> None:
    tmp = path.with_suffix(".json.tmp")
    tmp.write_text(json.dumps(data, ensure_ascii=False, indent=2), encoding="utf-8")
    os.replace(tmp, path)


def _make_synthetic_inputs(scratch: Path) -> tuple[Path, Path, Path, Path, Path]:
    src = scratch / "synthetic_src.tif"
    envi_dat = scratch / "synthetic_wl.dat"
    envi_hdr = scratch / "synthetic_wl.hdr"
    sec = scratch / "synthetic_sec.tif"
    vec = scratch / "synthetic_vec.geojson"
    dsr = scratch / "synthetic.dsr"

    rng = np.random.default_rng(42)
    data1 = rng.integers(100, 3000, size=(4, 16, 16), dtype=np.uint16)
    data2 = rng.integers(100, 3000, size=(4, 16, 16), dtype=np.uint16)
    with rasterio.open(
        src,
        "w",
        driver="GTiff",
        width=16,
        height=16,
        count=4,
        dtype="uint16",
        crs="EPSG:4326",
        transform=from_bounds(115.80, 39.00, 115.90, 39.10, 16, 16),
    ) as dst:
        dst.write(data1)

    # ENVI BSQ with proper wavelengths metadata for QUAC / QuerySpectralIndices / RasterMetadataItem
    data1.tofile(envi_dat)
    envi_hdr.write_text(
        "ENVI\n"
        "description = { synthetic multispectral }\n"
        "samples = 16\n"
        "lines = 16\n"
        "bands = 4\n"
        "header offset = 0\n"
        "file type = ENVI Standard\n"
        "data type = 12\n"
        "interleave = bsq\n"
        "byte order = 0\n"
        "map info = {Geographic Lat/Lon, 1.0, 1.0, 115.80, 39.10, 0.00625, 0.00625, WGS-84, units=Degrees}\n"
        "wavelength units = Micrometers\n"
        "wavelength = {0.48, 0.56, 0.66, 0.84}\n",
        encoding="utf-8",
    )

    with rasterio.open(
        sec,
        "w",
        driver="GTiff",
        width=16,
        height=16,
        count=4,
        dtype="uint16",
        crs="EPSG:4326",
        transform=from_bounds(115.85, 39.02, 115.95, 39.12, 16, 16),
    ) as dst:
        dst.write(data2)

    geojson = {
        "type": "FeatureCollection",
        "features": [
            {
                "type": "Feature",
                "properties": {"CLASS_NAME": "A", "class": "A", "id": 1},
                "geometry": {
                    "type": "Polygon",
                    "coordinates": [[[115.82, 39.02], [115.86, 39.02], [115.86, 39.06], [115.82, 39.06], [115.82, 39.02]]],
                },
            },
            {
                "type": "Feature",
                "properties": {"CLASS_NAME": "B", "class": "B", "id": 2},
                "geometry": {
                    "type": "Polygon",
                    "coordinates": [[[115.86, 39.06], [115.89, 39.06], [115.89, 39.09], [115.86, 39.09], [115.86, 39.06]]],
                },
            },
        ],
    }
    vec.write_text(json.dumps(geojson, ensure_ascii=False), encoding="utf-8")

    # Genuine ENVI Density Slice Range File (.dsr)
    dsr.write_text(
        "ENVI Density Slice Range File\n"
        "               0.00000000            1000.00000000    0  128  255\n"
        "            1000.00000000            3000.00000000  255  128    0\n",
        encoding="utf-8",
    )
    return src, envi_dat, sec, vec, dsr


def _sample_params(name: str) -> dict[str, Any]:
    if name == "ConvertGeographicToMapCoordinates":
        return {"INPUT_COORDINATE": [115.85, 39.05]}
    if name == "ConvertMapToGeographicCoordinates":
        return {"INPUT_COORDINATE": [115.85, 39.05]}
    if name == "ConvertMapToPixelCoordinates":
        return {"INPUT_COORDINATE": [115.85, 39.05]}
    if name == "ConvertPixelToMapCoordinates":
        return {"INPUT_COORDINATE": [2.0, 2.0]}
    if name == "CreateSubrectsFromDistance":
        return {"TILE_DISTANCE": 2.0, "DISTANCE_UNITS": "Km"}
    if name == "CreateSubrectsFromPixels":
        return {"NUMBER_OF_X_PIXELS": 8, "NUMBER_OF_Y_PIXELS": 8, "NCOLUMNS": 16, "NROWS": 16}
    if name == "CreateSubrectsFromTileCount":
        return {"NUMBER_OF_X_TILES": 2, "NUMBER_OF_Y_TILES": 2, "NCOLUMNS": 16, "NROWS": 16}
    if name == "DirectionalKernel":
        return {"KERNEL_SIZE": [3, 3], "ANGLE": 45.0}
    if name in ("GaussianHighPassKernel", "GaussianLowPassKernel", "HighPassKernel", "LaplacianKernel", "LowPassKernel"):
        return {"KERNEL_SIZE": [3, 3]}
    if name == "ExtractColumnFromArray":
        return {"INPUT_ARRAY": [[1.0, 2.0, 3.0], [4.0, 5.0, 6.0]], "INDEX": 1}
    if name == "ExtractRowFromArray":
        return {"INPUT_ARRAY": [[1.0, 2.0, 3.0], [4.0, 5.0, 6.0]], "INDEX": 1}
    if name == "GenerateIndexArray":
        return {"N_ELEMENTS": 5, "MIN": 0.0, "MAX": 4.0}
    if name == "GetColorTable":
        return {"COLOR_TABLE_NAME": "Rainbow", "REVERSE_COLOR_TABLE": False}
    if name == "RasterMetadataItem":
        return {"KEY": "wavelength"}
    if name == "RasterStatistics":
        return {"COMPUTE_COVARIANCE": True, "COMPUTE_HISTOGRAMS": True}
    return {}


def main() -> None:
    items = report_tasks.catalog()
    results: dict[str, dict[str, Any]] = {}
    if REPORT_JSON.is_file():
        try:
            existing = json.loads(REPORT_JSON.read_text(encoding="utf-8"))
            if isinstance(existing, dict):
                results = existing
        except ValueError:
            results = {}

    import sys
    only_failed = "--only-failed" in sys.argv
    with TemporaryDirectory(prefix="tj_report_live_") as td:
        scratch = Path(td)
        src, envi_dat, sec, vec, dsr = _make_synthetic_inputs(scratch)
        outdir = scratch / "out"
        outdir.mkdir(parents=True, exist_ok=True)

        for item in items:
            name = item["name"]
            if only_failed and results.get(name, {}).get("status") == "passed":
                continue
            t0 = time.monotonic()
            params = _sample_params(name)
            task_out = outdir / name
            if name in ("CalculateQUACGainOffset", "QuerySpectralIndices", "RasterMetadataItem"):
                use_src = envi_dat
            elif name in (
                "CreateSubrectsFromPixels", "CreateSubrectsFromTileCount",
                "DirectionalKernel", "GaussianHighPassKernel", "GaussianLowPassKernel",
                "HighPassKernel", "LaplacianKernel", "LowPassKernel",
                "ExtractColumnFromArray", "ExtractRowFromArray",
                "GenerateIndexArray", "GetColorTable", "GetVersion", "GetColorSlices",
            ):
                use_src = None
            else:
                use_src = src
            use_sec = sec if name in (
                "CalculateGridDefinitionFromRasterIntersection",
                "CalculateGridDefinitionFromRasterUnion",
            ) else None
            use_vec = (
                dsr if name == "GetColorSlices"
                else (vec if name == "TrainingClassificationStatistics" else None)
            )
            try:
                res = report_tasks.execute(
                    name,
                    use_src,
                    task_out,
                    params=params,
                    secondary=use_sec,
                    vector=use_vec,
                )
                keys = sorted((res.get("outputParameters") or {}).keys())
                nfiles = len(res.get("files") or [])
                entry = {
                    "status": "passed",
                    "detail": f"输出字段={keys}, 附件={nfiles}",
                    "seconds": round(time.monotonic() - t0, 2),
                }
            except Exception as exc:
                msg = str(exc)
                status = "blocked" if any(k in msg for k in ("许可", "wavelength", "传感器", "dsr", "不支持")) else "failed"
                entry = {
                    "status": status,
                    "detail": msg[:280],
                    "seconds": round(time.monotonic() - t0, 2),
                }
            results[name] = entry
            _atomic_write_json(REPORT_JSON, results)
            print(f"[{entry['status'].upper():7s}] {name} ({entry['seconds']}s): {entry['detail']}", flush=True)

    counts = {"passed": 0, "failed": 0, "blocked": 0}
    for v in results.values():
        counts[v["status"]] = counts.get(v["status"], 0) + 1
    print(f"SUMMARY: total={len(results)} passed={counts['passed']} failed={counts['failed']} blocked={counts['blocked']}", flush=True)


if __name__ == "__main__":
    main()
