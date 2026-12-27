"""FengYun satellite product adapter (FY3 MERSI / FY3 VIRR / FY4 AGRI).

1. Always attempts original ENVI `special_tasks.execute(...)` first.
2. If the original task cannot run (e.g. non-production product or license/IDL error),
   falls back to honest read-only HDF/H5/NC subdataset inspection and raw pixel extraction
   via GDAL/rasterio — explicitly marked as uncalibrated (`calibrated=False`).
"""
from __future__ import annotations

import json
from pathlib import Path
import re
from typing import Any

import numpy as np
import rasterio

import special_tasks

FY_TASKS: tuple[str, ...] = (
    "ENVIChinaFY3MERSI",
    "ENVIChinaFY3VIRR",
    "ENVIChinaFY4AGRI",
)

_ALLOWED_SUFFIXES = frozenset({".nc", ".hdf", ".h5", ".hdf5"})

_TASK_META: dict[str, dict[str, str]] = {
    "ENVIChinaFY3MERSI": {
        "display": "风云三号 MERSI 产品读取",
        "description": "优先调用原版 ENVIChinaFY3MERSI；失败时回退至 HDF/H5/NC 子数据集原始像元提取（不做辐射定标）。",
    },
    "ENVIChinaFY3VIRR": {
        "display": "风云三号 VIRR 产品读取",
        "description": "优先调用原版 ENVIChinaFY3VIRR；失败时回退至 HDF/H5/NC 子数据集原始像元提取（不做辐射定标）。",
    },
    "ENVIChinaFY4AGRI": {
        "display": "风云四号 AGRI 产品读取",
        "description": "优先调用原版 ENVIChinaFY4AGRI；失败时回退至 HDF/H5/NC 子数据集原始像元提取（不做辐射定标）。",
    },
}


def catalog() -> list[dict[str, Any]]:
    items: list[dict[str, Any]] = []
    for name in FY_TASKS:
        meta = _TASK_META[name]
        schema: list[dict[str, Any]] = [
            {
                "name": "PRODUCT",
                "type": "vector_file",
                "label": "风云卫星原始产品（.hdf / .h5 / .nc）",
                "required": True,
            },
            {
                "name": "subdataset",
                "type": "string",
                "label": "子数据集名称（备用提取时使用，留空选首个）",
                "required": False,
                "default": "",
            },
        ]
        if name.endswith("AGRI"):
            schema.append({
                "name": "calibrate",
                "type": "bool",
                "label": "原版定标开关（备用流程忽略，不做定标）",
                "required": False,
                "default": False,
            })
        else:
            schema.append({
                "name": "export_dataset_type",
                "type": "string_list",
                "label": "原版导出数据集类型",
                "required": False,
                "default": [],
            })
        items.append({
            "name": name,
            "display": meta["display"],
            "category": "传感器及模型",
            "description": meta["description"],
            "mode": "envi_report",
            "enabled": True,
            "schema": schema,
        })
    return items


def _reject_path_params(params: dict[str, Any]) -> None:
    for k, v in params.items():
        if isinstance(v, str) and ("://" in v or ":\\" in v or ":/" in v or ".." in v):
            raise ValueError(f"参数 {k} 禁止包含路径或外部地址")


def _clean_subdataset_label(raw_uri: str) -> str:
    """Strip driver prefix and local filesystem path from GDAL subdataset URI."""
    # e.g. netcdf:"C:\...\fy.nc":NOMChannel01 -> NOMChannel01
    # e.g. HDF5:"C:\...\fy.h5"://Data/EV_250 -> //Data/EV_250
    m = re.search(r'"[^"]+"\s*:\s*(.+)$', raw_uri)
    if m:
        return m.group(1).strip()
    parts = raw_uri.split(":")
    return parts[-1].strip() if len(parts) >= 2 else Path(raw_uri).name


def _select_subdataset(subdatasets: list[str], requested: str) -> tuple[str, str, list[str]]:
    clean_labels = [_clean_subdataset_label(s) for s in subdatasets]
    req = requested.strip()
    if not req:
        return subdatasets[0], clean_labels[0], clean_labels
    req_low = req.lower()
    for raw_uri, label in zip(subdatasets, clean_labels):
        if label.lower() == req_low or label.lower().endswith("/" + req_low) or req_low in label.lower():
            return raw_uri, label, clean_labels
    raise ValueError(f"未找到子数据集 {req}，可选: {', '.join(clean_labels[:12])}")


def _extract_subdataset_raw(
    name: str,
    product: Path,
    out_dir: Path,
    requested_subdataset: str,
) -> tuple[dict[str, Any], list[Path]]:
    with rasterio.open(product) as ds:
        sds_list = list(ds.subdatasets)

    if sds_list:
        target_uri, selected_label, clean_labels = _select_subdataset(sds_list, requested_subdataset)
    else:
        target_uri = str(product)
        selected_label = product.name
        clean_labels = [product.name]

    with rasterio.open(target_uri) as sds:
        dtype = sds.dtypes[0]
        prof = {
            "driver": "GTiff",
            "height": int(sds.height),
            "width": int(sds.width),
            "count": int(sds.count),
            "dtype": dtype,
            "compress": "deflate",
        }
        if sds.crs is not None:
            prof["crs"] = sds.crs
        if not sds.transform.is_identity:
            prof["transform"] = sds.transform
        if sds.nodata is not None:
            prof["nodata"] = sds.nodata

        raw_tif = out_dir / f"{name.lower()}_raw.tif"
        min_val = max_val = None
        with rasterio.open(raw_tif, "w", tiled=True, blockxsize=512, blockysize=512, **prof) as dst:
            for bi in sds.indexes:
                dst.set_band_description(bi, f"{selected_label}_B{bi}_RAW")
                for _, win in dst.block_windows(bi):
                    block = sds.read(bi,window=win)
                    dst.write(block,bi,window=win)
                    values = block[np.isfinite(block)]
                    if values.size:
                        low,high = float(values.min()),float(values.max())
                        min_val = low if min_val is None else min(low,min_val)
                        max_val = high if max_val is None else max(high,max_val)

    report_data: dict[str, Any] = {
        "task": name,
        "selected_subdataset": selected_label,
        "subdatasets": clean_labels,
        "calibrated": False,
        "warning": "仅提取子数据集原始像元值，未完成辐射定标、亮温换算或地理精校",
        "width": prof["width"],
        "height": prof["height"],
        "band_count": prof["count"],
        "dtype": dtype,
        "raw_min": min_val,
        "raw_max": max_val,
    }
    report_path = out_dir / f"{name.lower()}_subdatasets.json"
    report_path.write_text(json.dumps(report_data, ensure_ascii=False, indent=2), encoding="utf-8")

    return report_data, [raw_tif, report_path]


def execute(
    name: str,
    source: Path | None,
    outdir: Path,
    params: dict[str, Any] | None = None,
    secondary: Path | None = None,
    vector: Path | None = None,
) -> dict[str, Any]:
    if name not in FY_TASKS:
        raise ValueError(f"不支持的风云任务: {name}")

    params = dict(params or {})
    _reject_path_params(params)

    product_raw = vector if vector is not None else source
    if product_raw is None:
        raise ValueError(f"{name} 需要提供 HDF/H5/NC 风云产品文件")
    product = Path(product_raw)
    if product.is_symlink() or not product.is_file():
        raise ValueError("产品文件不存在或为符号链接")
    if product.suffix.lower() not in _ALLOWED_SUFFIXES:
        raise ValueError(f"不支持的产品扩展名 {product.suffix}，仅支持 .hdf/.h5/.hdf5/.nc")

    out_dir = Path(outdir)
    out_dir.mkdir(parents=True, exist_ok=True)

    # 1. Always try original ENVI special_tasks.execute(...) first
    orig_params = {k: v for k, v in params.items() if k != "subdataset"}
    orig_error = ""
    try:
        res = special_tasks.execute(name, source, out_dir, orig_params, secondary=secondary, vector=product)
        res["status"] = "passed"
        return res
    except Exception as exc:
        orig_error = str(exc)[:300]

    # 2. Honest fallback: raw HDF/H5/NC subdataset selection & extraction (no calibration)
    requested_subdataset = str(params.get("subdataset") or "").strip()
    report_data, out_files = _extract_subdataset_raw(name, product, out_dir, requested_subdataset)

    return {
        "task": name,
        "status": "alternative",
        "substituted_with": "rasterio_subdataset_raw_extract",
        "original_error": orig_error,
        "note": "原版风云任务未通过，已改用备用流程提取子数据集原始像元值（未完成辐射定标）",
        "summary": (
            f"{name} 备用提取子数据集 {report_data['selected_subdataset']}"
            f"（{report_data['width']}x{report_data['height']}，{report_data['dtype']}，未定标）"
        ),
        "outputs": report_data,
        "files": out_files,
    }
