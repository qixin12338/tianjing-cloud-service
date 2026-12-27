import json
import math
import os
import pathlib
import threading
import numpy as np
import rasterio
from rasterio.enums import Resampling
from rasterio.vrt import WarpedVRT
from rasterio.warp import transform_bounds
from rasterio.windows import Window


DEFAULT_GF1_DIR = pathlib.Path(r"D:\AI项目\挑战杯\GF1_WFV2_E115.6_N39.3_20160508_L1A0001571436")
DEFAULT_OUT_DIR = pathlib.Path(__file__).resolve().parent.parent / ".local-imagery"
INDEX_LOCK = threading.Lock()


def find_gf1_tiff(source_dir: pathlib.Path) -> pathlib.Path:
    for ext in ("*.tiff", "*.tif"):
        matches = sorted(source_dir.glob(ext))
        if matches:
            return matches[0]
    raise FileNotFoundError(f"未在 {source_dir} 找到 GF1 GeoTIFF 文件")


def compute_percentiles(src: rasterio.DatasetReader, bands=(3, 2, 1)) -> list[tuple[float, float]]:
    scale = max(1, max(src.width, src.height) // 1024)
    out_h = max(1, src.height // scale)
    out_w = max(1, src.width // scale)
    limits: list[tuple[float, float]] = []
    for b in bands:
        arr = src.read(b, out_shape=(out_h, out_w), resampling=Resampling.nearest).astype(np.float32)
        valid = arr[arr > 0]
        if valid.size == 0:
            limits.append((0.0, 255.0))
        else:
            p2, p98 = np.percentile(valid, [2, 98])
            if p98 <= p2:
                p98 = p2 + 1.0
            limits.append((float(p2), float(p98)))
    return limits


def stretch_to_uint8(arr: np.ndarray, p_low: float, p_high: float) -> np.ndarray:
    scaled = (arr.astype(np.float32) - p_low) / (p_high - p_low) * 255.0
    return np.clip(scaled, 1, 255).astype(np.uint8)


def prepare_geotiff(
    src_path: pathlib.Path,
    out_root: pathlib.Path,
    image_id: str = "gf1-20160508",
    name: str = "GF1 WFV2 2016-05-08",
    year: int = 2016,
    description: str = "20160508 GF1 WFV2 真彩 RGB(3-2-1) RPC 重投影预览，未精校不作量测",
    require_gtiff: bool = False,
) -> dict:
    img_dir = out_root / image_id
    img_dir.mkdir(parents=True, exist_ok=True)
    cog_path = img_dir / "cog.tif"

    open_kw = {"driver": "GTiff"} if require_gtiff else {}
    if __package__:
        from .intake_raster import satellite_metadata
    else:
        from intake_raster import satellite_metadata
    with rasterio.open(src_path, **open_kw) as src:
        metadata = satellite_metadata(src, {"originalName": name, "year": year}, [])
        metadata.update(width=src.width, height=src.height, bandCount=src.count,
                        format=src.driver, crs=str(src.crs) if src.crs else None)
        rpcs = src.rpcs
        has_crs = src.crs is not None
        if not has_crs and rpcs is None:
            raise ValueError("输入影像既无 CRS 也无 RPC，无法重投影")

        bands = (3, 2, 1) if src.count >= 3 else (1, 1, 1)
        limits = compute_percentiles(src, bands)

        vrt_kw = {
            "crs": "EPSG:3857",
            "resampling": Resampling.bilinear,
            "src_nodata": src.nodata if src.nodata is not None else 0,
            "nodata": 0,
        }
        if rpcs is not None and not has_crs:
            vrt_kw["src_crs"] = "EPSG:4326"
            vrt_kw["rpcs"] = rpcs
            vrt_kw["warp_extras"] = {"RPC_HEIGHT": "0"}
        else:
            vrt_kw["src_crs"] = src.crs

        with WarpedVRT(src, **vrt_kw) as vrt:
            dst_w, dst_h = vrt.width, vrt.height
            dst_transform = vrt.transform
            profile = {
                "driver": "GTiff",
                "dtype": "uint8",
                "count": 4,
                "width": dst_w,
                "height": dst_h,
                "crs": "EPSG:3857",
                "transform": dst_transform,
                "tiled": True,
                "blockxsize": 256,
                "blockysize": 256,
                "compress": "deflate",
                "BIGTIFF": "IF_SAFER",
            }

            chunk = 1024
            with rasterio.open(cog_path, "w", **profile) as dst:
                for y0 in range(0, dst_h, chunk):
                    win_h = min(chunk, dst_h - y0)
                    for x0 in range(0, dst_w, chunk):
                        win_w = min(chunk, dst_w - x0)
                        win = Window(x0, y0, win_w, win_h)
                        valid_mask = np.zeros((win_h, win_w), dtype=bool)
                        out_bands = []
                        for b, (p_low, p_high) in zip(bands, limits):
                            raw_block = vrt.read(b, window=win)
                            valid_mask |= raw_block > 0
                            stretched = np.where(
                                raw_block > 0, stretch_to_uint8(raw_block, p_low, p_high), 0
                            ).astype(np.uint8)
                            out_bands.append(stretched)
                        alpha = np.where(valid_mask, 255, 0).astype(np.uint8)
                        out_bands.append(alpha)
                        dst.write(np.stack(out_bands, axis=0), window=win)

                dst.build_overviews([2, 4, 8, 16, 32, 64], Resampling.average)

        with rasterio.open(cog_path) as check_ds:
            west, south, east, north = transform_bounds("EPSG:3857", "EPSG:4326", *check_ds.bounds)

    res_m = abs(dst_transform.a)
    max_zoom = max(10, min(18, int(math.ceil(math.log2(156543.033928 / max(res_m, 0.5))))))

    entry = {
        "id": image_id,
        "name": name,
        "year": year,
        "bounds": [round(west, 6), round(south, 6), round(east, 6), round(north, 6)],
        "tileUrl": f"/api/imagery/{image_id}/{{z}}/{{x}}/{{y}}.png",
        "description": description,
        "maxZoom": max_zoom,
        "metadata": metadata,
        "cogPath": f"{image_id}/cog.tif",
    }

    with INDEX_LOCK:
        index_path = out_root / "index.json"
        items = []
        if index_path.exists():
            items = json.loads(index_path.read_text(encoding="utf-8")).get("images", [])
        items = [item for item in items if item.get("id") != image_id]
        items.append(entry)
        tmp_idx = out_root / f"index.{os.getpid()}.{threading.get_ident()}.tmp"
        tmp_idx.write_text(json.dumps({"images": items}, ensure_ascii=False, indent=2), encoding="utf-8")
        os.replace(tmp_idx, index_path)

    return entry


if __name__ == "__main__":
    src_tiff = find_gf1_tiff(DEFAULT_GF1_DIR)
    result = prepare_geotiff(src_tiff, DEFAULT_OUT_DIR)
    print(json.dumps(result, ensure_ascii=False, indent=2))
