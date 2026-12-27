"""Controlled local implementations for RunTask, ExportLayersToTIFFDuBatch, and DownloadOSMVectors."""
from __future__ import annotations

import json
import os
from pathlib import Path
import re
import shutil
import subprocess
from tempfile import TemporaryDirectory
from typing import Any
import urllib.parse
import urllib.request
import xml.etree.ElementTree as ET

import rasterio as rio

import engine
import report_tasks

ALLOWED = frozenset({"RunTask", "ExportLayersToTIFFDuBatch", "DownloadOSMVectors"})

# Strictly whitelisted ENVI tasks callable through controlled RunTask.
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

_CLIENT_PATH_RE = re.compile(r"(^[a-zA-Z]:[\\/]|\\\\|^/|\.\.[\\/])")


def _safe_str(val: Any, label: str) -> str:
    s = ("" if val is None else str(val)).strip()
    if _CLIENT_PATH_RE.search(s):
        raise ValueError(f"{label} 不允许包含本地路径")
    return s


def catalog() -> list[dict[str, Any]]:
    return [
        {
            "name": "RunTask",
            "display": "受控任务调度 (RunTask)",
            "category": "任务处理",
            "description": "仅允许调用白名单内的原版 ENVI 无头任务，拒绝任意任务名、路径与命令。",
            "mode": "envi_report",
            "enabled": engine.ENGINE.is_file(),
            "schema": [
                {
                    "name": "task_name",
                    "label": "白名单任务",
                    "display": "白名单任务",
                    "type": "select",
                    "required": True,
                    "default": "GetVersion",
                    "options": list(RUNTASK_WHITELIST),
                    "choices": list(RUNTASK_WHITELIST),
                    "description": "选择要通过受控 RunTask 执行的白名单原版任务。",
                },
                {
                    "name": "task_params",
                    "label": "任务参数 (JSON 对象，可选)",
                    "display": "任务参数 (JSON 对象，可选)",
                    "type": "text",
                    "required": False,
                    "description": "例如 {\"KERNEL_SIZE\": [3, 3]}。",
                },
            ],
        },
        {
            "name": "ExportLayersToTIFFDuBatch",
            "display": "批量导出 GeoTIFF (ExportLayersToTIFFDuBatch)",
            "category": "栅格操作",
            "description": "原版依赖桌面当前显示图层；无头模式下改用原版 ExportRasterToTIFF 对主/辅两景逐景导出。",
            "mode": "envi_report",
            "enabled": engine.ENGINE.is_file(),
            "schema": [
                {
                    "name": "_SECONDARY_RASTER",
                    "label": "第二景栅格（可选）",
                    "display": "第二景栅格（可选）",
                    "type": "secondary_raster",
                    "raw_type": "ENVIRaster",
                    "required": False,
                    "description": "可选同时导出第二景栅格为 GeoTIFF。",
                },
            ],
        },
        {
            "name": "DownloadOSMVectors",
            "display": "获取 OSM 矢量 (DownloadOSMVectors)",
            "category": "ROI与矢量",
            "description": "按小范围 bbox 调用公开 Overpass 服务下载（不上传用户文件），或上传本地 OSM XML 转 GeoJSON 兜底。",
            "mode": "envi_report",
            "enabled": True,
            "schema": [
                {
                    "name": "osm_xml",
                    "label": "本地 OSM XML 兜底文件（可选）",
                    "display": "本地 OSM XML 兜底文件（可选）",
                    "type": "vector_file",
                    "required": False,
                    "description": "离线或公开服务受限时可上传本地 .osm/.xml 文件转为 GeoJSON。",
                },
                {
                    "name": "bbox",
                    "label": "范围 [west, south, east, north]",
                    "display": "范围 [west, south, east, north]",
                    "type": "text",
                    "required": False,
                    "default": "115.86,39.04,115.87,39.05",
                    "description": "仅允许小范围公开查询（跨度不超过 0.1 度）。",
                },
            ],
        },
    ]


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
    w, s, e, n = (float(x) for x in parts)
    if not (-180 <= w < e <= 180 and -90 <= s < n <= 90):
        raise ValueError("bbox 经纬度范围无效")
    if (e - w) > 0.1 or (n - s) > 0.1:
        raise ValueError("仅允许公开小范围查询（跨度不超过 0.1 度）")
    return w, s, e, n


def _export_single_to_tiff(src_path: Path, out_tiff: Path, scratch: Path) -> list[int]:
    staged = engine._stage_ascii_raster(src_path, scratch, f"exp_{out_tiff.stem}")
    dest = scratch / out_tiff.name
    payload = json.dumps({
        "taskName": "ExportRasterToTIFF",
        "inputParameters": {
            "INPUT_RASTER": {"url": staged.as_posix(), "factory": "URLRaster"},
            "OUTPUT_RASTER_URI": dest.as_posix(),
        },
    }).encode("utf-8")
    proc = subprocess.run(
        [str(engine.ENGINE), "ENVI"],
        cwd=scratch,
        input=payload,
        capture_output=True,
        timeout=180,
        env=dict(os.environ, TEMP=str(scratch), TMP=str(scratch), IDL_TMPDIR=str(scratch)),
        creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0),
    )
    if proc.returncode or not dest.is_file():
        err = (proc.stderr or proc.stdout).decode("utf-8", "replace").strip()[:240]
        raise ValueError(f"ExportRasterToTIFF 失败: {err}")
    shutil.copyfile(dest, out_tiff)
    with rio.open(out_tiff) as ds:
        return [ds.width, ds.height, ds.count]


def execute(
    name: str,
    source: str | Path | None,
    outdir: str | Path,
    params: dict[str, Any] | None = None,
    secondary: str | Path | None = None,
    vector: str | Path | None = None,
) -> dict[str, Any]:
    if name not in ALLOWED:
        raise ValueError(f"不支持的任务: {name}")
    params = dict(params or {})
    out_path = Path(outdir).resolve()
    out_path.mkdir(parents=True, exist_ok=True)

    if name == "RunTask":
        target = _safe_str(params.get("task_name") or "GetVersion", "task_name")
        if target not in RUNTASK_WHITELIST:
            raise ValueError(f"拒绝执行非白名单任务: {target}")
        raw_tparams = params.get("task_params")
        tparams: dict[str, Any] = {}
        if isinstance(raw_tparams, dict):
            tparams = raw_tparams
        elif isinstance(raw_tparams, str) and raw_tparams.strip():
            parsed = json.loads(raw_tparams)
            if not isinstance(parsed, dict):
                raise ValueError("task_params 必须为 JSON 对象")
            tparams = parsed
        res = report_tasks.execute(target, source, out_path, params=tparams)
        return {
            "task": "RunTask",
            "delegated_task": target,
            "mode": "envi_report",
            "summary": f"受控 RunTask 已执行白名单任务 {target}",
            "outputParameters": res.get("outputParameters", {}),
            "files": res.get("files", []),
        }

    if name == "ExportLayersToTIFFDuBatch":
        if source is None:
            raise ValueError("ExportLayersToTIFFDuBatch 需要输入主栅格")
        src_p = Path(source).resolve()
        if not src_p.is_file():
            raise ValueError("输入主栅格不存在")
        inputs = [("scene1", src_p)]
        if secondary is not None and str(secondary).strip():
            sec_p = Path(secondary).resolve()
            if not sec_p.is_file():
                raise ValueError("输入第二景栅格不存在")
            inputs.append(("scene2", sec_p))

        files: list[Path] = []
        dims: list[list[int]] = []
        with TemporaryDirectory(prefix="tj_exptiff_") as td:
            scratch = Path(td).resolve()
            for tag, inp in inputs:
                out_tif = out_path / f"{tag}.tif"
                dims.append(_export_single_to_tiff(inp, out_tif, scratch))
                files.append(out_tif)
        return {
            "task": name,
            "mode": "envi_report",
            "alternative": True,
            "substituted_with": "ExportRasterToTIFF",
            "summary": f"替代实现：原版依赖桌面显示图层，已用原版 ExportRasterToTIFF 逐景导出 {len(files)} 个 GeoTIFF",
            "dimensions": dims,
            "files": files,
        }

    # DownloadOSMVectors: public small-bbox download (no user file upload) or local OSM XML fallback
    w, s, e, n = _parse_bbox(params.get("bbox"))
    xml_bytes: bytes | None = None
    origin = ""
    if vector is not None and str(vector).strip():
        vec_p = Path(vector).resolve()
        if not vec_p.is_file():
            raise ValueError("本地 OSM XML 兜底文件不存在")
        xml_bytes = vec_p.read_bytes()
        origin = "local_osm_xml"
    else:
        overpass_q = f'[out:xml][timeout:12];(node({s},{w},{n},{e});way({s},{w},{n},{e}););out body;>;out skel qt;'
        url = "https://overpass-api.de/api/interpreter?data=" + urllib.parse.quote(overpass_q)
        req = urllib.request.Request(url, headers={"User-Agent": "tianjing-local-check/1.0"})
        with urllib.request.urlopen(req, timeout=15) as resp:
            if resp.status != 200:
                raise ValueError(f"Overpass 公开服务返回 HTTP {resp.status}")
            xml_bytes = resp.read(8 * 1024 * 1024)
        origin = "overpass_public"

    geojson = _osm_xml_to_geojson(xml_bytes)
    out_geojson = out_path / "osm_vectors.geojson"
    out_geojson.write_text(json.dumps(geojson, ensure_ascii=False, indent=2), encoding="utf-8")
    return {
        "task": name,
        "mode": "envi_report",
        "alternative": origin == "local_osm_xml",
        "origin": origin,
        "summary": f"OSM 矢量转换完成（来源={origin}，要素数={len(geojson['features'])}）",
        "feature_count": len(geojson["features"]),
        "files": [out_geojson],
    }
