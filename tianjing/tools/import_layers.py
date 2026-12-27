import io
import math
from pathlib import Path

import numpy as np
import rasterio
from PIL import Image
from rasterio.enums import Resampling
from rasterio.transform import from_bounds
from rasterio.vrt import WarpedVRT

WEB_MERCATOR_HALF_WORLD = 20037508.342789244
TILE_SIZE = 256


def _transparent_png() -> bytes:
    buf = io.BytesIO()
    Image.new("RGBA", (TILE_SIZE, TILE_SIZE), (0, 0, 0, 0)).save(buf, format="PNG")
    return buf.getvalue()


def _tile_bounds_3857(z: int, x: int, y: int) -> tuple[float, float, float, float]:
    if z < 0 or z > 22 or x < 0 or y < 0 or x >= (1 << z) or y >= (1 << z):
        raise ValueError("无效的瓦片坐标 z/x/y")
    n = 1 << z
    world = 2.0 * WEB_MERCATOR_HALF_WORLD
    tile_span = world / n
    minx = -WEB_MERCATOR_HALF_WORLD + x * tile_span
    maxx = minx + tile_span
    maxy = WEB_MERCATOR_HALF_WORLD - y * tile_span
    miny = maxy - tile_span
    return minx, miny, maxx, maxy


def _pick_raster_path(files: list[Path]) -> Path:
    for ext in (".tif", ".tiff", ".jp2", ".img"):
        for p in files:
            if p.suffix.lower() == ext:
                return p
    # ENVI: rasterio opens the binary data file alongside .hdr
    envi_data_exts = {".dat", ".img", ".bil", ".bip", ".bsq", ""}
    hdrs = [p for p in files if p.suffix.lower() == ".hdr"]
    if hdrs:
        hdr = hdrs[0]
        stem = hdr.stem
        for p in files:
            if p.suffix.lower() in envi_data_exts and (p.stem == stem or p.name.lower() + ".hdr" == hdr.name.lower()):
                return p
        for p in files:
            if p.suffix.lower() in envi_data_exts:
                return p
    raise ValueError("未找到受支持的栅格文件（GeoTIFF 或 ENVI）")


def _hex_to_rgb(color: str | None) -> tuple[int, int, int]:
    if isinstance(color, str) and len(color) == 7 and color.startswith("#"):
        try:
            return int(color[1:3], 16), int(color[3:5], 16), int(color[5:7], 16)
        except ValueError:
            pass
    return (128, 128, 128)


def render_tile(
    item: dict,
    files: list[Path],
    options: dict,
    z: int,
    x: int,
    y: int,
    hidden: set[int] | None = None,
) -> bytes:
    minx, miny, maxx, maxy = _tile_bounds_3857(z, x, y)
    tile_transform = from_bounds(minx, miny, maxx, maxy, TILE_SIZE, TILE_SIZE)
    raster_path = _pick_raster_path(files)
    kind = item.get("kind") or options.get("kind") or "imagery"
    hidden_set = hidden or set()

    resampling = Resampling.nearest if kind == "classification" else Resampling.bilinear

    with rasterio.open(raster_path) as src:
        rpc = {}
        if (not src.crs or src.transform.is_identity) and src.rpcs:
            rpc = dict(src_crs="EPSG:4326", rpcs=src.rpcs)
        with WarpedVRT(
            src, **rpc,
            crs="EPSG:3857",
            transform=tile_transform,
            width=TILE_SIZE,
            height=TILE_SIZE,
            resampling=resampling,
            add_alpha=True,
        ) as vrt:
            mask = vrt.read(vrt.count)  # generated alpha also covers floating rasters
            if not np.any(mask > 0):
                return _transparent_png()

            rgba = np.zeros((TILE_SIZE, TILE_SIZE, 4), dtype=np.uint8)

            if kind == "imagery" and options.get("indexType"):
                values = vrt.read(1).astype(np.float64) / options.get("divisor", 1)
                valid = (mask > 0) & np.isfinite(values)
                # Only the displayed palette saturates. Source values stay unchanged.
                end = (20, 94, 174) if options["indexType"] in ("NDWI", "MNDWI") else (11, 116, 62)
                for channel, color in enumerate(end):
                    rgba[valid, channel] = np.interp(values[valid], [-1, 0, 1],
                                                     [(161, 88, 43)[channel], 245, color])
                rgba[valid, 3] = 255
            elif kind == "classification":
                band = vrt.read(1)
                rows = item.get("dictionary", {}).get("rows", [])
                for idx, row in enumerate(rows):
                    if idx in hidden_set or row.get("source") == "manual":
                        continue
                    code_val = row.get("code")
                    try:
                        target_val = int(code_val)
                    except (TypeError, ValueError):
                        continue
                    hit = (band == target_val) & (mask > 0)
                    if np.any(hit):
                        r, g, b = _hex_to_rgb(row.get("color"))
                        rgba[hit, 0] = r
                        rgba[hit, 1] = g
                        rgba[hit, 2] = b
                        rgba[hit, 3] = 255
            else:
                src_bands = src.count
                read_bands = [1, 2, 3] if src_bands >= 3 else [1]
                if src_bands >= 3 and raster_path.name.upper().startswith("GF1_WFV"):
                    read_bands = [3, 2, 1]
                data = vrt.read(read_bands)
                if len(read_bands) == 1:
                    data = np.repeat(data, 3, axis=0)
                valid = mask > 0
                if data.dtype == np.uint8:
                    rgb = np.transpose(data, (1, 2, 0))
                else:
                    thumb = src.read(
                        read_bands,
                        out_shape=(len(read_bands), min(256, src.height), min(256, src.width)),
                    )
                    thumb_mask = src.read_masks(
                        1,
                        out_shape=(min(256, src.height), min(256, src.width)),
                    ) > 0
                    valid_vals = thumb[:, thumb_mask] if np.any(thumb_mask) else thumb
                    hi = float(np.percentile(valid_vals, 98)) if valid_vals.size else 255.0
                    lo = float(np.percentile(valid_vals, 2)) if valid_vals.size else 0.0
                    if not math.isfinite(hi) or not math.isfinite(lo) or hi <= lo:
                        lo, hi = 0.0, max(float(np.max(valid_vals)) if valid_vals.size else 1.0, 1.0)
                    scaled = np.clip((data.astype(np.float32) - lo) / (hi - lo) * 255.0, 0, 255).astype(np.uint8)
                    rgb = np.transpose(scaled, (1, 2, 0))
                rgba[:, :, :3] = rgb
                rgba[valid, 3] = 255

    buf = io.BytesIO()
    Image.fromarray(rgba, mode="RGBA").save(buf, format="PNG")
    return buf.getvalue()


def vector_features(item: dict, files: list[Path], options: dict) -> dict:
    from intake_vector import read_features

    fc = read_features(files, options)
    rows = [r for r in item.get("dictionary", {}).get("rows", []) if r.get("source") != "manual"]
    typed_lookup = {(type(r.get("code")).__name__, str(r.get("code"))): r for r in rows if r.get("code") is not None}
    str_lookup = {str(r.get("code")): r for r in rows if r.get("code") is not None}

    out_features = []
    for idx, feat in enumerate(fc.get("features", [])):
        props = dict(feat.get("properties") or {})
        code = props.get("code")
        matched = None
        if code is not None:
            matched = typed_lookup.get((type(code).__name__, str(code))) or str_lookup.get(str(code))
        raw_id = props.get("id")
        feat_id = str(raw_id) if raw_id is not None else f"f-{idx}"
        out_props = {
            "id": feat_id,
            "code": code if code is not None else (matched.get("code") if matched else ""),
            "name": (matched.get("name") if matched else None) or props.get("name") or "",
            "color": (matched.get("color") if matched else None) or props.get("color") or "#3388FF",
        }
        out_features.append(
            {
                "type": "Feature",
                "geometry": feat.get("geometry"),
                "properties": out_props,
            }
        )

    return {
        "type": "FeatureCollection",
        "features": out_features,
    }


def point_class(item, files, options, lon, lat):
    if item.get("kind") != "classification" or not (-180 <= lon <= 180 and -90 <= lat <= 90):
        raise ValueError("请选择分类图层内的有效坐标")
    if any(p.suffix.lower() in (".geojson", ".json", ".shp") for p in files):
        from shapely.geometry import Point, shape
        point = Point(lon, lat)
        matches = [f["properties"] for f in vector_features(item, files, options)["features"]
                   if shape(f["geometry"]).covers(point)]
        if len(matches) > 1:
            return {"label": "边界或重叠区，多候选"}
        if not matches:
            return {"label": "无覆盖"}
        return {"label": matches[0]["name"] or str(matches[0]["code"])}
    from rasterio.warp import transform
    with rasterio.open(_pick_raster_path(files)) as src:
        if not src.crs:
            return {"label": "缺坐标系"}
        xs, ys = transform("EPSG:4326", src.crs, [lon], [lat])
        row, col = src.index(xs[0], ys[0])
        if not (0 <= row < src.height and 0 <= col < src.width):
            return {"label": "无覆盖"}
        pixel = src.read(1, window=((row, row+1), (col, col+1)), masked=True)[0, 0]
        if np.ma.is_masked(pixel):
            return {"label": "无效像元"}
        code = int(pixel)
        match = next((r for r in (item.get("dictionary") or {}).get("rows", [])
                      if r.get("source") != "manual" and r["code"] == code), {})
        return {"label": match.get("name") or f"原码 {code}"}
