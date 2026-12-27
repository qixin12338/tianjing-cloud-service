"""Prepare local published raster results and serve memory-bounded 256px XYZ RGBA PNG tiles."""
from __future__ import annotations

import io
import json
import math
from pathlib import Path
from typing import Any

import numpy as np
from PIL import Image
import rasterio as rio
from rasterio.enums import Resampling
from rasterio.shutil import copy as copy_raster
from rasterio.transform import from_bounds
from rasterio.vrt import WarpedVRT
from rasterio.warp import transform_bounds

_WORLD_HALF = 20037508.342789244
_MAX_ZOOM = 22
_TILE_SIZE = 256
_MAX_SOURCE_PIXELS_BYTES = 2 * 1024 * 1024 * 1024  # 2 GiB safety limit
_META_NAME = "preview.json"
_LAYER_NAME = "layer.tif"


def _transparent_png() -> bytes:
    buf = io.BytesIO()
    Image.new("RGBA", (_TILE_SIZE, _TILE_SIZE), (0, 0, 0, 0)).save(buf, format="PNG")
    return buf.getvalue()


def _xyz_bounds_3857(z: int, x: int, y: int) -> tuple[float, float, float, float]:
    n = 1 << z
    span = (2.0 * _WORLD_HALF) / n
    west = -_WORLD_HALF + x * span
    east = west + span
    north = _WORLD_HALF - y * span
    south = north - span
    return west, south, east, north


def _bounds_intersect(
    a: tuple[float, float, float, float] | list[float],
    b: tuple[float, float, float, float] | list[float],
) -> bool:
    return not (a[2] <= b[0] or a[0] >= b[2] or a[3] <= b[1] or a[1] >= b[3])


def _compute_stretch(ds: rio.DatasetReader, bands: list[int]) -> list[list[float]]:
    scale = min(1.0, 512.0 / max(ds.width, ds.height))
    out_h = max(1, int(round(ds.height * scale)))
    out_w = max(1, int(round(ds.width * scale)))
    ranges: list[list[float]] = []
    for b in bands:
        arr = ds.read(b, out_shape=(out_h, out_w), masked=True)
        data = np.asarray(arr.data, dtype=np.float64)
        mask = np.ma.getmaskarray(arr)
        valid = (~mask) & np.isfinite(data)
        if valid.any():
            lo, hi = np.percentile(data[valid], [2, 98])
            if not math.isfinite(lo) or not math.isfinite(hi):
                lo, hi = 0.0, 1.0
            elif hi <= lo:
                vmin, vmax = float(data[valid].min()), float(data[valid].max())
                lo, hi = (vmin, vmax) if vmax > vmin else (vmin - 0.5, vmax + 0.5)
        else:
            lo, hi = 0.0, 1.0
        ranges.append([float(lo), float(hi)])
    return ranges


def prepare(source: Path, folder: Path) -> dict[str, Any]:
    """Copy source raster to empty folder as layer.tif, validate CRS/bounds, and cache tile stats."""
    src_path = Path(source)
    dst_dir = Path(folder)
    if src_path.is_symlink() or not src_path.is_file():
        raise ValueError("源栅格文件不存在或为符号链接。")
    if dst_dir.is_symlink() or not dst_dir.is_dir():
        raise ValueError("目标发布目录无效。")
    if any(dst_dir.iterdir()):
        raise ValueError("目标发布目录必须为空目录。")

    src_resolved = src_path.resolve(strict=True)
    dst_resolved = dst_dir.resolve(strict=True)
    layer_path = dst_resolved / _LAYER_NAME

    with rio.Env(GDAL_PAM_ENABLED="NO", GDAL_TIFF_INTERNAL_MASK=True):
        with rio.open(src_resolved) as ds:
            if ds.width < 1 or ds.height < 1 or ds.count < 1:
                raise ValueError("源栅格尺寸或波段数量无效。")
            if ds.crs is None:
                raise ValueError("源栅格缺少坐标系（CRS），无法发布到地图。")
            if ds.transform is None or ds.transform.is_identity:
                raise ValueError("源栅格缺少有效地理仿射变换，无法发布到地图。")

            est_bytes = ds.width * ds.height * ds.count * np.dtype(ds.dtypes[0]).itemsize
            if est_bytes > _MAX_SOURCE_PIXELS_BYTES:
                raise ValueError("源栅格体积超出 2 GiB 发布上限。")

            w, s, e, n = transform_bounds(ds.crs, "EPSG:4326", *ds.bounds, densify_pts=21)
            bounds4326 = [float(w), float(s), float(e), float(n)]
            if (
                not all(math.isfinite(v) for v in bounds4326)
                or bounds4326[0] >= bounds4326[2]
                or bounds4326[1] >= bounds4326[3]
                or bounds4326[0] < -180.0
                or bounds4326[2] > 180.0
                or bounds4326[1] < -90.0
                or bounds4326[3] > 90.0
            ):
                raise ValueError("源栅格地理范围无效。")

            mw, ms, me, mn = transform_bounds(ds.crs, "EPSG:3857", *ds.bounds, densify_pts=21)
            bounds3857 = [float(mw), float(ms), float(me), float(mn)]
            if not all(math.isfinite(v) for v in bounds3857):
                # Clamp extreme latitudes safely to Web Mercator extent
                clamped = [
                    max(-180.0, min(180.0, bounds4326[0])),
                    max(-85.05112878, min(85.05112878, bounds4326[1])),
                    max(-180.0, min(180.0, bounds4326[2])),
                    max(-85.05112878, min(85.05112878, bounds4326[3])),
                ]
                mw, ms, me, mn = transform_bounds("EPSG:4326", "EPSG:3857", *clamped, densify_pts=21)
                bounds3857 = [float(mw), float(ms), float(me), float(mn)]

            # Copy preserving CRS, transform, pixel values, dtype, nodata, colormap, descriptions.
            if ds.driver == "GTiff":
                copy_raster(
                    ds,
                    layer_path,
                    driver="GTiff",
                    tiled=True,
                    compress="deflate",
                    BIGTIFF="IF_SAFER",
                )
            else:
                copy_raster(
                    ds,
                    layer_path,
                    driver="GTiff",
                    tiled=True,
                    compress="deflate",
                    BIGTIFF="IF_SAFER",
                )

        # Inspect copied layer.tif and cache display metadata for fast bounded tiling
        with rio.open(layer_path) as out:
            colormap = None
            if out.count == 1:
                try:
                    cm = out.colormap(1)
                    if cm:
                        colormap = cm
                except ValueError:
                    colormap = None

            if colormap is not None:
                render_mode = "colormap"
                bands = [1]
                stretch: list[list[float]] = []
            elif out.count >= 3:
                render_mode = "rgb"
                bands = [1, 2, 3]
                is_u8 = all(out.dtypes[b - 1] == "uint8" for b in bands)
                stretch = [] if is_u8 else _compute_stretch(out, bands)
            else:
                render_mode = "gray"
                bands = [1]
                stretch = _compute_stretch(out, bands)

            epsg = out.crs.to_epsg() if out.crs else None
            crs_label = f"EPSG:{epsg}" if epsg else str(out.crs)
            meta = {
                "filename": _LAYER_NAME,
                "bounds": bounds4326,
                "bounds3857": bounds3857,
                "width": int(out.width),
                "height": int(out.height),
                "count": int(out.count),
                "dtype": str(out.dtypes[0]),
                "crs": crs_label,
                "nodata": (
                    float(out.nodata)
                    if out.nodata is not None and math.isfinite(float(out.nodata))
                    else None
                ),
                "render_mode": render_mode,
                "bands": bands,
                "stretch": stretch,
            }
            (dst_resolved / _META_NAME).write_text(
                json.dumps(meta, ensure_ascii=False, indent=2),
                encoding="utf-8",
            )

            mode_desc = {"colormap": "分类色表", "rgb": "RGB真彩", "gray": "单波段拉伸"}[render_mode]
            summary = f"{out.width}×{out.height}×{out.count} {out.dtypes[0]} · {crs_label} · {mode_desc}"
            return {
                "filename": _LAYER_NAME,
                "bounds": bounds4326,
                "summary": summary,
            }


def _load_meta(dst_resolved: Path) -> dict[str, Any]:
    meta_path = dst_resolved / _META_NAME
    if meta_path.is_file() and not meta_path.is_symlink():
        try:
            data = json.loads(meta_path.read_text(encoding="utf-8"))
            if isinstance(data, dict) and "bounds3857" in data and "render_mode" in data:
                return data
        except (OSError, json.JSONDecodeError):
            pass
    # Fallback minimal metadata if preview.json was removed
    layer_path = dst_resolved / _LAYER_NAME
    with rio.open(layer_path) as ds:
        mw, ms, me, mn = transform_bounds(ds.crs, "EPSG:3857", *ds.bounds, densify_pts=21)
        cm = None
        if ds.count == 1:
            try:
                cm = ds.colormap(1)
            except ValueError:
                cm = None
        if cm:
            render_mode, bands, stretch = "colormap", [1], []
        elif ds.count >= 3:
            bands = [1, 2, 3]
            is_u8 = all(ds.dtypes[b - 1] == "uint8" for b in bands)
            render_mode = "rgb"
            stretch = [] if is_u8 else _compute_stretch(ds, bands)
        else:
            render_mode, bands = "gray", [1]
            stretch = _compute_stretch(ds, bands)
        return {
            "bounds3857": [float(mw), float(ms), float(me), float(mn)],
            "render_mode": render_mode,
            "bands": bands,
            "stretch": stretch,
            "nodata": ds.nodata,
        }


def _stretch_band(data: np.ndarray, lo: float, hi: float) -> np.ndarray:
    denom = hi - lo if hi > lo else 1.0
    scaled = (data.astype(np.float64) - lo) * (255.0 / denom)
    return np.clip(np.nan_to_num(scaled, nan=0.0, posinf=255.0, neginf=0.0), 0.0, 255.0).astype(np.uint8)


def tile(folder: Path, z: int, x: int, y: int) -> bytes:
    """Render a single 256x256 RGBA transparent PNG XYZ tile from folder/layer.tif."""
    if any(isinstance(v, bool) or not isinstance(v, int) for v in (z, x, y)):
        raise ValueError("瓦片坐标 z/x/y 必须为整数。")
    if not (0 <= z <= _MAX_ZOOM):
        raise ValueError("瓦片缩放级别超出允许范围。")
    limit = 1 << z
    if not (0 <= x < limit and 0 <= y < limit):
        raise ValueError("瓦片坐标超出当前缩放级别范围。")

    dst_dir = Path(folder)
    if dst_dir.is_symlink() or not dst_dir.is_dir():
        raise ValueError("发布目录不存在或无效。")
    dst_resolved = dst_dir.resolve(strict=True)
    layer_path = dst_resolved / _LAYER_NAME
    if layer_path.is_symlink() or not layer_path.is_file():
        raise ValueError("缺少已发布的 layer.tif。")

    meta = _load_meta(dst_resolved)
    tile_box = _xyz_bounds_3857(z, x, y)
    if not _bounds_intersect(tile_box, meta["bounds3857"]):
        return _transparent_png()

    tw, ts, te, tn = tile_box
    dst_transform = from_bounds(tw, ts, te, tn, _TILE_SIZE, _TILE_SIZE)
    render_mode = meta["render_mode"]
    bands = list(meta["bands"])
    stretch = list(meta.get("stretch") or [])
    resampling = Resampling.nearest if render_mode == "colormap" else Resampling.bilinear

    with rio.Env(GDAL_PAM_ENABLED="NO", GDAL_CACHEMAX=64):
        with rio.open(layer_path) as src:
            colormap = None
            if render_mode == "colormap":
                try:
                    colormap = src.colormap(1)
                except ValueError:
                    colormap = None

            with WarpedVRT(
                src,
                crs="EPSG:3857",
                transform=dst_transform,
                width=_TILE_SIZE,
                height=_TILE_SIZE,
                resampling=resampling,
                add_alpha=(src.nodata is None),
            ) as vrt:
                # Determine alpha mask from VRT mask / nodata / finite values
                vrt_mask = vrt.read_masks(1)
                valid = vrt_mask > 0

                if render_mode == "colormap" and colormap:
                    raw = vrt.read(1)
                    if src.nodata is not None:
                        valid &= raw != src.nodata
                    rgba = np.zeros((_TILE_SIZE, _TILE_SIZE, 4), dtype=np.uint8)
                    unique_vals = np.unique(raw[valid]) if valid.any() else []
                    for v in unique_vals:
                        iv = int(v)
                        color = colormap.get(iv)
                        if color is not None:
                            hit = valid & (raw == v)
                            r, g, b = int(color[0]), int(color[1]), int(color[2])
                            a = int(color[3]) if len(color) > 3 else 255
                            rgba[hit] = (r, g, b, a)
                elif render_mode == "rgb":
                    rgb_data = vrt.read(bands)
                    for i in range(3):
                        ch = rgb_data[i]
                        if np.issubdtype(ch.dtype, np.floating):
                            valid &= np.isfinite(ch)
                        if src.nodata is not None:
                            valid &= ch != src.nodata
                    rgba = np.zeros((_TILE_SIZE, _TILE_SIZE, 4), dtype=np.uint8)
                    for i in range(3):
                        if stretch and i < len(stretch):
                            rgba[:, :, i] = _stretch_band(rgb_data[i], stretch[i][0], stretch[i][1])
                        else:
                            rgba[:, :, i] = rgb_data[i].astype(np.uint8)
                    rgba[:, :, 3] = np.where(valid, 255, 0).astype(np.uint8)
                else:
                    raw = vrt.read(1)
                    if np.issubdtype(raw.dtype, np.floating):
                        valid &= np.isfinite(raw)
                    if src.nodata is not None:
                        valid &= raw != src.nodata
                    lo, hi = stretch[0] if stretch else (0.0, 1.0)
                    gray = _stretch_band(raw, lo, hi)
                    rgba = np.zeros((_TILE_SIZE, _TILE_SIZE, 4), dtype=np.uint8)
                    rgba[:, :, 0] = gray
                    rgba[:, :, 1] = gray
                    rgba[:, :, 2] = gray
                    rgba[:, :, 3] = np.where(valid, 255, 0).astype(np.uint8)

    buf = io.BytesIO()
    Image.fromarray(rgba, mode="RGBA").save(buf, format="PNG")
    return buf.getvalue()
