#!/usr/bin/env python3
"""Sequential live test (concurrency=1) for the 3 FengYun tasks via weather_tasks.py.

Generates a small synthetic multi-subdataset NetCDF-3 fixture in a temp dir
and verifies original invocation + honest uncalibrated fallback extraction.
Writes results to weather_live.json keyed by task name.
"""
from __future__ import annotations

import json
from pathlib import Path
import struct
import sys
from tempfile import TemporaryDirectory
import time
from typing import Any

import numpy as np
import rasterio

HERE = Path(__file__).resolve().parent
if str(HERE) not in sys.path:
    sys.path.insert(0, str(HERE))

import weather_tasks  # noqa: E402

OUT_JSON = HERE / "weather_live.json"


def _write_nc3_multi(path: Path, datasets: dict[str, np.ndarray]) -> Path:
    """Write a minimal valid NetCDF-3 classic file with multiple 2D float32 variables."""
    def pad4(b: bytes) -> bytes:
        rem = len(b) & 3
        return b + (b"\x00" * (4 - rem) if rem else b"")

    def nc_str(s: str) -> bytes:
        b = s.encode("ascii")
        return struct.pack(">I", len(b)) + pad4(b)

    ny, nx = next(iter(datasets.values())).shape
    header = bytearray(b"CDF\x01")
    header += struct.pack(">I", 0)  # numrecs = 0
    header += struct.pack(">II", 10, 2)  # dim_list
    header += nc_str("y") + struct.pack(">I", ny)
    header += nc_str("x") + struct.pack(">I", nx)
    header += struct.pack(">II", 0, 0)  # gatt_list ABSENT
    header += struct.pack(">II", 11, len(datasets))  # var_list

    data_blobs: list[bytes] = []
    offset_positions: list[int] = []
    for name, arr in datasets.items():
        vsize = arr.size * 4
        if vsize & 3:
            vsize += 4 - (vsize & 3)
        header += nc_str(name)
        header += struct.pack(">III", 2, 0, 1)  # ndims=2, y=0, x=1
        header += struct.pack(">II", 0, 0)  # vatt_list ABSENT
        header += struct.pack(">II", 5, vsize)  # NC_FLOAT=5
        offset_positions.append(len(header))
        header += struct.pack(">I", 0)
        data_blobs.append(pad4(arr.astype(">f4").tobytes()))

    cur = len(header)
    for pos, blob in zip(offset_positions, data_blobs):
        struct.pack_into(">I", header, pos, cur)
        cur += len(blob)

    path.write_bytes(bytes(header) + b"".join(data_blobs))
    return path


def main() -> int:
    results: dict[str, dict[str, Any]] = {}

    with TemporaryDirectory(prefix="tj_weather_live_") as tmp:
        root = Path(tmp)
        a1 = np.arange(64, dtype=np.float32).reshape(8, 8)
        a2 = (np.arange(64, dtype=np.float32).reshape(8, 8) + 100.0)
        nc_file = _write_nc3_multi(root / "fy_synthetic_test.nc", {
            "NOMChannel01": a1,
            "NOMChannel02": a2,
        })

        # Security check: path traversal in subdataset must be rejected
        try:
            weather_tasks.execute(
                "ENVIChinaFY4AGRI",
                None,
                root / "sec_check",
                {"subdataset": "../secret"},
                vector=nc_file,
            )
            raise AssertionError("安全校验未拦截含 ../ 的 subdataset 参数")
        except ValueError:
            pass

        cases = [
            ("ENVIChinaFY3MERSI", {"subdataset": "NOMChannel01"}, a1),
            ("ENVIChinaFY3VIRR", {"subdataset": "NOMChannel02"}, a2),
            ("ENVIChinaFY4AGRI", {"subdataset": "NOMChannel01", "calibrate": False}, a1),
        ]

        for name, params, expected_arr in cases:
            od = root / f"out_{name}"
            t0 = time.perf_counter()
            try:
                res = weather_tasks.execute(name, None, od, params, vector=nc_file)
                files = res.get("files") or []
                if not files:
                    raise AssertionError("未返回任何输出文件")
                for f in files:
                    p = Path(f)
                    if not p.is_file() or not p.resolve().is_relative_to(od.resolve()) or p.stat().st_size <= 0:
                        raise AssertionError(f"输出文件无效: {p.name}")

                status = str(res.get("status") or "failed")
                if status == "alternative":
                    outputs = res.get("outputs") or {}
                    if outputs.get("calibrated") is not False:
                        raise AssertionError("备用流程不得伪称已完成定标")
                    raw_tifs = [Path(f) for f in files if Path(f).suffix.lower() == ".tif"]
                    if not raw_tifs:
                        raise AssertionError("备用流程未生成原始像元 GeoTIFF")
                    with rasterio.open(raw_tifs[0]) as rds:
                        got = rds.read(1)
                        if not (np.allclose(got, expected_arr) or np.allclose(got, np.flipud(expected_arr))):
                            raise AssertionError(f"提取像元值不符: {got.min()}..{got.max()} vs {expected_arr.min()}..{expected_arr.max()}")
                    detail = (
                        f"原版未通过已走备用提取（未定标）：子数据集={outputs.get('selected_subdataset')}，"
                        f"可选={outputs.get('subdatasets')}，尺寸={outputs.get('width')}x{outputs.get('height')}"
                    )
                elif status == "passed":
                    detail = f"原版任务直接通过，输出 {len(files)} 个文件"
                else:
                    detail = str(res.get("summary") or status)

                results[name] = {
                    "status": status,
                    "detail": detail,
                    "seconds": round(time.perf_counter() - t0, 3),
                }
                if res.get("substituted_with"):
                    results[name]["substituted_with"] = str(res["substituted_with"])
            except Exception as exc:
                results[name] = {
                    "status": "failed",
                    "detail": str(exc)[:300],
                    "seconds": round(time.perf_counter() - t0, 3),
                }
            print(f"[{results[name]['status']}] {name} ({results[name]['seconds']}s): {results[name]['detail']}")

    OUT_JSON.write_text(json.dumps(results, ensure_ascii=False, indent=2), encoding="utf-8")
    print(f"DONE -> {OUT_JSON.name}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
