"""Independent cloud FengYun satellite processor (no ENVI dependency).

Tools (preserving original IDs):
- ENVIChinaFY3MERSI
- ENVIChinaFY3VIRR
- ENVIChinaFY4AGRI

Supports:
- HDF5 / NetCDF / GDAL subdataset discovery & selection
- Fill-value masking (_FillValue / missing_value / FillValue / explicit fill_value -> NaN)
- Honest calibration modes:
    * "none": raw values only (calibrated=False)
    * "linear": explicit scale_factor & add_offset (calibrated=True)
    * "lut": product lookup table dataset (e.g. CALChannel01) (calibrated=True)
    * "auto": reads scale_factor/add_offset (or Slope/Intercept) from dataset attrs or LUT;
              refuses to fake calibration with ValueError if absent!
- Spatial metadata extraction (CRS, affine transform, 2D lon/lat bounds)
- Quality flag annotations & explicit unverified-boundary metadata
"""
from __future__ import annotations

import json
import math
from pathlib import Path
from typing import Any

import numpy as np
import rasterio
from rasterio.transform import from_bounds

try:
    import h5py  # type: ignore[import-not-found]
except Exception:  # pragma: no cover - optional until .venv finishes installing
    h5py = None

try:
    import netCDF4  # type: ignore[import-not-found]
except Exception:  # pragma: no cover - optional until .venv finishes installing
    netCDF4 = None

_ALLOWED_EXTS = frozenset({".h5", ".hdf5", ".hdf", ".nc", ".nc4", ".cdf"})
_CALIBRATE_MODES = frozenset({"none", "linear", "lut", "auto"})
_QA_HINTS = ("qa", "quality", "cloud", "dqf", "flag", "mask")
_LON_HINTS = ("longitude", "lon", "long")
_LAT_HINTS = ("latitude", "lat")

_UNVERIFIED_NOTE = (
    "本模块为无 ENVI 独立技术实现：未复核具体卫星产品业务定标精度、"
    "FY4A/B 官方行列号标称投影查找表（GEO）及云掩膜业务阈值；"
    "若缺官方定标系数或查找表，严禁冒充已完成定标。"
)


def _default_params() -> dict[str, Any]:
    return {
        "dataset": "",
        "calibrate": "none",
        "scale_factor": None,
        "add_offset": None,
        "lut_dataset": "",
        "fill_value": None,
    }


TOOLS: dict[str, dict[str, Any]] = {
    "ENVIChinaFY3MERSI": {
        "title": "风云三号 MERSI 独立读取与定标",
        "description": "支持 HDF/H5/NC 子数据集选择、填充值掩膜、显式线性定标或产品系数/查找表定标、空间信息与质量标注（缺定标信息拒绝冒充定标）。",
        "defaults": _default_params(),
        "min_files": 1,
        "max_files": 1,
    },
    "ENVIChinaFY3VIRR": {
        "title": "风云三号 VIRR 独立读取与定标",
        "description": "支持 HDF/H5/NC 子数据集选择、填充值掩膜、显式线性定标或产品系数/查找表定标、空间信息与质量标注（缺定标信息拒绝冒充定标）。",
        "defaults": _default_params(),
        "min_files": 1,
        "max_files": 1,
    },
    "ENVIChinaFY4AGRI": {
        "title": "风云四号 AGRI 独立读取与定标",
        "description": "支持 HDF/H5/NC 子数据集选择、填充值掩膜、显式线性定标或产品系数/查找表定标、空间信息与质量标注（缺定标信息拒绝冒充定标）。",
        "defaults": _default_params(),
        "min_files": 1,
        "max_files": 1,
    },
}


def _reject_path_or_url(params: dict[str, Any]) -> None:
    for k, v in params.items():
        if isinstance(v, str) and ("://" in v or ":\\" in v or ":/" in v or ".." in v):
            raise ValueError(f"参数 {k} 禁止包含路径穿越或外部地址")


def _as_float(val: Any, label: str) -> float:
    if isinstance(val, bool):
        raise ValueError(f"{label} 必须为有限数值")
    try:
        num = float(np.asarray(val).reshape(-1)[0])
    except Exception as exc:
        raise ValueError(f"{label} 必须为有限数值") from exc
    if not math.isfinite(num):
        raise ValueError(f"{label} 必须为有限数值")
    return num


def _pick_attr(attrs: dict[str, Any], keys: tuple[str, ...]) -> Any:
    lower_map = {str(k).lower(): v for k, v in attrs.items()}
    for k in keys:
        if k.lower() in lower_map:
            return lower_map[k.lower()]
    return None


def _select_name(names: list[str], requested: str, label: str = "数据集") -> str:
    if not names:
        raise ValueError(f"文件中未发现可用{label}")
    req = requested.strip()
    if not req:
        return names[0]
    req_low = req.lower()
    for n in names:
        if n.lower() == req_low or n.lower().endswith("/" + req_low):
            return n
    for n in names:
        if req_low in n.lower():
            return n
    raise ValueError(f"未找到{label} {req}，可选: {', '.join(names[:12])}")


def _to_3d(arr: np.ndarray) -> np.ndarray:
    if arr.ndim == 2:
        return arr[np.newaxis, :, :]
    if arr.ndim == 3:
        return arr
    raise ValueError(f"仅支持二维或三维科学数据集，当前维度为 {arr.ndim}")


def _bounds_from_lon_lat(lon: np.ndarray | None, lat: np.ndarray | None) -> tuple[list[float] | None, Any | None]:
    if lon is None or lat is None:
        return None, None
    lo = np.asarray(lon, dtype=np.float64)
    la = np.asarray(lat, dtype=np.float64)
    valid = np.isfinite(lo) & np.isfinite(la) & (lo >= -180) & (lo <= 180) & (la >= -90) & (la <= 90)
    if not np.any(valid):
        return None, None
    w, e = float(np.min(lo[valid])), float(np.max(lo[valid]))
    s, n = float(np.min(la[valid])), float(np.max(la[valid]))
    if w >= e or s >= n:
        return [w, s, e, n], None
    return [w, s, e, n], (w, s, e, n)


def _read_via_h5py(path: Path, req_ds: str, req_lut: str) -> dict[str, Any]:
    datasets: dict[str, Any] = {}
    with h5py.File(path, "r") as hf:
        def visit(name: str, obj: Any) -> None:
            if isinstance(obj, h5py.Dataset) and obj.ndim in (1, 2, 3) and np.issubdtype(obj.dtype, np.number):
                datasets[name] = obj

        hf.visititems(visit)
        data_names = [k for k, v in datasets.items() if v.ndim in (2, 3) and not any(h in k.lower() for h in _LON_HINTS + _LAT_HINTS)]
        if not data_names:
            data_names = [k for k, v in datasets.items() if v.ndim in (2, 3)]
        selected = _select_name(data_names, req_ds, "数据集")
        obj = datasets[selected]
        arr = np.asarray(obj[()])
        attrs = {str(k): v for k, v in obj.attrs.items()}

        lut_arr: np.ndarray | None = None
        lut_name: str | None = None
        if req_lut:
            lut_name = _select_name(list(datasets.keys()), req_lut, "定标查找表")
            lut_arr = np.asarray(datasets[lut_name][()]).reshape(-1)
        else:
            cand_lut = [k for k in datasets if k.lower() in (f"cal_{selected.lower()}", f"cal{selected.lower()}")]
            if cand_lut:
                lut_name = cand_lut[0]
                lut_arr = np.asarray(datasets[lut_name][()]).reshape(-1)

        lon_name = next((k for k in datasets if any(h in k.split("/")[-1].lower() for h in _LON_HINTS)), None)
        lat_name = next((k for k in datasets if any(h in k.split("/")[-1].lower() for h in _LAT_HINTS)), None)
        lon = np.asarray(datasets[lon_name][()]) if lon_name else None
        lat = np.asarray(datasets[lat_name][()]) if lat_name else None

        qa_summary: dict[str, Any] = {}
        for k, v in datasets.items():
            if k != selected and any(h in k.split("/")[-1].lower() for h in _QA_HINTS):
                qv = np.asarray(v[()])
                uniq, cnts = np.unique(qv[np.isfinite(qv)] if np.issubdtype(qv.dtype, np.floating) else qv, return_counts=True)
                qa_summary[k] = {str(int(u) if np.isfinite(u) and float(u).is_integer() else u): int(c) for u, c in zip(uniq[:12], cnts[:12])}

    return {
        "backend": "h5py",
        "selected": selected,
        "available": data_names,
        "arr": arr,
        "attrs": attrs,
        "lut_name": lut_name,
        "lut_arr": lut_arr,
        "lon": lon,
        "lat": lat,
        "crs": None,
        "transform": None,
        "qa_summary": qa_summary,
    }


def _read_via_netcdf4(path: Path, req_ds: str, req_lut: str) -> dict[str, Any]:
    with netCDF4.Dataset(path, "r") as ds:
        all_vars: dict[str, Any] = {}

        def collect(grp: Any, prefix: str = "") -> None:
            for vname, var in grp.variables.items():
                full = f"{prefix}/{vname}" if prefix else vname
                all_vars[full] = var
            for gname, sub in grp.groups.items():
                collect(sub, f"{prefix}/{gname}" if prefix else gname)

        collect(ds)
        num_vars = {k: v for k, v in all_vars.items() if v.ndim in (1, 2, 3) and np.issubdtype(v.dtype, np.number)}
        data_names = [
            k for k, v in num_vars.items()
            if v.ndim in (2, 3) and not any(h == k.split("/")[-1].lower() for h in _LON_HINTS + _LAT_HINTS)
        ]
        if not data_names:
            data_names = [k for k, v in num_vars.items() if v.ndim in (2, 3)]
        selected = _select_name(data_names, req_ds, "数据集")
        var = num_vars[selected]
        # Disable auto mask/scale so our module controls fill masking & calibration explicitly
        var.set_auto_maskandscale(False)
        arr = np.asarray(var[:])
        attrs = {str(k): var.getncattr(k) for k in var.ncattrs()}

        lut_arr: np.ndarray | None = None
        lut_name: str | None = None
        if req_lut:
            lut_name = _select_name(list(num_vars.keys()), req_lut, "定标查找表")
            lv = num_vars[lut_name]
            lv.set_auto_maskandscale(False)
            lut_arr = np.asarray(lv[:]).reshape(-1)
        else:
            cand_lut = [k for k in num_vars if k.lower() in (f"cal_{selected.lower()}", f"cal{selected.lower()}")]
            if cand_lut:
                lut_name = cand_lut[0]
                lv = num_vars[lut_name]
                lv.set_auto_maskandscale(False)
                lut_arr = np.asarray(lv[:]).reshape(-1)

        lon_name = next((k for k in num_vars if k.split("/")[-1].lower() in _LON_HINTS), None)
        lat_name = next((k for k in num_vars if k.split("/")[-1].lower() in _LAT_HINTS), None)
        lon = np.asarray(num_vars[lon_name][:]) if lon_name else None
        lat = np.asarray(num_vars[lat_name][:]) if lat_name else None

        qa_summary: dict[str, Any] = {}
        for k, v in num_vars.items():
            if k != selected and any(h in k.split("/")[-1].lower() for h in _QA_HINTS):
                v.set_auto_maskandscale(False)
                qv = np.asarray(v[:])
                uniq, cnts = np.unique(qv[np.isfinite(qv)] if np.issubdtype(qv.dtype, np.floating) else qv, return_counts=True)
                qa_summary[k] = {str(int(u) if np.isfinite(u) and float(u).is_integer() else u): int(c) for u, c in zip(uniq[:12], cnts[:12])}

    return {
        "backend": "netCDF4",
        "selected": selected,
        "available": data_names,
        "arr": arr,
        "attrs": attrs,
        "lut_name": lut_name,
        "lut_arr": lut_arr,
        "lon": lon,
        "lat": lat,
        "crs": None,
        "transform": None,
        "qa_summary": qa_summary,
    }


def _read_via_rasterio(path: Path, req_ds: str, req_lut: str) -> dict[str, Any]:
    with rasterio.open(path) as ds:
        sds_list = list(ds.subdatasets)

    if sds_list:
        def short_name(uri: str) -> str:
            parts = uri.split(":")
            return parts[-1].strip() if len(parts) >= 2 else Path(uri).name

        short_names = [short_name(u) for u in sds_list]
        chosen_short = _select_name(short_names, req_ds, "子数据集")
        target_uri = sds_list[short_names.index(chosen_short)]

        lut_arr: np.ndarray | None = None
        lut_name: str | None = None
        if req_lut:
            lut_short = _select_name(short_names, req_lut, "定标查找表")
            lut_uri = sds_list[short_names.index(lut_short)]
            with rasterio.open(lut_uri) as lds:
                lut_arr = np.asarray(lds.read()).reshape(-1)
                lut_name = lut_short
        available = short_names
        selected = chosen_short
    else:
        target_uri = str(path)
        available = [path.name]
        selected = path.name
        lut_arr = None
        lut_name = None

    with rasterio.open(target_uri) as sds:
        arr = sds.read()
        tags = dict(sds.tags())
        attrs: dict[str, Any] = dict(tags)
        if sds.nodata is not None:
            attrs.setdefault("_FillValue", sds.nodata)
        if sds.scales and sds.scales[0] != 1.0:
            attrs.setdefault("scale_factor", sds.scales[0])
        if sds.offsets and sds.offsets[0] != 0.0:
            attrs.setdefault("add_offset", sds.offsets[0])
        crs = sds.crs
        transform = None if sds.transform.is_identity else sds.transform

    return {
        "backend": "rasterio",
        "selected": selected,
        "available": available,
        "arr": arr,
        "attrs": attrs,
        "lut_name": lut_name,
        "lut_arr": lut_arr,
        "lon": None,
        "lat": None,
        "crs": crs,
        "transform": transform,
        "qa_summary": {},
    }


def _read_product(path: Path, req_ds: str, req_lut: str) -> dict[str, Any]:
    ext = path.suffix.lower()
    if ext in (".h5", ".hdf5", ".hdf") and h5py is not None:
        return _read_via_h5py(path, req_ds, req_lut)
    if ext in (".nc", ".nc4", ".cdf") and netCDF4 is not None:
        return _read_via_netcdf4(path, req_ds, req_lut)
    return _read_via_rasterio(path, req_ds, req_lut)


def run(tool: str, inputs: list[Path], outdir: Path, params: dict[str, Any]) -> list[Path]:
    if tool not in TOOLS:
        raise ValueError(f"不支持的风云工具: {tool}")
    if not isinstance(inputs, list) or len(inputs) != 1:
        raise ValueError(f"{tool} 仅接受 1 个本地 HDF/H5/NC 文件")
    params = dict(params or {})
    _reject_path_or_url(params)

    src = Path(inputs[0])
    if src.is_symlink() or not src.is_file():
        raise ValueError("输入文件不存在或为符号链接")
    if src.suffix.lower() not in _ALLOWED_EXTS:
        raise ValueError(f"不支持的风云产品格式 {src.suffix}，仅支持 .h5/.hdf5/.hdf/.nc/.nc4/.cdf")

    cal_mode = str(params.get("calibrate") or "none").strip().lower()
    if cal_mode not in _CALIBRATE_MODES:
        raise ValueError(f"不支持的定标模式 {cal_mode}，可选: none / linear / lut / auto")

    req_ds = str(params.get("dataset") or "").strip()
    req_lut = str(params.get("lut_dataset") or "").strip()

    info = _read_product(src, req_ds, req_lut)
    arr3 = _to_3d(np.asarray(info["arr"]))
    raw_dtype = str(arr3.dtype)
    attrs: dict[str, Any] = info["attrs"]

    # 1. Fill-value masking
    fill_raw = params.get("fill_value")
    if fill_raw is None:
        fill_raw = _pick_attr(attrs, ("_FillValue", "missing_value", "FillValue", "fill_value"))
    fill_val: float | None = _as_float(fill_raw, "fill_value") if fill_raw is not None else None

    out = arr3.astype(np.float32, copy=True)
    valid_mask = np.isfinite(out)
    if fill_val is not None:
        valid_mask &= arr3 != fill_val
    masked_count = int(np.sum(~valid_mask))
    total_count = int(out.size)
    out[~valid_mask] = np.nan

    # 2. Honest calibration (refuse to fake if requested without coefficients/LUT)
    calibrated = False
    cal_detail: dict[str, Any] = {"mode": cal_mode}

    if cal_mode == "linear":
        if params.get("scale_factor") is None or params.get("add_offset") is None:
            raise ValueError("线性定标（calibrate=linear）必须显式提供 scale_factor 与 add_offset，拒绝冒充定标")
        scale = _as_float(params["scale_factor"], "scale_factor")
        offset = _as_float(params["add_offset"], "add_offset")
        out[valid_mask] = out[valid_mask] * scale + offset
        calibrated = True
        cal_detail.update({"source": "explicit_params", "scale_factor": scale, "add_offset": offset})

    elif cal_mode == "lut":
        lut = info["lut_arr"]
        if lut is None or lut.size == 0:
            raise ValueError("查找表定标（calibrate=lut）缺少可用的 lut_dataset 定标表，拒绝冒充定标")
        idx = np.round(arr3).astype(np.int64)
        in_range = valid_mask & (idx >= 0) & (idx < lut.size)
        cal_out = np.full_like(out, np.nan, dtype=np.float32)
        cal_out[in_range] = lut[idx[in_range]].astype(np.float32)
        out = cal_out
        valid_mask = np.isfinite(out)
        masked_count = int(np.sum(~valid_mask))
        calibrated = True
        cal_detail.update({"source": "lut_dataset", "lut_dataset": info["lut_name"], "lut_length": int(lut.size)})

    elif cal_mode == "auto":
        attr_scale = _pick_attr(attrs, ("scale_factor", "Slope", "slope", "ScaleFactor"))
        attr_offset = _pick_attr(attrs, ("add_offset", "Intercept", "intercept", "AddOffset"))
        if attr_scale is not None and attr_offset is not None:
            scale = _as_float(attr_scale, "scale_factor")
            offset = _as_float(attr_offset, "add_offset")
            out[valid_mask] = out[valid_mask] * scale + offset
            calibrated = True
            cal_detail.update({"source": "dataset_attrs", "scale_factor": scale, "add_offset": offset})
        elif info["lut_arr"] is not None and info["lut_arr"].size > 0:
            lut = info["lut_arr"]
            idx = np.round(arr3).astype(np.int64)
            in_range = valid_mask & (idx >= 0) & (idx < lut.size)
            cal_out = np.full_like(out, np.nan, dtype=np.float32)
            cal_out[in_range] = lut[idx[in_range]].astype(np.float32)
            out = cal_out
            valid_mask = np.isfinite(out)
            masked_count = int(np.sum(~valid_mask))
            calibrated = True
            cal_detail.update({"source": "lut_dataset", "lut_dataset": info["lut_name"], "lut_length": int(lut.size)})
        else:
            raise ValueError(
                f"数据集 {info['selected']} 缺少定标系数（scale_factor/add_offset 或 Slope/Intercept）及定标查找表，拒绝冒充定标；"
                "请显式提供系数、查找表或改用 calibrate=none 提取原始像元"
            )

    # 3. Spatial info
    crs = info["crs"]
    transform = info["transform"]
    bounds: list[float] | None = None
    if transform is not None:
        h, w = out.shape[1], out.shape[2]
        left, bottom, right, top = rasterio.transform.array_bounds(h, w, transform)
        bounds = [float(left), float(bottom), float(right), float(top)]
    elif info["lon"] is not None and info["lat"] is not None:
        bounds, btuple = _bounds_from_lon_lat(info["lon"], info["lat"])
        if btuple is not None:
            transform = from_bounds(*btuple, width=out.shape[2], height=out.shape[1])
            crs = rasterio.CRS.from_epsg(4326)

    georeferenced = transform is not None and crs is not None

    out_dir = Path(outdir)
    out_dir.mkdir(parents=True, exist_ok=True)
    tif_path = out_dir / f"{tool.lower()}_result.tif"
    prof: dict[str, Any] = {
        "driver": "GTiff",
        "width": int(out.shape[2]),
        "height": int(out.shape[1]),
        "count": int(out.shape[0]),
        "dtype": "float32",
        "nodata": float("nan"),
        "compress": "deflate",
    }
    if crs is not None:
        prof["crs"] = crs
    if transform is not None:
        prof["transform"] = transform

    with rasterio.open(tif_path, "w", **prof) as dst:
        dst.write(out)
        for bi in range(1, out.shape[0] + 1):
            suffix = "CAL" if calibrated else "RAW"
            dst.set_band_description(bi, f"{info['selected']}_B{bi}_{suffix}")

    finite = out[valid_mask]
    meta: dict[str, Any] = {
        "tool": tool,
        "backend": info["backend"],
        "selected_dataset": info["selected"],
        "available_datasets": info["available"],
        "raw_dtype": raw_dtype,
        "width": int(out.shape[2]),
        "height": int(out.shape[1]),
        "band_count": int(out.shape[0]),
        "fill_value": fill_val,
        "masked_pixels": masked_count,
        "valid_ratio": round((total_count - masked_count) / max(1, total_count), 6),
        "calibrated": calibrated,
        "calibration": cal_detail,
        "value_min": float(np.min(finite)) if finite.size else None,
        "value_max": float(np.max(finite)) if finite.size else None,
        "georeferenced": georeferenced,
        "crs": str(crs) if crs is not None else None,
        "bounds": bounds,
        "quality_flags": info["qa_summary"],
        "unverified_boundaries": _UNVERIFIED_NOTE,
    }
    meta_path = out_dir / f"{tool.lower()}_meta.json"
    meta_path.write_text(json.dumps(meta, ensure_ascii=False, indent=2), encoding="utf-8")

    return [tif_path, meta_path]
