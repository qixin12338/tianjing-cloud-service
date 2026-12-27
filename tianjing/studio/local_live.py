"""Single-concurrency live verification runner for local_tasks.py."""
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

import local_tasks

HERE = Path(__file__).resolve().parent
REPORT_JSON = HERE / "local_live.json"


def _atomic_write_json(path: Path, data: dict[str, Any]) -> None:
    tmp = path.with_suffix(".json.tmp")
    tmp.write_text(json.dumps(data, ensure_ascii=False, indent=2), encoding="utf-8")
    os.replace(tmp, path)


def _make_inputs(scratch: Path) -> tuple[Path, Path, Path]:
    s1 = scratch / "scene1.tif"
    s2 = scratch / "scene2.tif"
    osm = scratch / "fallback.osm"

    rng = np.random.default_rng(7)
    for p, offset in ((s1, 0.0), (s2, 0.02)):
        arr = rng.integers(50, 1000, size=(3, 16, 16), dtype=np.uint16)
        with rasterio.open(
            p,
            "w",
            driver="GTiff",
            width=16,
            height=16,
            count=3,
            dtype="uint16",
            crs="EPSG:4326",
            transform=from_bounds(115.80 + offset, 39.00, 115.90 + offset, 39.10, 16, 16),
        ) as dst:
            dst.write(arr)

    osm.write_text(
        '<?xml version="1.0" encoding="UTF-8"?>\n'
        '<osm version="0.6">\n'
        '  <node id="1" lat="39.045" lon="115.865"><tag k="amenity" v="school"/></node>\n'
        '  <node id="2" lat="39.046" lon="115.866"/>\n'
        '  <node id="3" lat="39.047" lon="115.867"/>\n'
        '  <way id="10">\n'
        '    <nd ref="1"/><nd ref="2"/><nd ref="3"/>\n'
        '    <tag k="highway" v="residential"/>\n'
        '  </way>\n'
        '</osm>\n',
        encoding="utf-8",
    )
    return s1, s2, osm


def main() -> None:
    results: dict[str, dict[str, Any]] = {}
    with TemporaryDirectory(prefix="tj_local_live_") as td:
        scratch = Path(td)
        s1, s2, osm = _make_inputs(scratch)
        outdir = scratch / "out"
        outdir.mkdir()

        # 1. RunTask (controlled whitelisted tasks: GetVersion + LowPassKernel + reject non-whitelisted)
        t0 = time.monotonic()
        try:
            r1 = local_tasks.execute("RunTask", None, outdir / "runtask_ver", {"task_name": "GetVersion"})
            r2 = local_tasks.execute("RunTask", None, outdir / "runtask_kern", {"task_name": "LowPassKernel", "task_params": {"KERNEL_SIZE": [3, 3]}})
            rejected = False
            try:
                local_tasks.execute("RunTask", None, outdir / "runtask_bad", {"task_name": "NotAllowedTask"})
            except ValueError:
                rejected = True
            if not rejected:
                raise RuntimeError("非白名单任务未被拒绝")
            results["RunTask"] = {
                "status": "alternative",
                "detail": f"受控白名单通过: {r1['delegated_task']}, {r2['delegated_task']}; 非白名单已拒绝",
                "seconds": round(time.monotonic() - t0, 2),
            }
        except Exception as exc:
            results["RunTask"] = {
                "status": "failed",
                "detail": f"{type(exc).__name__}: {str(exc)[:260]}",
                "seconds": round(time.monotonic() - t0, 2),
            }
        _atomic_write_json(REPORT_JSON, results)
        print("RunTask", results["RunTask"], flush=True)

        # 2. ExportLayersToTIFFDuBatch (alternative via genuine ExportRasterToTIFF per scene)
        t0 = time.monotonic()
        try:
            r = local_tasks.execute("ExportLayersToTIFFDuBatch", s1, outdir / "export_batch", {}, secondary=s2)
            results["ExportLayersToTIFFDuBatch"] = {
                "status": "alternative",
                "detail": f"{r['summary']} 维度={r['dimensions']}",
                "seconds": round(time.monotonic() - t0, 2),
            }
        except Exception as exc:
            results["ExportLayersToTIFFDuBatch"] = {
                "status": "failed",
                "detail": f"{type(exc).__name__}: {str(exc)[:260]}",
                "seconds": round(time.monotonic() - t0, 2),
            }
        _atomic_write_json(REPORT_JSON, results)
        print("ExportLayersToTIFFDuBatch", results["ExportLayersToTIFFDuBatch"], flush=True)

        # 3. DownloadOSMVectors (try public small bbox first; fallback to local OSM XML -> GeoJSON)
        t0 = time.monotonic()
        try:
            try:
                r = local_tasks.execute("DownloadOSMVectors", None, outdir / "osm_pub", {"bbox": "115.86,39.04,115.87,39.05"})
                results["DownloadOSMVectors"] = {
                    "status": "alternative",
                    "detail": f"公开小范围 Overpass 下载成功（不上传用户文件）：要素数={r['feature_count']}",
                    "seconds": round(time.monotonic() - t0, 2),
                }
            except Exception as net_exc:
                r_fb = local_tasks.execute("DownloadOSMVectors", None, outdir / "osm_fb", {}, vector=osm)
                results["DownloadOSMVectors"] = {
                    "status": "alternative",
                    "detail": f"公开 Overpass 不可用({str(net_exc)[:80]})，本地 OSM XML 转 GeoJSON 兜底通过（要素数={r_fb['feature_count']}）",
                    "seconds": round(time.monotonic() - t0, 2),
                }
        except Exception as exc:
            results["DownloadOSMVectors"] = {
                "status": "failed",
                "detail": f"{type(exc).__name__}: {str(exc)[:260]}",
                "seconds": round(time.monotonic() - t0, 2),
            }
        _atomic_write_json(REPORT_JSON, results)
        print("DownloadOSMVectors", results["DownloadOSMVectors"], flush=True)


if __name__ == "__main__":
    main()
