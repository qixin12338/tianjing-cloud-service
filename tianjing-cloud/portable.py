"""Portable cloud processing plugin (zero ENVI dependency)."""
from __future__ import annotations

import json
import math
from pathlib import Path
import platform
import re
from typing import Any
import urllib.parse
import urllib.request
import xml.etree.ElementTree as ET

import numpy as np
import rasterio as rio

RUNTASK_WHITELIST = (
    "GetVersion",
    "LowPassKernel",
    "HighPassKernel",
    "LaplacianKernel",
    "DirectionalKernel",
    "GenerateIndexArray",
    "RasterProperties",
    "RasterStatistics",
)

TOOLS: dict[str, dict[str, Any]] = {
    "RadarBackscatter": {
        "title": "雷达后向散射定标 (RadarBackscatter)",
        "description": "振幅模式取 (DN / C)²，功率模式取 DN / C。C 是产品指定的正数线性除数，不能填写 dB 偏移。",
        "defaults": {
            "mode": "amplitude",
            "calibration_factor": None,
            "output_unit": "db",
        },
        "min_files": 1,
        "max_files": 1,
    },
    "RunTask": {
        "title": "受控任务调度 (RunTask)",
        "description": "安全白名单独立实现 8 个数值/核/统计/查询任务，拒绝任意任务名、路径与 URL。",
        "defaults": {
            "task_name": "GetVersion",
            "task_params": {},
        },
        "min_files": 0,
        "max_files": 1,
    },
    "ExportLayersToTIFFDuBatch": {
        "title": "批量导出 GeoTIFF (ExportLayersToTIFFDuBatch)",
        "description": "将输入的 1 个或多个栅格逐景规范导出为压缩 GeoTIFF。",
        "defaults": {},
        "min_files": 1,
        "max_files": 16,
    },
    "DownloadOSMVectors": {
        "title": "获取 OSM 矢量 (DownloadOSMVectors)",
        "description": "按小范围 bbox 查询固定公开 Overpass 服务，或读取本地 .osm/.xml 文件离线转 GeoJSON。",
        "defaults": {
            "bbox": "115.86,39.04,115.87,39.05",
        },
        "min_files": 0,
        "max_files": 1,
    },
}

_PATH_OR_URL_RE = re.compile(r"(^[a-zA-Z]:[\\/]|\\\\|^/|\.\.[\\/]|https?://|file://)", re.IGNORECASE)
_OVERPASS_URL = "https://overpass-api.de/api/interpreter"


def _reject_path_or_url(val: Any, label: str) -> None:
    if isinstance(val, str) and _PATH_OR_URL_RE.search(val.strip()):
        raise ValueError(f"参数 {label} 不允许包含本地路径或 URL")


def _check_inputs(inputs: list[Path], min_n: int, max_n: int) -> list[Path]:
    paths = [Path(p) for p in inputs]
    if len(paths) < min_n or len(paths) > max_n:
        raise ValueError(f"输入文件数量须在 {min_n} 到 {max_n} 之间")
    names = [p.name for p in paths]
    if len(names) != len(set(names)):
        raise ValueError("同一任务不允许重名输入文件")
    for p in paths:
        if not p.is_file() or p.is_symlink():
            raise ValueError(f"输入文件不可读取: {p.name}")
    return paths


def _radar_backscatter(src: Path, outdir: Path, params: dict[str, Any]) -> list[Path]:
    mode = str(params.get("mode", "amplitude")).strip().lower()
    if mode not in ("amplitude", "power"):
        raise ValueError("mode 必须为 amplitude（振幅）或 power（功率）")
    unit = str(params.get("output_unit", "db")).strip().lower()
    if unit not in ("db", "linear"):
        raise ValueError("output_unit 必须为 db 或 linear")
    try:
        cal = float(params.get("calibration_factor"))
    except (TypeError, ValueError) as exc:
        raise ValueError("calibration_factor 必须为正数") from exc
    if not math.isfinite(cal) or cal <= 0:
        raise ValueError("calibration_factor 必须为有限正数")

    dest = outdir / "radar_backscatter.tif"
    with rio.open(src) as ds:
        profile = ds.profile.copy()
        profile.update(driver="GTiff", dtype="float32", nodata=float("nan"), compress="deflate")
        with rio.open(dest, "w", **profile) as out:
            for b in range(1, ds.count + 1):
                arr = ds.read(b).astype(np.float64)
                mask = np.zeros(arr.shape, dtype=bool)
                if ds.nodata is not None:
                    mask |= np.isnan(arr) if np.isnan(ds.nodata) else (arr == ds.nodata)
                mask |= ~np.isfinite(arr) | (arr < 0) | (ds.read_masks(b) == 0)
                if mode == "amplitude":
                    sigma0 = (arr * arr) / (cal * cal)
                else:
                    sigma0 = arr / cal
                if unit == "db":
                    result = np.full(arr.shape, np.nan, dtype=np.float32)
                    valid = (~mask) & (sigma0 > 0)
                    result[valid] = (10.0 * np.log10(sigma0[valid])).astype(np.float32)
                else:
                    result = sigma0.astype(np.float32)
                    result[mask] = np.nan
                out.write(result, b)
    return [dest]


def _parse_kernel_size(raw: Any) -> tuple[int, int]:
    if raw is None:
        return 3, 3
    if isinstance(raw, (list, tuple)) and len(raw) == 2:
        kx, ky = int(raw[0]), int(raw[1])
    else:
        kx = ky = int(raw)
    if kx < 3 or ky < 3 or kx > 15 or ky > 15 or kx % 2 == 0 or ky % 2 == 0:
        raise ValueError("KERNEL_SIZE 必须为 3-15 的奇数")
    return kx, ky


def _run_whitelisted_task(task_name: str, inputs: list[Path], tparams: dict[str, Any]) -> dict[str, Any]:
    if task_name == "GetVersion":
        return {
            "ENGINE": "tianjing-cloud-portable",
            "PYTHON_VERSION": platform.python_version(),
            "NUMPY_VERSION": np.__version__,
            "RASTERIO_VERSION": rio.__version__,
        }

    if task_name == "LowPassKernel":
        kx, ky = _parse_kernel_size(tparams.get("KERNEL_SIZE"))
        k = np.full((ky, kx), 1.0 / (kx * ky), dtype=float)
        return {"OUTPUT_KERNEL": k.tolist()}

    if task_name == "HighPassKernel":
        kx, ky = _parse_kernel_size(tparams.get("KERNEL_SIZE"))
        k = np.full((ky, kx), -1.0, dtype=float)
        k[ky // 2, kx // 2] = float(kx * ky - 1)
        return {"OUTPUT_KERNEL": k.tolist()}

    if task_name == "LaplacianKernel":
        kx, ky = _parse_kernel_size(tparams.get("KERNEL_SIZE"))
        k = np.zeros((ky, kx), dtype=float)
        cy, cx = ky // 2, kx // 2
        if cy > 0:
            k[cy - 1, cx] = -1.0
        if cy + 1 < ky:
            k[cy + 1, cx] = -1.0
        if cx > 0:
            k[cy, cx - 1] = -1.0
        if cx + 1 < kx:
            k[cy, cx + 1] = -1.0
        k[cy, cx] = -float(np.sum(k))
        return {"OUTPUT_KERNEL": k.tolist()}

    if task_name == "DirectionalKernel":
        kx, ky = _parse_kernel_size(tparams.get("KERNEL_SIZE"))
        angle = float(tparams.get("ANGLE", 45.0))
        rad = math.radians(angle)
        dx, dy = math.cos(rad), math.sin(rad)
        cy, cx = ky // 2, kx // 2
        k = np.zeros((ky, kx), dtype=float)
        for y in range(ky):
            for x in range(kx):
                k[y, x] = (x - cx) * dx + (y - cy) * dy
        return {"OUTPUT_KERNEL": np.round(k, 6).tolist(), "ANGLE": angle}

    if task_name == "GenerateIndexArray":
        n_raw = tparams.get("N_ELEMENTS")
        mn = float(tparams.get("MIN", 0.0))
        inc = tparams.get("INCREMENT")
        mx = tparams.get("MAX")
        if n_raw is not None:
            n = int(n_raw)
            if n < 1 or n > 10000:
                raise ValueError("N_ELEMENTS 须在 1-10000 之间")
            if mx is not None:
                arr = np.linspace(mn, float(mx), n)
            else:
                step = float(inc) if inc is not None else 1.0
                arr = mn + np.arange(n, dtype=float) * step
        elif mx is not None:
            step = float(inc) if inc is not None else 1.0
            if step == 0:
                raise ValueError("INCREMENT 不能为 0")
            arr = np.arange(mn, float(mx) + step * 0.5, step, dtype=float)
        else:
            arr = np.arange(10, dtype=float)
        if bool(tparams.get("REVERSE", False)):
            arr = arr[::-1]
        return {"OUTPUT_ARRAY": arr.tolist()}

    if task_name == "RasterProperties":
        if not inputs:
            raise ValueError("RasterProperties 需要输入 1 个栅格文件")
        with rio.open(inputs[0]) as ds:
            return {
                "NCOLUMNS": ds.width,
                "NROWS": ds.height,
                "NBANDS": ds.count,
                "DATA_TYPE_NAME": str(ds.dtypes[0]),
                "CRS": ds.crs.to_string() if ds.crs else None,
                "BOUNDS": [float(v) for v in ds.bounds],
                "TRANSFORM": [float(v) for v in ds.transform[:6]],
                "NODATA": None if ds.nodata is None else (None if (isinstance(ds.nodata, float) and math.isnan(ds.nodata)) else float(ds.nodata)),
            }

    if task_name == "RasterStatistics":
        if not inputs:
            raise ValueError("RasterStatistics 需要输入 1 个栅格文件")
        with rio.open(inputs[0]) as ds:
            mins, maxs, means, stds = [], [], [], []
            valid_cols = []
            npixels = 0
            for b in range(1, ds.count + 1):
                arr = ds.read(b).astype(np.float64)
                mask = ~np.isfinite(arr)
                if ds.nodata is not None:
                    mask |= np.isnan(arr) if np.isnan(ds.nodata) else (arr == ds.nodata)
                vals = arr[~mask]
                if vals.size == 0:
                    mins.append(None); maxs.append(None); means.append(None); stds.append(None)
                else:
                    mins.append(float(vals.min()))
                    maxs.append(float(vals.max()))
                    means.append(float(vals.mean()))
                    stds.append(float(vals.std()))
                    if b == 1:
                        npixels = int(vals.size)
                valid_cols.append(np.where(mask, np.nan, arr).ravel())
            out: dict[str, Any] = {
                "MIN": mins,
                "MAX": maxs,
                "MEAN": means,
                "STDDEV": stds,
                "NPIXELS": npixels,
            }
            if bool(tparams.get("COMPUTE_COVARIANCE", False)) and len(valid_cols) >= 1:
                mat = np.vstack(valid_cols)
                finite_cols = np.all(np.isfinite(mat), axis=0)
                if finite_cols.sum() >= 2:
                    cov = np.cov(mat[:, finite_cols])
                    cov = np.atleast_2d(cov)
                    out["COVARIANCE"] = cov.tolist()
            return out

    raise ValueError(f"拒绝执行非白名单任务: {task_name}")


def _export_batch(inputs: list[Path], outdir: Path) -> list[Path]:
    files: list[Path] = []
    for idx, src in enumerate(inputs, start=1):
        dest = outdir / f"layer_{idx}.tif"
        with rio.open(src) as ds:
            profile = ds.profile.copy()
            profile.update(driver="GTiff", compress="deflate")
            with rio.open(dest, "w", **profile) as out:
                out.write(ds.read())
                if ds.descriptions:
                    for b, desc in enumerate(ds.descriptions, start=1):
                        if desc:
                            out.set_band_description(b, desc)
        files.append(dest)
    return files


def _osm_xml_to_geojson(xml_bytes: bytes) -> dict[str, Any]:
    root = ET.fromstring(xml_bytes)
    nodes: dict[str, tuple[float, float]] = {}
    features: list[dict[str, Any]] = []
    for node in root.findall("node"):
        nid = node.attrib.get("id")
        lat = node.attrib.get("lat")
        lon = node.attrib.get("lon")
        if not nid or lat is None or lon is None:
            continue
        lon_f, lat_f = float(lon), float(lat)
        nodes[nid] = (lon_f, lat_f)
        tags = {t.attrib.get("k", ""): t.attrib.get("v", "") for t in node.findall("tag") if t.attrib.get("k")}
        if tags:
            features.append({
                "type": "Feature",
                "properties": {"osm_type": "node", "osm_id": nid, **tags},
                "geometry": {"type": "Point", "coordinates": [lon_f, lat_f]},
            })
    for way in root.findall("way"):
        wid = way.attrib.get("id", "")
        refs = [nd.attrib.get("ref", "") for nd in way.findall("nd")]
        coords = [list(nodes[r]) for r in refs if r in nodes]
        if len(coords) < 2:
            continue
        tags = {t.attrib.get("k", ""): t.attrib.get("v", "") for t in way.findall("tag") if t.attrib.get("k")}
        is_closed = len(coords) >= 4 and coords[0] == coords[-1]
        is_area = is_closed and any(k in tags for k in ("building", "landuse", "natural", "leisure", "water"))
        geom = (
            {"type": "Polygon", "coordinates": [coords]}
            if is_area
            else {"type": "LineString", "coordinates": coords}
        )
        features.append({
            "type": "Feature",
            "properties": {"osm_type": "way", "osm_id": wid, **tags},
            "geometry": geom,
        })
    return {"type": "FeatureCollection", "features": features}


def _parse_bbox(raw: Any) -> tuple[float, float, float, float]:
    text = str(raw or "115.86,39.04,115.87,39.05").strip()
    parts = [p.strip() for p in text.split(",") if p.strip()]
    if len(parts) != 4:
        raise ValueError("bbox 必须为 4 个逗号分隔数值: west,south,east,north")
    try:
        w, s, e, n = (float(x) for x in parts)
    except ValueError as exc:
        raise ValueError("bbox 必须为有效数值") from exc
    if not (-180 <= w < e <= 180 and -90 <= s < n <= 90):
        raise ValueError("bbox 经纬度范围无效")
    if (e - w) > 0.1 or (n - s) > 0.1:
        raise ValueError("仅允许公开小范围查询（跨度不超过 0.1 度）")
    return w, s, e, n


def run(tool: str, inputs: list[Path], outdir: Path, params: dict[str, Any] | None = None) -> list[Path]:
    if tool not in TOOLS:
        raise ValueError(f"不支持的工具: {tool}")
    params = dict(params or {})
    for k, v in params.items():
        _reject_path_or_url(v, k)

    spec = TOOLS[tool]
    checked = _check_inputs(inputs, spec["min_files"], spec["max_files"])
    out_path = Path(outdir).resolve()
    out_path.mkdir(parents=True, exist_ok=True)

    if tool == "RadarBackscatter":
        return _radar_backscatter(checked[0], out_path, params)

    if tool == "RunTask":
        task_name = str(params.get("task_name", "GetVersion")).strip()
        if task_name not in RUNTASK_WHITELIST:
            raise ValueError(f"拒绝执行非白名单任务: {task_name}")
        raw_tparams = params.get("task_params") or {}
        if isinstance(raw_tparams, str):
            raw_tparams = json.loads(raw_tparams)
        if not isinstance(raw_tparams, dict):
            raise ValueError("task_params 必须为 JSON 对象")
        for k, v in raw_tparams.items():
            _reject_path_or_url(v, f"task_params.{k}")
        res = _run_whitelisted_task(task_name, checked, raw_tparams)
        dest = out_path / f"runtask_{task_name}.json"
        dest.write_text(
            json.dumps({"task": task_name, "outputParameters": res}, ensure_ascii=False, indent=2),
            encoding="utf-8",
        )
        return [dest]

    if tool == "ExportLayersToTIFFDuBatch":
        return _export_batch(checked, out_path)

    if tool == "DownloadOSMVectors":
        if checked:
            xml_bytes = checked[0].read_bytes()
            origin = "offline_osm_xml"
        else:
            w, s, e, n = _parse_bbox(params.get("bbox"))
            query = f"[out:xml][timeout:12];(node({s},{w},{n},{e});way({s},{w},{n},{e}););out body;>;out skel qt;"
            url = _OVERPASS_URL + "?data=" + urllib.parse.quote(query)
            req = urllib.request.Request(url, headers={"User-Agent": "tianjing-cloud-portable/1.0"})
            try:
                with urllib.request.urlopen(req, timeout=15) as resp:
                    if resp.status != 200:
                        raise ValueError(f"公开 Overpass 服务返回 HTTP {resp.status}")
                    xml_bytes = resp.read(8 * 1024 * 1024)
            except ValueError:
                raise
            except Exception as exc:
                raise ValueError(f"公开 Overpass 下载失败，可上传本地 OSM XML 离线转换: {exc}") from exc
            origin = "overpass_public"
        geojson = _osm_xml_to_geojson(xml_bytes)
        geojson["origin"] = origin
        dest = out_path / "osm_vectors.geojson"
        dest.write_text(json.dumps(geojson, ensure_ascii=False, indent=2), encoding="utf-8")
        return [dest]

    raise ValueError(f"不支持的工具: {tool}")
