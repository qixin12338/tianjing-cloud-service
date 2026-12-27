"""Single-concurrency live verification for RadarBackscatter."""
from __future__ import annotations

import json
import math
from pathlib import Path
import sys
from tempfile import TemporaryDirectory
import time

import numpy as np
import rasterio
from rasterio.transform import from_bounds

HERE = Path(__file__).resolve().parent
sys.path.insert(0, str(HERE))

import radar_tasks

OUT_JSON = HERE / "radar_live.json"


def _atomic_write(data: dict) -> None:
    tmp = OUT_JSON.with_suffix(".tmp")
    tmp.write_text(json.dumps(data, ensure_ascii=False, indent=2), encoding="utf-8")
    tmp.replace(OUT_JSON)


def main() -> None:
    t0 = time.monotonic()
    with TemporaryDirectory(prefix="tj_radar_live_") as tmp:
        root = Path(tmp)
        transform = from_bounds(115.8, 39.0, 115.85, 39.05, 32, 32)
        src = root / "sar_amp.tif"
        arr = np.full((1, 32, 32), 1000.0, dtype=np.float32)
        arr[0, :8, :8] = 0.0      # invalid zero -> must be masked to NaN
        arr[0, 8:16, :8] = -5.0   # invalid negative -> must be masked to NaN
        arr[0, 16:, :] = 100.0    # 20*log10(100) - 83 = -43.0 dB
        with rasterio.open(
            src, "w", driver="GTiff", height=32, width=32, count=1,
            dtype="float32", crs="EPSG:4326", transform=transform, nodata=-9999.0,
        ) as dst:
            dst.write(arr)

        # 1. Verify native ENVI call first (auto with CF falls back on non-ALOS synthetic raster)
        od_auto = root / "out_auto"
        od_auto.mkdir()
        res_auto = radar_tasks.execute(
            "RadarBackscatter",
            src,
            od_auto,
            {"engine_mode": "auto", "value_mode": "amplitude", "calibration_factor": -83.0},
        )
        out_tif = res_auto["files"][0]
        with rasterio.open(out_tif) as ds:
            out_arr = ds.read(1)
            assert str(ds.crs) == "EPSG:4326", "CRS not preserved"
            assert ds.transform == transform, "Transform not preserved"
            assert np.isnan(out_arr[0, 0]), "Zero pixel must be NaN"
            assert np.isnan(out_arr[10, 0]), "Negative pixel must be NaN"
            assert math.isclose(float(out_arr[0, 20]), 20.0 * math.log10(1000.0) - 83.0, abs_tol=1e-3)
            assert math.isclose(float(out_arr[20, 20]), 20.0 * math.log10(100.0) - 83.0, abs_tol=1e-3)

        # 2. Verify power mode numerically: 10*log10(100) - 10 = 10.0 dB
        od_pwr = root / "out_pwr"
        od_pwr.mkdir()
        res_pwr = radar_tasks.execute(
            "RadarBackscatter",
            src,
            od_pwr,
            {"engine_mode": "fallback", "value_mode": "power", "calibration_factor": -10.0},
        )
        with rasterio.open(res_pwr["files"][0]) as ds:
            pwr_arr = ds.read(1)
            assert math.isclose(float(pwr_arr[20, 20]), 10.0 * math.log10(100.0) - 10.0, abs_tol=1e-3)

        engine_used = res_auto.get("engine")
        status = "passed" if engine_used == "envi_native" else "alternative"
        detail = (
            f"{res_auto['summary']}；振幅/功率数值校验与掩膜/CRS/Transform均通过；"
            f"原版反馈：{res_auto.get('native_error', 'ok')}"
        )
        data = {
            "RadarBackscatter": {
                "status": status,
                "detail": detail[:500],
                "seconds": round(time.monotonic() - t0, 3),
            }
        }
        _atomic_write(data)
        print(json.dumps(data, ensure_ascii=False, indent=2))


if __name__ == "__main__":
    main()
