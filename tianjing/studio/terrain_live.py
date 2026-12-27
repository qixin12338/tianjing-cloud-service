"""Live single-concurrency verification for terrain_tasks.py against local ENVI 5.6."""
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
from rasterio.transform import from_bounds, from_origin
from rasterio.warp import Resampling, reproject
from rasterio.windows import Window, from_bounds as win_from_bounds
import terrain_tasks

GF1_TIFF = Path(r"D:\AI项目\挑战杯2016\GF1_WFV2_E115.6_N39.3_20160508_L1A0001571436\GF1_WFV2_E115.6_N39.3_20160508_L1A0001571436.tiff")
GMTED_DEM = Path(r"D:\Harris\ENVI56\data\GMTED2010.jp2")
OUT_JSON = HERE / "terrain_live.json"

TASKS = [
    "TopographicShadingUsingHLS",
    "TopographicShadingUsingHSV",
    "TopographicShadingUsingRGB",
    "ReprojectGLT",
    "GenerateTiePointsByCrossCorrelationWithOrthorectification",
    "GenerateTiePointsByMutualInformationWithOrthorectification",
    "FilterTiePointsByGlobalTransformWithOrthorectification",
    "GenerateGCPsFromReferenceImage",
    "GenerateGCPsFromTiePoints",
    "RPCOrthorectificationUsingReferenceImage",
]


def _make_synthetic_inputs(tmp: Path) -> tuple[Path, Path, Path, Path]:
    w, h = 64, 64
    transform = from_origin(403000.0, 4323000.0, 10.0, 10.0)
    dem_path = tmp / "dem.tif"
    yy, xx = np.mgrid[0:h, 0:w]
    dem = (100.0 + 0.8 * xx + 0.6 * yy + 15.0 * np.sin(xx / 6.0) * np.cos(yy / 6.0)).astype(np.float32)
    with rio.open(dem_path, "w", driver="GTiff", width=w, height=h, count=1, dtype="float32", crs="EPSG:32650", transform=transform) as ds:
        ds.write(dem, 1)

    img1_path = tmp / "img1.tif"
    img2_path = tmp / "img2.tif"
    base = (np.sin(xx / 4.0) * np.cos(yy / 5.0) * 500 + 1000).astype(np.uint16)
    with rio.open(img1_path, "w", driver="GTiff", width=w, height=h, count=3, dtype="uint16", crs="EPSG:32650", transform=transform) as ds:
        for b in range(1, 4):
            ds.write(base + b * 50, b)
    with rio.open(img2_path, "w", driver="GTiff", width=w, height=h, count=3, dtype="uint16", crs="EPSG:32650", transform=transform) as ds:
        for b in range(1, 4):
            ds.write(np.roll(base, shift=1, axis=1) + b * 50, b)

    lat_path = tmp / "lat.tif"
    lon_path = tmp / "lon.tif"
    lat = np.linspace(39.06, 39.00, h, dtype=np.float32)[:, None] * np.ones((1, w), dtype=np.float32)
    lon = np.ones((h, 1), dtype=np.float32) * np.linspace(115.80, 115.86, w, dtype=np.float32)[None, :]
    with rio.open(lat_path, "w", driver="GTiff", width=w, height=h, count=1, dtype="float32", crs="EPSG:4326", transform=from_origin(115.80, 39.06, 0.001, 0.001)) as ds:
        ds.write(lat, 1)
    with rio.open(lon_path, "w", driver="GTiff", width=w, height=h, count=1, dtype="float32", crs="EPSG:4326", transform=from_origin(115.80, 39.06, 0.001, 0.001)) as ds:
        ds.write(lon, 1)

    return dem_path, img1_path, img2_path, lat_path, lon_path


def _make_rpc_inputs(tmp: Path, win_size: int = 1024) -> tuple[Path, Path, Path]:
    with rio.open(GF1_TIFF) as ds:
        rpcs = ds.rpcs
        if rpcs is None:
            raise RuntimeError("GF1 影像未读取到 RPC 信息")
        col_off = max(0, (ds.width - win_size) // 2)
        row_off = max(0, (ds.height - win_size) // 2)
        w = min(win_size, ds.width - col_off)
        h = min(win_size, ds.height - row_off)
        win = Window(col_off, row_off, w, h)
        data = ds.read([1, 2, 3, 4], window=win)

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

    rpc_path = tmp / "gf1_rpc_chip.tif"
    with rio.open(
        rpc_path,
        "w",
        driver="GTiff",
        width=w,
        height=h,
        count=4,
        dtype=data.dtype,
    ) as dst:
        dst.write(data)
        dst.rpcs = adj_rpc

    # Also write adjusted .rpb sidecar (ENVI natively reads .rpb alongside GeoTIFF)
    import re
    rpb_src = GF1_TIFF.with_suffix(".rpb")
    if rpb_src.is_file():
        rpb_text = rpb_src.read_text(encoding="utf-8", errors="ignore")
        rpb_text = re.sub(
            r"(lineOffset\s*=\s*)([-+]?\d*\.?\d+(?:[eE][-+]?\d+)?)",
            lambda m: f"{m.group(1)}{float(m.group(2)) - row_off:.6f}",
            rpb_text,
        )
        rpb_text = re.sub(
            r"(sampOffset\s*=\s*)([-+]?\d*\.?\d+(?:[eE][-+]?\d+)?)",
            lambda m: f"{m.group(1)}{float(m.group(2)) - col_off:.6f}",
            rpb_text,
        )
        rpc_path.with_suffix(".rpb").write_text(rpb_text, encoding="utf-8")

    # Estimate ground bounds around RPC center (16m GF1 WFV ~ 0.00016 deg/px)
    pad_lon = max(0.18, w * 0.00022)
    pad_lat = max(0.15, h * 0.00018)
    west = adj_rpc.long_off - pad_lon
    east = adj_rpc.long_off + pad_lon
    south = adj_rpc.lat_off - pad_lat
    north = adj_rpc.lat_off + pad_lat

    ref_path = tmp / "gf1_ref_4326.tif"
    ref_transform = from_bounds(west, south, east, north, w, h)
    ref_data = np.zeros_like(data)
    with rio.open(rpc_path) as src:
        for b in range(1, 5):
            reproject(
                source=rio.band(src, b),
                destination=ref_data[b - 1],
                src_transform=None,
                rpcs=adj_rpc,
                src_crs="EPSG:4326",
                dst_transform=ref_transform,
                dst_crs="EPSG:4326",
                resampling=Resampling.bilinear,
                RPC_HEIGHT=adj_rpc.height_off,
            )
    with rio.open(
        ref_path,
        "w",
        driver="GTiff",
        width=w,
        height=h,
        count=4,
        dtype=data.dtype,
        crs="EPSG:4326",
        transform=ref_transform,
    ) as dst:
        dst.write(ref_data)

    dem_path = tmp / "gmted_dem_chip.tif"
    with rio.open(GMTED_DEM) as dsrc:
        dwin = win_from_bounds(west - 0.1, south - 0.1, east + 0.1, north + 0.1, dsrc.transform)
        dwin = dwin.intersection(Window(0, 0, dsrc.width, dsrc.height))
        ddata = dsrc.read(1, window=dwin)
        dtrans = dsrc.window_transform(dwin)
        dcrs = dsrc.crs
    with rio.open(
        dem_path,
        "w",
        driver="GTiff",
        width=ddata.shape[1],
        height=ddata.shape[0],
        count=1,
        dtype=ddata.dtype,
        crs=dcrs,
        transform=dtrans,
    ) as dst:
        dst.write(ddata, 1)

    return rpc_path, ref_path, dem_path


def _classify_status(err: str) -> str:
    low = err.lower()
    if any(k in low for k in ("rpc", "license", "许可", "rational", "sensor", "georef", "meta", "projection", "no tie", "tie point", "gcp", "not enough")):
        return "blocked"
    return "failed"


def main() -> None:
    results: dict[str, dict] = {}
    with tempfile.TemporaryDirectory(prefix="tj_terrain_live_") as tmp:
        tmp_path = Path(tmp)
        dem_path, img1_path, img2_path, lat_path, lon_path = _make_synthetic_inputs(tmp_path)

        for name in TASKS:
            outdir = tmp_path / f"out_{name}"
            outdir.mkdir(parents=True, exist_ok=True)
            t0 = time.perf_counter()
            try:
                if name in terrain_tasks.SHADING_TASKS:
                    res = terrain_tasks.execute(name, dem_path, outdir, {})
                elif name == "ReprojectGLT":
                    res = terrain_tasks.execute(name, img1_path, outdir, {}, secondary=lat_path, vector=lon_path)
                else:
                    res = terrain_tasks.execute(name, img1_path, outdir, {}, secondary=img2_path, vector=dem_path)
                sec = round(time.perf_counter() - t0, 2)
                results[name] = {
                    "status": "passed",
                    "detail": f"{res.get('summary', 'ok')} (files={len(res.get('files', []))})",
                    "seconds": sec,
                }
            except Exception as exc:
                sec = round(time.perf_counter() - t0, 2)
                msg = str(exc).replace(str(tmp_path), "<tmp>")[:320]
                results[name] = {
                    "status": _classify_status(msg),
                    "detail": msg,
                    "seconds": sec,
                }
            OUT_JSON.write_text(json.dumps(results, ensure_ascii=False, indent=2), encoding="utf-8")
            print(f"{name}: {results[name]['status']} ({results[name]['seconds']}s) {results[name]['detail'][:120]}", flush=True)


if __name__ == "__main__":
    main()
