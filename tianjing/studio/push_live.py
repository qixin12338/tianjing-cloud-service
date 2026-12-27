"""Live single-concurrency verification for push_tasks.py (FilterTiePointsByPushbroomModel)."""
import json
import sys
import tempfile
import time
from pathlib import Path

sys.dont_write_bytecode = True
HERE = Path(__file__).resolve().parent
sys.path.insert(0, str(HERE))

import numpy as np
import rasterio as rio
from rasterio.rpc import RPC
from rasterio.transform import from_origin
from rasterio.windows import Window
import push_tasks

GF1_TIFF = Path(r"D:\AI项目\挑战杯2016\GF1_WFV2_E115.6_N39.3_20160508_L1A0001571436\GF1_WFV2_E115.6_N39.3_20160508_L1A0001571436.tiff")
OUT_JSON = HERE / "push_live.json"
TASK_NAME = push_tasks.TASK_NAME


def _make_synthetic_pair(tmp: Path) -> tuple[Path, Path]:
    w, h = 128, 128
    transform = from_origin(403000.0, 4323000.0, 10.0, 10.0)
    yy, xx = np.mgrid[0:h, 0:w]
    base = (
        np.sin(xx / 4.0) * np.cos(yy / 5.0) * 500
        + np.sin((xx + yy) / 7.0) * 300
        + 1000
    ).astype(np.uint16)
    img1 = tmp / "img1.tif"
    img2 = tmp / "img2.tif"
    with rio.open(img1, "w", driver="GTiff", width=w, height=h, count=3, dtype="uint16", crs="EPSG:32650", transform=transform) as ds:
        for b in range(1, 4):
            ds.write(base + b * 40, b)
    with rio.open(img2, "w", driver="GTiff", width=w, height=h, count=3, dtype="uint16", crs="EPSG:32650", transform=transform) as ds:
        for b in range(1, 4):
            ds.write(np.roll(base, shift=2, axis=1) + b * 40, b)
    return img1, img2


def _make_gf1_rpc_pair(tmp: Path, size: int = 512) -> tuple[Path, Path] | None:
    if not GF1_TIFF.is_file():
        return None
    with rio.open(GF1_TIFF) as ds:
        rpcs = ds.rpcs
        if rpcs is None:
            return None
        col_off = max(0, (ds.width - size) // 2)
        row_off = max(0, (ds.height - size) // 2)
        w = min(size, ds.width - col_off)
        h = min(size, ds.height - row_off)
        data = ds.read([1, 2, 3, 4], window=Window(col_off, row_off, w, h))
        adj_rpc = RPC(
            height_off=rpcs.height_off,
            height_scale=rpcs.height_scale,
            lat_off=rpcs.lat_off,
            lat_scale=rpcs.lat_scale,
            line_den_coeff=rpcs.line_den_coeff,
            line_num_coeff=rpcs.line_num_coeff,
            line_off=rpcs.line_off - row_off,
            line_scale=rpcs.line_scale,
            long_off=rpcs.long_off,
            long_scale=rpcs.long_scale,
            samp_den_coeff=rpcs.samp_den_coeff,
            samp_num_coeff=rpcs.samp_num_coeff,
            samp_off=rpcs.samp_off - col_off,
            samp_scale=rpcs.samp_scale,
            err_bias=rpcs.err_bias,
            err_rand=rpcs.err_rand,
        )
    import re
    rpb_src = GF1_TIFF.with_suffix(".rpb")
    rpb_base = rpb_src.read_text(encoding="utf-8", errors="ignore") if rpb_src.is_file() else ""

    p1 = tmp / "gf1_a.tif"
    p2 = tmp / "gf1_b.tif"
    for path, arr, dx in ((p1, data, 0), (p2, np.roll(data, shift=2, axis=2), 2)):
        with rio.open(path, "w", driver="GTiff", width=w, height=h, count=4, dtype=arr.dtype) as dst:
            dst.write(arr)
            dst.rpcs = adj_rpc
        if rpb_base:
            rpb_text = re.sub(
                r"(lineOffset\s*=\s*)([-+]?\d*\.?\d+(?:[eE][-+]?\d+)?)",
                lambda m: f"{m.group(1)}{float(m.group(2)) - row_off:.6f}",
                rpb_base,
            )
            rpb_text = re.sub(
                r"(sampOffset\s*=\s*)([-+]?\d*\.?\d+(?:[eE][-+]?\d+)?)",
                lambda m: f"{m.group(1)}{float(m.group(2)) - col_off + dx:.6f}",
                rpb_text,
            )
            path.with_suffix(".rpb").write_text(rpb_text, encoding="utf-8")
    return p1, p2


def main() -> None:
    t0 = time.monotonic()
    record: dict = {}
    with tempfile.TemporaryDirectory(prefix="tj_push_live_") as tmp_s:
        tmp = Path(tmp_s)
        outdir = tmp / "out"
        try:
            # First try real GF1 RPC chip pair (pushbroom sensor metadata)
            pair = _make_gf1_rpc_pair(tmp, size=512)
            label = "GF1 RPC 512px"
            if pair is None:
                pair = _make_synthetic_pair(tmp)
                label = "synthetic 128px"

            res = push_tasks.execute(
                TASK_NAME,
                pair[0],
                outdir,
                params={"REPROJECTION_ERROR_THRESHOLD": 10.0},
                secondary=pair[1],
            )
            mode = res.get("mode_used")
            files = [f.name for f in res.get("files", [])]
            if mode == "native_envi":
                record[TASK_NAME] = {
                    "status": "passed",
                    "detail": f"{label} · {res.get('summary', '')} · files={files}",
                    "seconds": round(time.monotonic() - t0, 2),
                }
            else:
                orig_err = res.get("original_task_error", "")
                record[TASK_NAME] = {
                    "status": "alternative",
                    "detail": f"{label} · {res.get('summary', '')} · orig_error={orig_err} · files={files}",
                    "seconds": round(time.monotonic() - t0, 2),
                }
        except Exception as exc:
            record[TASK_NAME] = {
                "status": "failed",
                "detail": push_tasks._sanitize_error(str(exc)),
                "seconds": round(time.monotonic() - t0, 2),
            }

    OUT_JSON.write_text(json.dumps(record, ensure_ascii=False, indent=2), encoding="utf-8")
    print(json.dumps(record, ensure_ascii=False, indent=2))


if __name__ == "__main__":
    main()
