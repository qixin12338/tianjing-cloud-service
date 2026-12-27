"""Single-concurrency live verification for the 3 fusion extension tasks."""
from __future__ import annotations

import json
import os
from pathlib import Path
from tempfile import TemporaryDirectory
import time
from typing import Any

import numpy as np
import rasterio as rio

import fusion_tasks

HERE = Path(__file__).resolve().parent
OUT_JSON = HERE / "fusion_live.json"


def _make_fixtures(root: Path) -> tuple[Path, Path]:
    rng = np.random.default_rng(2027)
    tr10 = rio.transform.from_origin(403000.0, 4323000.0, 10.0, 10.0)
    tr5 = rio.transform.from_origin(403000.0, 4323000.0, 5.0, 5.0)

    ms = root / "ms_scene.dat"
    ms_arr = rng.integers(80, 260, (4, 128, 128), dtype=np.uint16)
    ms_arr[:, :64, :64] += 120
    with rio.open(
        ms, "w", driver="ENVI", width=128, height=128, count=4,
        dtype="uint16", crs=32650, transform=tr10,
    ) as ds:
        ds.write(ms_arr)
    with ms.with_suffix(".hdr").open("a", encoding="utf-8") as f:
        f.write("\nwavelength units = Micrometers\nwavelength = {0.48, 0.56, 0.66, 0.82}\n")

    pan = root / "pan_hr.dat"
    pan_arr = np.repeat(np.repeat(ms_arr[2], 2, axis=0), 2, axis=1)
    pan_arr = np.clip(pan_arr.astype(np.int32) + rng.integers(-15, 16, pan_arr.shape), 1, 2000).astype(np.uint16)
    with rio.open(
        pan, "w", driver="ENVI", width=256, height=256, count=1,
        dtype="uint16", crs=32650, transform=tr5,
    ) as ds:
        ds.write(pan_arr, 1)
    with pan.with_suffix(".hdr").open("a", encoding="utf-8") as f:
        f.write("\nwavelength units = Micrometers\nwavelength = {0.65}\n")

    return ms, pan


def _atomic_save(data: dict[str, dict[str, Any]]) -> None:
    tmp = OUT_JSON.with_suffix(".json.tmp")
    ordered = {k: data[k] for k in sorted(data)}
    tmp.write_text(json.dumps(ordered, ensure_ascii=False, indent=2), encoding="utf-8")
    os.replace(tmp, OUT_JSON)


def main() -> int:
    results: dict[str, dict[str, Any]] = {}
    with TemporaryDirectory(prefix="tj_flive_") as td:
        root = Path(td)
        fx_dir = root / "fx"
        fx_dir.mkdir()
        ms, pan = _make_fixtures(fx_dir)

        for name in (
            fusion_tasks.AUTO_MATCH,
            fusion_tasks.PAN_BATCH,
            fusion_tasks.LANDSAT_NN,
        ):
            t0 = time.monotonic()
            out_dir = root / f"out_{name}"
            out_dir.mkdir()
            try:
                res = fusion_tasks.execute(name, ms, out_dir, {}, secondary=pan)
                is_alt = bool(res.get("substituted_with"))
                status = "alternative" if is_alt else "passed"
                detail = str(res.get("summary") or "")
                if is_alt and res.get("original_task_error"):
                    detail += f" | original: {res['original_task_error']}"
                if name == fusion_tasks.AUTO_MATCH:
                    matched = res.get("matched") or []
                    detail += f" | matched={len(matched)}"
                else:
                    files = res.get("files") or []
                    dims = res.get("dimensions") or []
                    if not dims or not files:
                        raise ValueError("no verified output raster files")
                    detail += f" | files={[Path(f).name for f in files]} dims={dims}"
                results[name] = {
                    "status": status,
                    "detail": detail,
                    "seconds": round(time.monotonic() - t0, 2),
                }
            except Exception as exc:
                results[name] = {
                    "status": "failed",
                    "detail": f"{type(exc).__name__}: {exc}",
                    "seconds": round(time.monotonic() - t0, 2),
                }
            _atomic_save(results)
            print(f"{name} -> {results[name]['status']} ({results[name]['seconds']}s) | {results[name]['detail']}", flush=True)

    return 0


if __name__ == "__main__":
    raise SystemExit(main())
