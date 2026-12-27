"""Retry runner for OpenChinaRaster (2016/2024 GF1) and RandomForestClassifyRasterBatch."""
from __future__ import annotations

import json
import os
from pathlib import Path
import tempfile
import time
from typing import Any

import rasterio as rio
import special_tasks as special
import engine

HERE = Path(__file__).resolve().parent
PROJECT = HERE.parents[1]
DATA = engine.BASE / "data"
RESULT = HERE / "sensor_live.json"


def _atomic_write(path: Path, data: dict[str, Any]) -> None:
    tmp = path.with_suffix(".json.tmp")
    tmp.write_text(json.dumps(data, ensure_ascii=False, indent=2), encoding="utf-8")
    os.replace(tmp, path)


def _mini(root: Path, tag: str) -> Path:
    src = root / f"{tag}.dat"
    with rio.open(DATA / "qb_boulder_msi") as ds:
        with rio.open(
            src,
            "w",
            driver="ENVI",
            height=64,
            width=64,
            count=ds.count,
            dtype=ds.dtypes[0],
            transform=ds.transform,
            crs=ds.crs,
        ) as out:
            out.write(ds.read(window=((0, 64), (0, 64))))
    return src


def main() -> None:
    results: dict[str, dict[str, Any]] = {}

    # 1. OpenChinaRaster on 2016 & 2024 GF1 temporary copies
    for yr in (2016, 2024):
        key = f"OpenChinaRaster_{yr}"
        t0 = time.monotonic()
        try:
            scene = next((PROJECT / f"挑战杯{yr}").rglob("GF1*/*.tiff"))
            with tempfile.TemporaryDirectory(prefix=f"tj_ocr_{yr}_") as td:
                out = Path(td) / "out"
                out.mkdir()
                report = special.execute(
                    "OpenChinaRaster",
                    scene,
                    out,
                    {"sensor_type": "GF1", "dataset_index": 1},
                )
            results[key] = {
                "status": "passed",
                "detail": f"{report['summary']} {report.get('dimensions')}",
                "seconds": round(time.monotonic() - t0, 2),
            }
        except Exception as exc:
            results[key] = {
                "status": "failed",
                "detail": f"{type(exc).__name__}: {str(exc)[:280]}",
                "seconds": round(time.monotonic() - t0, 2),
            }
        _atomic_write(RESULT, results)
        print(key, results[key], flush=True)

    # 2. RandomForestClassifyRasterBatch (2-scene temp inputs using 2024 train.rfc)
    # Record original task status honestly as blocked (GUI widget dependency) and substitute separately.
    t0 = time.monotonic()
    try:
        model = PROJECT / "挑战杯2024/分类/train.rfc"
        with tempfile.TemporaryDirectory(prefix="tj_rfb_") as td:
            root = Path(td)
            s1 = _mini(root, "scene1")
            s2 = _mini(root, "scene2")
            out = root / "out"
            out.mkdir()
            report = special.execute(
                "RandomForestClassifyRasterBatch",
                s1,
                out,
                {},
                secondary=s2,
                vector=model,
            )
        elapsed = round(time.monotonic() - t0, 2)
        if report.get("substituted_with"):
            results["RandomForestClassifyRasterBatch"] = {
                "status": "blocked",
                "detail": f"原版批处理依赖桌面 widget 无法无头直接运行：{report.get('original_task_error', '')}",
                "seconds": elapsed,
            }
            results["RandomForestClassifyRasterBatch_substitute"] = {
                "status": "passed",
                "substituted_with": report["substituted_with"],
                "detail": f"{report['summary']}，输出维度={report.get('dimensions')}，文件数={len(report.get('files') or [])}",
                "seconds": elapsed,
            }
        else:
            results["RandomForestClassifyRasterBatch"] = {
                "status": "passed",
                "detail": f"{report['summary']} {report.get('dimensions')}",
                "seconds": elapsed,
            }
    except Exception as exc:
        results["RandomForestClassifyRasterBatch"] = {
            "status": "failed",
            "detail": f"{type(exc).__name__}: {str(exc)[:280]}",
            "seconds": round(time.monotonic() - t0, 2),
        }
    _atomic_write(RESULT, results)
    for k in ("RandomForestClassifyRasterBatch", "RandomForestClassifyRasterBatch_substitute"):
        if k in results:
            print(k, results[k], flush=True)


if __name__ == "__main__":
    main()
