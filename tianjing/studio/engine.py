"""Schema-driven ENVI 5.6 task catalog and sandboxed headless executor."""
from __future__ import annotations

import json
import math
import os
from pathlib import Path
import re
import subprocess
from tempfile import TemporaryDirectory
from typing import Any

import rasterio as rio
from rasterio.shutil import copy as copy_raster

HERE = Path(__file__).resolve().parent
BASE = Path(os.environ.get("TJ_ENVI_HOME") or r"D:\Harris\ENVI56")
TEMPLATES = BASE / "resource/templates/tasks"
CUSTOM_TEMPLATES = BASE / "custom_code"
ENGINE = BASE / "IDL88/bin/bin.x86_64/taskengine.exe"

FILTERS = frozenset("""
AdditiveLeeAdaptiveFilter AdditiveMultiplicativeLeeAdaptiveFilter BitErrorAdaptiveFilter
EnhancedFrostAdaptiveFilter EnhancedLeeAdaptiveFilter FrostAdaptiveFilter GammaAdaptiveFilter
KuanAdaptiveFilter LocalSigmaAdaptiveFilter MultiplicativeLeeAdaptiveFilter MedianFilter
""".split())

_LEGACY_ALLOWED = FILTERS | frozenset("""
QUAC RadiometricCalibration IARReflectanceCorrection CastRaster
GaussianHighPassFilter GaussianLowPassFilter HighPassFilter LowPassFilter LaplacianFilter
DirectionalFilter RobertsFilter SobelFilter LinearPercentStretchRaster OptimizedLinearStretchRaster
ClassificationSmoothing ClassificationAggregation ClassificationClumping ClassificationSieving
ExportRasterToTIFF
""".split())

_BLOCKED_TASKS = frozenset({
    "QueryTask", "QueryAllTasks", "QueryTaskCatalog", "RunTask", "GetVersion",
    "GenerateFilename", "DownloadOSMVectors", "UploadVectorToArcGISPortal",
    "RegisterRasterWithGeoServer", "RegisterVectorWithGeoServer",
    "ExportRasterToCADRG", "FileSearchDuBatch", "ExportLayersToTIFFDuBatch",
})

CATEGORIES = dict(zip(
    ("Classification", "Raster Operations", "ROIs and Vectors", "Spectral Tools",
     "Georeferencing and Grids", "Convolution Filters", "Masking", "Subsets",
     "Image Registration", "Adaptive Filters", "Preprocessing", "Raster Series",
     "Transforms", "Stretches", "Miscellaneous", "Change Detection", "Atmospheric Corrections",
     "Terrain", "Point Clouds", "Task Processing", "Color Slices", "Texture Metrics",
     "Morphological Filters", "Mosaics", "Feature Extraction", "Radar"),
    "分类 栅格操作 ROI与矢量 光谱工具 地理参考与网格 卷积滤波 掩膜 裁剪 配准 自适应滤波 预处理 栅格序列 变换 拉伸 其他 变化检测 大气校正 地形 点云 任务处理 密度分割 纹理 形态学 镶嵌 特征提取 雷达".split()
))

_INT_TYPES = frozenset({
    "INT", "UINT", "LONG", "ULONG", "BYTE", "SHORT", "USHORT",
    "INT64", "UINT64", "LONG64", "ULONG64", "INTEGER",
})
_UNSIGNED_INT_TYPES = frozenset({"UINT", "ULONG", "BYTE", "USHORT", "UINT64", "ULONG64"})
_FLOAT_TYPES = frozenset({"DOUBLE", "FLOAT"})
_BOOL_TYPES = frozenset({"BOOL", "BOOLEAN"})
_STRING_TYPES = frozenset({"STRING", "ENVISENSORNAME", "ENVISPECTRALINDEX"})
_INT_ARRAY_TYPES = frozenset({
    "INTARRAY", "UINTARRAY", "LONGARRAY", "ULONGARRAY",
    "LONG64ARRAY", "ULONG64ARRAY", "BYTEARRAY", "SHORTARRAY", "USHORTARRAY", "SUB_RECT",
})
_FLOAT_ARRAY_TYPES = frozenset({"DOUBLEARRAY", "FLOATARRAY"})
_BOOL_ARRAY_TYPES = frozenset({"BOOLARRAY", "BOOLEANARRAY"})
_STRING_ARRAY_TYPES = frozenset({"STRINGARRAY", "ENVISPECTRALINDEXARRAY"})
_ARRAY_TYPES = _INT_ARRAY_TYPES | _FLOAT_ARRAY_TYPES | _BOOL_ARRAY_TYPES | _STRING_ARRAY_TYPES
_SCALAR_USER_TYPES = _INT_TYPES | _FLOAT_TYPES | _BOOL_TYPES | _STRING_TYPES | frozenset({"ENVICOORDSYS"})
_USER_VALUE_TYPES = _SCALAR_USER_TYPES | _ARRAY_TYPES
_URI_TYPES = frozenset({"ENVIURI", "ENVIVIRTUALIZABLEURI", "ENVIURIARRAY"})
_SAFE_OUTPUT_EXTS = frozenset({".dat", ".tif", ".tiff", ".png", ".ntf", ".nsf", ".img"})


def _norm_type(raw_type: str) -> str:
    t = raw_type.strip().upper()
    if t.endswith("[*]"):
        t = t[:-3].strip() + "ARRAY"
    return t


def _decode_task_json(path: Path) -> dict[str, Any]:
    raw = path.read_bytes()
    try:
        return json.loads(raw.decode("utf-8-sig"))
    except UnicodeDecodeError:
        return json.loads(raw.decode("gb18030"))


def _iter_template_files() -> list[Path]:
    files: list[Path] = []
    if TEMPLATES.is_dir():
        files.extend(sorted(TEMPLATES.glob("*.task")))
    if CUSTOM_TEMPLATES.is_dir():
        files.extend(sorted(CUSTOM_TEMPLATES.rglob("*.task")))
    return files


def _normalize_param(p: dict[str, Any]) -> dict[str, Any]:
    raw_type = str(p.get("type") or p.get("dataType") or "").strip()
    tnorm = _norm_type(raw_type)
    direction = str(p.get("direction") or "input").strip().lower()
    if "required" in p:
        required = bool(p["required"])
    else:
        required = str(p.get("parameterType") or "").strip().lower() == "required"

    has_default = ("default" in p and p["default"] is not None) or (
        "defaultValue" in p and p["defaultValue"] is not None
    )
    default = p.get("default") if "default" in p else p.get("defaultValue")

    raw_choices = p.get("choice_list") if "choice_list" in p else p.get("choiceList")
    if isinstance(raw_choices, dict):
        choices: list[Any] | None = list(raw_choices.keys())
    elif isinstance(raw_choices, list):
        choices = list(raw_choices)
    else:
        choices = None

    return {
        "name": str(p["name"]),
        "display": str(p.get("display_name") or p.get("displayName") or p["name"]),
        "description": str(p.get("description") or ""),
        "raw_type": raw_type,
        "type_norm": tnorm,
        "direction": direction,
        "required": required,
        "has_default": has_default,
        "default": default,
        "choices": choices,
        "fold_case": bool(p.get("fold_case") or p.get("foldCase")),
        "min": p.get("min"),
        "max": p.get("max"),
        "dimensions": p.get("dimensions"),
        "hidden": bool(p.get("hidden")),
        "uri_param": p.get("uri_param") or p.get("uriParam"),
        "auto_ext": p.get("auto_extension") or p.get("autoExtension"),
        "is_directory": bool(p.get("is_directory") or p.get("isDirectory")),
    }


def _analyze_template(name: str, meta: dict[str, Any]) -> dict[str, Any]:
    raw_params = meta.get("parameters")
    if not isinstance(raw_params, list):
        raise ValueError("invalid parameters")
    params = [_normalize_param(p) for p in raw_params if isinstance(p, dict) and p.get("name")]

    inputs = [p for p in params if p["direction"] == "input"]
    outputs = [p for p in params if p["direction"] == "output"]
    in_by_upper = {p["name"].upper(): p for p in inputs}

    # Resolve raster output mechanism:
    # 1) Single ENVIRaster output bound to OUTPUT_RASTER_URI / OUTPUT_URI (explicit or runtime-synthesized)
    # 2) ENVIRasterArray batch/directory output bound to server-managed scratch directory
    out_mode: str | None = None
    primary_uri_param: str | None = None
    primary_ext = ".tif" if name == "ExportRasterToTIFF" else ".dat"
    extra_req_uri_params: list[tuple[str, str]] = []
    dir_uri_param: str | None = None
    suppress_display_param: str | None = None
    managed_uri_uppers: set[str] = set()

    out_rasters = [p for p in outputs if p["type_norm"] == "ENVIRASTER"]
    out_rasters.sort(
        key=lambda p: (
            p["name"].upper() != "OUTPUT_RASTER",
            not p["required"],
            str(p["uri_param"] or "").upper() not in ("OUTPUT_RASTER_URI", "OUTPUT_URI"),
        )
    )
    if out_rasters:
        primary_out = out_rasters[0]
        cand_upper = str(primary_out["uri_param"] or "OUTPUT_RASTER_URI").upper()
        uri_meta = in_by_upper.get(cand_upper)
        if uri_meta and uri_meta["type_norm"] in _URI_TYPES and not uri_meta["is_directory"]:
            out_mode = "uri"
            primary_uri_param = uri_meta["name"]
            ext = str(uri_meta["auto_ext"] or primary_ext).lower()
            primary_ext = ext if ext in _SAFE_OUTPUT_EXTS else ".dat"
            managed_uri_uppers.add(cand_upper)
        elif primary_out["name"].upper() == "OUTPUT_RASTER" and primary_out["uri_param"] is None:
            # ENVI 5.6 runtime synthesizes OUTPUT_RASTER_URI for ENVITaskFromProcedure tasks.
            out_mode = "uri"
            primary_uri_param = "OUTPUT_RASTER_URI"
            managed_uri_uppers.add("OUTPUT_RASTER_URI")

        if out_mode == "uri":
            for extra_out in out_rasters[1:]:
                extra_up = str(extra_out["uri_param"] or "").upper()
                extra_meta = in_by_upper.get(extra_up)
                if extra_meta and extra_meta["type_norm"] in _URI_TYPES:
                    managed_uri_uppers.add(extra_up)
                    if extra_out["required"]:
                        e_ext = str(extra_meta["auto_ext"] or ".dat").lower()
                        extra_req_uri_params.append(
                            (extra_meta["name"], e_ext if e_ext in _SAFE_OUTPUT_EXTS else ".dat")
                        )
    else:
        out_ras_arrays = [p for p in outputs if p["type_norm"] == "ENVIRASTERARRAY"]
        if out_ras_arrays:
            out_mode = "array"
            for cand_dir in ("OUTPUT_DIRECTORY", "OUTPUT_DIR"):
                if cand_dir in in_by_upper and in_by_upper[cand_dir]["type_norm"] in _URI_TYPES:
                    dir_uri_param = in_by_upper[cand_dir]["name"]
                    managed_uri_uppers.add(cand_dir)
                    break
            if "DISPLAY_RESULT" in in_by_upper and in_by_upper["DISPLAY_RESULT"]["type_norm"] in _BOOL_TYPES:
                suppress_display_param = in_by_upper["DISPLAY_RESULT"]["name"]

    # Resolve primary / secondary raster & vector/ROI inputs
    in_rasters = [p for p in inputs if p["type_norm"] in ("ENVIRASTER", "ENVIRASTERARRAY")]
    in_vectors = [
        p for p in inputs
        if p["type_norm"] in ("ENVIVECTOR", "ENVIVECTORARRAY", "ENVIROI", "ENVIROIARRAY")
    ]
    req_rasters = [p for p in in_rasters if p["required"]]
    req_vectors = [p for p in in_vectors if p["required"]]

    primary_raster: dict[str, Any] | None = None
    secondary_raster: dict[str, Any] | None = None
    if in_rasters:
        preferred = ("INPUT_RASTER", "INPUT_RASTERS", "INPUT_RASTER1", "INPUT_LOW_RESOLUTION_RASTER")
        primary_raster = next(
            (p for p in in_rasters if p["name"].upper() in preferred),
            req_rasters[0] if req_rasters else in_rasters[0],
        )
        rem_req = [p for p in req_rasters if p is not primary_raster]
        rem_all = [p for p in in_rasters if p is not primary_raster]
        if rem_req:
            secondary_raster = rem_req[0]
        elif rem_all:
            secondary_raster = rem_all[0]

    vector_param: dict[str, Any] | None = None
    if in_vectors:
        vector_param = req_vectors[0] if req_vectors else in_vectors[0]

    # Eligibility check
    eligible = (
        name not in _BLOCKED_TASKS
        and out_mode is not None
        and primary_raster is not None
        and len(req_rasters) <= 2
        and len(req_vectors) <= 1
    )

    user_params: dict[str, dict[str, Any]] = {}
    if eligible:
        bound_ids = {
            id(x)
            for x in (primary_raster, secondary_raster, vector_param)
            if x is not None
        }
        for p in inputs:
            if id(p) in bound_ids:
                continue
            p_up = p["name"].upper()
            tnorm = p["type_norm"]
            if p_up in managed_uri_uppers or (suppress_display_param and p["name"] == suppress_display_param):
                continue
            if tnorm in _URI_TYPES or tnorm == "ENVISERVER":
                # Never allow client-controlled file/directory URIs or external servers.
                if p["required"]:
                    eligible = False
                    break
                continue
            if tnorm == "ENVIMETATASKDAG":
                if not p["has_default"]:
                    eligible = False
                    break
                continue
            if p["hidden"]:
                if p["required"] and not p["has_default"]:
                    eligible = False
                    break
                continue
            if tnorm in _USER_VALUE_TYPES:
                user_params[p["name"]] = p
            else:
                # Additional optional rasters/vectors beyond secondary/vector or internal objects
                if p["required"] and not p["has_default"]:
                    eligible = False
                    break

    return {
        "name": name,
        "meta": meta,
        "params": params,
        "eligible": eligible,
        "out_mode": out_mode,
        "primary_uri_param": primary_uri_param,
        "primary_ext": primary_ext,
        "extra_req_uri_params": extra_req_uri_params,
        "dir_uri_param": dir_uri_param,
        "suppress_display_param": suppress_display_param,
        "primary_raster": primary_raster,
        "secondary_raster": secondary_raster,
        "vector_param": vector_param,
        "user_params": user_params if eligible else {},
    }


def _ui_schema_entry(p: dict[str, Any]) -> dict[str, Any]:
    tnorm = p["type_norm"]
    choices = p["choices"]
    if choices:
        ui_type = "select"
    elif tnorm in _BOOL_TYPES:
        ui_type = "boolean"
    elif tnorm in _INT_TYPES:
        ui_type = "integer"
    elif tnorm in _FLOAT_TYPES:
        ui_type = "number"
    elif tnorm in (_INT_ARRAY_TYPES | _FLOAT_ARRAY_TYPES):
        ui_type = "number_list"
    elif tnorm in (_STRING_ARRAY_TYPES | _BOOL_ARRAY_TYPES):
        ui_type = "string_list"
    else:
        ui_type = "text"

    entry: dict[str, Any] = {
        "name": p["name"],
        "label": p["display"],
        "display": p["display"],
        "type": ui_type,
        "raw_type": p["raw_type"],
        "required": p["required"] and not p["has_default"],
        "description": p["description"],
    }
    if p["has_default"]:
        entry["default"] = p["default"]
    if choices:
        str_choices = [str(c) for c in choices]
        if p["has_default"] and str(p["default"]) in str_choices:
            first = str(p["default"])
            str_choices = sorted(str_choices, key=lambda v: v != first)
        entry["options"] = str_choices
        entry["choices"] = str_choices
    if isinstance(p["min"], (int, float)) and not isinstance(p["min"], bool):
        entry["min"] = p["min"]
    if isinstance(p["max"], (int, float)) and not isinstance(p["max"], bool):
        entry["max"] = p["max"]
    if p["dimensions"]:
        entry["dimensions"] = p["dimensions"]
    return entry


def _build_schema(spec: dict[str, Any]) -> list[dict[str, Any]]:
    if not spec["eligible"]:
        return []
    out: list[dict[str, Any]] = []
    sec = spec["secondary_raster"]
    if sec is not None:
        out.append({
            "name": sec["name"],
            "label": sec["display"],
            "display": sec["display"],
            "type": "secondary_raster",
            "raw_type": sec["raw_type"],
            "required": sec["required"],
            "description": sec["description"],
        })
    elif spec["primary_raster"] and spec["primary_raster"]["type_norm"] == "ENVIRASTERARRAY":
        out.append({
            "name": "_SECONDARY_RASTER",
            "label": "辅助叠加栅格（可选）",
            "display": "辅助叠加栅格（可选）",
            "type": "secondary_raster",
            "raw_type": "ENVIRaster",
            "required": False,
            "description": "可选提供第二景工作台栅格共同参与组合或镶嵌。",
        })
    vec = spec["vector_param"]
    if vec is not None:
        out.append({
            "name": vec["name"],
            "label": vec["display"],
            "display": vec["display"],
            "type": "vector_file",
            "raw_type": vec["raw_type"],
            "required": vec["required"],
            "description": vec["description"],
        })
    for p in spec["user_params"].values():
        out.append(_ui_schema_entry(p))
    return out


def _legacy_params(name: str, spec: dict[str, Any]) -> dict[str, list[str]]:
    choices: dict[str, list[str]] = {}
    for p in spec["user_params"].values():
        if p["choices"]:
            vals = [str(v) for v in p["choices"]]
            first = str(p["default"]) if p["has_default"] else vals[0]
            choices[p["name"]] = sorted(vals, key=lambda v: v != first)
    if name in FILTERS and "WINDOW_SIZE" in spec["user_params"]:
        choices["WINDOW_SIZE"] = ["3", "5", "7"]
    if name == "ClassificationSmoothing" and "KERNEL_SIZE" in spec["user_params"]:
        choices["KERNEL_SIZE"] = ["3", "5", "7"]
    if name == "RadiometricCalibration" and "SCALE_FACTOR" in spec["user_params"]:
        choices["SCALE_FACTOR"] = ["1", "0.1", "10", "100", "1000"]
    return choices


def _load_all_specs() -> dict[str, dict[str, Any]]:
    specs: dict[str, dict[str, Any]] = {}
    if not BASE.is_dir():
        return specs
    base_resolved = BASE.resolve()
    for f in _iter_template_files():
        try:
            if f.is_symlink() or not f.resolve().is_relative_to(base_resolved):
                continue
            meta = _decode_task_json(f)
            name = meta["name"]
            if not isinstance(name, str) or name != f.stem or name in specs:
                continue
            specs[name] = _analyze_template(name, meta)
        except (OSError, KeyError, TypeError, ValueError):
            continue
    return specs


_SPECS = _load_all_specs()
ALLOWED = (
    frozenset(name for name, s in _SPECS.items() if s["eligible"])
    if _SPECS
    else _LEGACY_ALLOWED
)


def catalog() -> list[dict[str, Any]]:
    specs = _load_all_specs() if not _SPECS else _SPECS
    engine_ok = ENGINE.is_file()
    tasks: list[dict[str, Any]] = []
    for name in sorted(specs):
        spec = specs[name]
        meta = spec["meta"]
        tags = meta.get("tags") or []
        raw_cat = next((t for t in tags if isinstance(t, str) and t != "ENVI"), "其他")
        display = meta.get("display_name") or meta.get("displayName") or name
        enabled = bool(spec["eligible"] and name in ALLOWED and engine_ok)
        tasks.append({
            "name": name,
            "display": display,
            "category": CATEGORIES.get(raw_cat, raw_cat),
            "description": meta.get("description", ""),
            "enabled": enabled,
            "params": _legacy_params(name, spec) if enabled else {},
            "multiple_outputs": spec["out_mode"] == "array",
            "schema": _build_schema(spec) if enabled else [],
        })
    return tasks


def _coerce_int(val: Any, p: dict[str, Any]) -> int:
    if isinstance(val, bool):
        raise ValueError("参数类型错误：期望整数。")
    if isinstance(val, int):
        num = val
    elif isinstance(val, float):
        if not math.isfinite(val) or not val.is_integer():
            raise ValueError("参数类型错误：期望整数。")
        num = int(val)
    elif isinstance(val, str):
        s = val.strip()
        if not re.fullmatch(r"[+-]?\d+", s):
            raise ValueError("参数值不是有效整数。")
        num = int(s)
    else:
        raise ValueError("参数类型错误：期望整数。")

    tnorm = p["type_norm"]
    if (tnorm in _UNSIGNED_INT_TYPES or tnorm in {"UINTARRAY", "ULONGARRAY", "ULONG64ARRAY", "BYTEARRAY", "USHORTARRAY"}) and num < 0:
        raise ValueError("无符号整数参数不能为负数。")
    if tnorm in {"BYTE", "BYTEARRAY"} and num > 255:
        raise ValueError("字节参数超出 0..255 范围。")
    if isinstance(p["min"], (int, float)) and not isinstance(p["min"], bool) and num < p["min"]:
        raise ValueError("参数值小于允许最小值。")
    if isinstance(p["max"], (int, float)) and not isinstance(p["max"], bool) and num > p["max"]:
        raise ValueError("参数值大于允许最大值。")
    if p["choices"] and num not in p["choices"] and str(num) not in {str(c) for c in p["choices"]}:
        raise ValueError("参数值不在任务允许范围内。")
    return num


def _coerce_float(val: Any, p: dict[str, Any]) -> float:
    if isinstance(val, bool):
        raise ValueError("参数类型错误：期望数值。")
    if isinstance(val, (int, float)):
        num = float(val)
    elif isinstance(val, str):
        s = val.strip()
        if not s or any(ch.isspace() for ch in s):
            raise ValueError("参数值不是有效浮点数。")
        try:
            num = float(s)
        except ValueError as exc:
            raise ValueError("参数值不是有效浮点数。") from exc
    else:
        raise ValueError("参数类型错误：期望数值。")

    if not math.isfinite(num):
        raise ValueError("数值参数必须为有限实数。")
    if isinstance(p["min"], (int, float)) and not isinstance(p["min"], bool) and num < float(p["min"]):
        raise ValueError("参数值小于允许最小值。")
    if isinstance(p["max"], (int, float)) and not isinstance(p["max"], bool) and num > float(p["max"]):
        raise ValueError("参数值大于允许最大值。")
    return num


def _coerce_bool(val: Any) -> bool:
    if isinstance(val, bool):
        return val
    if isinstance(val, int) and val in (0, 1):
        return bool(val)
    if isinstance(val, str):
        s = val.strip().lower()
        if s in ("true", "1"):
            return True
        if s in ("false", "0"):
            return False
    raise ValueError("布尔参数仅支持 true/false。")


def _coerce_str(val: Any, p: dict[str, Any]) -> str:
    if not isinstance(val, str):
        raise ValueError("字符串参数类型无效。")
    if len(val) > 512 or any(ord(ch) < 32 or ord(ch) == 127 for ch in val):
        raise ValueError("字符串参数包含非法控制字符或超长。")
    choices = p["choices"]
    if choices:
        str_choices = [str(c) for c in choices]
        if val in str_choices:
            return val
        if p["fold_case"]:
            lower_map = {c.lower(): c for c in str_choices}
            if val.lower() in lower_map:
                return lower_map[val.lower()]
        raise ValueError("参数值不在任务允许范围内。")
    return val


def _coerce_coordsys(val: Any) -> dict[str, Any]:
    if isinstance(val, bool):
        raise ValueError("坐标系参数无效。")
    if isinstance(val, int):
        epsg = val
    elif isinstance(val, str):
        s = val.strip().upper()
        if s.startswith("EPSG:"):
            s = s[5:].strip()
        if not re.fullmatch(r"\d{4,6}", s):
            raise ValueError("坐标系参数须为有效 EPSG 整数编码。")
        epsg = int(s)
    else:
        raise ValueError("坐标系参数须为有效 EPSG 整数编码。")
    try:
        rio.CRS.from_epsg(epsg)
    except Exception as exc:
        raise ValueError("无法识别的 EPSG 坐标系编码。") from exc
    return {"factory": "CoordSys", "coord_sys_code": epsg}


def _coerce_nd_array(val: Any, p: dict[str, Any], counter: list[int]) -> list[Any]:
    tnorm = p["type_norm"]
    out: list[Any] = []
    for item in val:
        if isinstance(item, (list, tuple)):
            out.append(_coerce_nd_array(item, p, counter))
        else:
            counter[0] += 1
            if counter[0] > 256:
                raise ValueError("多维数组元素总数超出安全上限（256）。")
            if tnorm in _INT_ARRAY_TYPES:
                out.append(_coerce_int(item, p))
            elif tnorm in _FLOAT_ARRAY_TYPES:
                out.append(_coerce_float(item, p))
            elif tnorm in _BOOL_ARRAY_TYPES:
                out.append(_coerce_bool(item))
            else:
                out.append(_coerce_str(item, p))
    if not out:
        raise ValueError("多维数组不能为空。")
    return out


def _coerce_array(val: Any, p: dict[str, Any]) -> list[Any]:
    tnorm = p["type_norm"]
    dims = str(p["dimensions"] or "").strip()

    # 2D / 3D nested array support (e.g. KERNEL "[*, *]", COVARIANCE "[*, *, *]", SUBRECT_ARRAY "[4, *]")
    if "," in dims and isinstance(val, (list, tuple)) and val and isinstance(val[0], (list, tuple)):
        return _coerce_nd_array(val, p, [0])

    if isinstance(val, (list, tuple)):
        raw_items = list(val)
    elif isinstance(val, str):
        s = val.strip()
        if not s:
            raise ValueError("数组参数不能为空。")
        if tnorm in _STRING_ARRAY_TYPES:
            raw_items = [x.strip() for x in re.split(r"[,，\n]+", s) if x.strip()]
        else:
            raw_items = [x for x in re.split(r"[\s,，]+", s) if x]
    elif not isinstance(val, bool) and isinstance(val, (int, float)) and tnorm not in _STRING_ARRAY_TYPES:
        raw_items = [val]
    else:
        raise ValueError("数组参数格式无效。")

    if not (1 <= len(raw_items) <= 256):
        raise ValueError("数组元素数量须在 1 至 256 之间。")

    if tnorm in _INT_ARRAY_TYPES:
        items: list[Any] = [_coerce_int(x, p) for x in raw_items]
    elif tnorm in _FLOAT_ARRAY_TYPES:
        items = [_coerce_float(x, p) for x in raw_items]
    elif tnorm in _BOOL_ARRAY_TYPES:
        items = [_coerce_bool(x) for x in raw_items]
    else:
        items = [_coerce_str(x, p) for x in raw_items]

    if dims == "[2]" and len(items) == 1:
        items = [items[0], items[0]]
    m_fixed = re.fullmatch(r"\[(\d+)\]", dims)
    if m_fixed and len(items) != int(m_fixed.group(1)):
        raise ValueError(f"数组参数 {p['name']} 需要 {m_fixed.group(1)} 个元素。")
    if (tnorm == "SUB_RECT" or p["name"].upper() == "SUB_RECT") and len(items) == 4:
        if items[0] < 0 or items[1] < 0 or items[0] > items[2] or items[1] > items[3]:
            raise ValueError("SUB_RECT 裁剪范围坐标无效。")
    return items


def _validate(
    name: str,
    params: dict[str, Any],
    secondary: str | Path | None = None,
    vector: str | Path | None = None,
) -> dict[str, Any]:
    if not isinstance(name, str) or name not in ALLOWED:
        raise ValueError("此任务仅可在原版 ENVI 中运行。")
    specs = _load_all_specs() if not _SPECS else _SPECS
    spec = specs.get(name)
    if not spec or not spec["eligible"] or not ENGINE.is_file():
        raise ValueError("本机未找到 ENVI 5.6 任务引擎或任务模板。")
    if not isinstance(params, dict):
        raise ValueError("不支持的任务参数。")

    sec_spec = spec["secondary_raster"]
    pri_spec = spec["primary_raster"]
    can_take_secondary = sec_spec is not None or (
        pri_spec is not None and pri_spec["type_norm"] == "ENVIRASTERARRAY"
    )
    if sec_spec is not None and sec_spec["required"] and secondary is None:
        raise ValueError(f"任务 {name} 需要提供辅助栅格（{sec_spec['name']}）。")
    if secondary is not None and not can_take_secondary:
        raise ValueError("此任务不支持辅助栅格输入。")

    vec_spec = spec["vector_param"]
    if vec_spec is not None and vec_spec["required"] and vector is None:
        raise ValueError(f"任务 {name} 需要提供矢量数据（{vec_spec['name']}）。")
    if vector is not None and vec_spec is None:
        raise ValueError("此任务不支持矢量输入。")

    allowed_params = spec["user_params"]
    extra_keys = set(params.keys()) - set(allowed_params.keys())
    if extra_keys:
        raise ValueError("不支持的任务参数。")

    clean: dict[str, Any] = {}
    for k, p in allowed_params.items():
        if k not in params:
            if p["required"] and not p["has_default"]:
                raise ValueError(f"缺少必填参数 {k}。")
            continue

        raw_val = params[k]
        if raw_val is None or (isinstance(raw_val, str) and raw_val == "" and (not p["choices"] or "" not in p["choices"])):
            if p["required"] and not p["has_default"]:
                raise ValueError(f"缺少必填参数 {k}。")
            continue

        tnorm = p["type_norm"]
        if tnorm in _INT_TYPES:
            clean[k] = _coerce_int(raw_val, p)
        elif tnorm in _FLOAT_TYPES:
            clean[k] = _coerce_float(raw_val, p)
        elif tnorm in _BOOL_TYPES:
            clean[k] = _coerce_bool(raw_val)
        elif tnorm in _STRING_TYPES:
            clean[k] = _coerce_str(raw_val, p)
        elif tnorm == "ENVICOORDSYS":
            clean[k] = _coerce_coordsys(raw_val)
        elif tnorm in _ARRAY_TYPES:
            if isinstance(raw_val, (list, tuple)) and len(raw_val) == 0 and (not p["required"] or p["has_default"]):
                continue
            clean[k] = _coerce_array(raw_val, p)
        else:
            raise ValueError("不支持的任务参数类型。")

    if name == "RadiometricCalibration" and "SCALE_FACTOR" in clean:
        cal_type = str(clean.get("CALIBRATION_TYPE", "Radiance"))
        if cal_type.lower() != "radiance" and clean["SCALE_FACTOR"] != 1.0:
            raise ValueError("缩放系数只适用于辐亮度定标。")

    return clean


def _stage_ascii_raster(src: Path, scratch: Path, tag: str) -> Path:
    ext = src.suffix.lower()
    dst = scratch / f"{tag}{ext}"
    import shutil
    shutil.copyfile(src, dst)
    # Copy ENVI / RPC companion files (.hdr, .rpb, .xml) if present
    base_no_ext = re.sub(r"\.(dat|img|bsq|bil|bip|tif|tiff)$", "", src.name, flags=re.I)
    for item in src.parent.iterdir():
        if item == src or not item.is_file() or item.is_symlink():
            continue
        iname_low = item.name.lower()
        for c_ext in (".hdr", ".rpb", ".xml"):
            if iname_low in (base_no_ext.lower() + c_ext, src.name.lower() + c_ext):
                target_comp = (
                    scratch / f"{tag}{ext}{c_ext}"
                    if iname_low == src.name.lower() + c_ext
                    else scratch / f"{tag}{c_ext}"
                )
                shutil.copyfile(item, target_comp)
    return dst


def _stage_ascii_vector(vec: Path, scratch: Path, tag: str) -> Path:
    import shutil
    ext = vec.suffix.lower()
    dst = scratch / f"{tag}{ext}"
    shutil.copyfile(vec, dst)
    if ext == ".shp":
        for comp in (".shx", ".dbf", ".prj", ".cpg"):
            cp = vec.with_suffix(comp)
            if cp.is_file() and not cp.is_symlink():
                shutil.copyfile(cp, scratch / f"{tag}{comp}")
    return dst


def _prepare_roi(vec_path: Path, scratch: Path) -> Path:
    ext = vec_path.suffix.lower()
    if ext in {".xml", ".roi"}:
        return vec_path
    if ext in {".shp", ".geojson", ".json"}:
        import xml.etree.ElementTree as ET
        import geopandas as gpd
        if ext == ".shp":
            for comp in (".shx", ".dbf"):
                cp = vec_path.with_suffix(comp)
                if not cp.is_file() or cp.is_symlink():
                    raise ValueError(f"矢量文件缺少配套 {comp} 文件。")
        gdf = gpd.read_file(vec_path)
        if gdf.empty:
            raise ValueError("输入矢量不包含有效几何要素。")
        wkt = gdf.crs.to_wkt("WKT1_ESRI") if gdf.crs else ""
        root = ET.Element("RegionsOfInterest", version="1.1")
        reg = ET.SubElement(root, "Region", name=vec_path.stem[:64] or "ROI", color="255,0,0")
        gdef = ET.SubElement(reg, "GeometryDef")
        if wkt:
            cs = ET.SubElement(gdef, "CoordSysStr")
            cs.text = wkt
        count = 0
        for geom in gdf.geometry:
            if geom is None or geom.is_empty:
                continue
            polys = list(geom.geoms) if geom.geom_type == "MultiPolygon" else ([geom] if geom.geom_type == "Polygon" else [])
            for poly in polys:
                coords_txt = " ".join(f"{x} {y}" for x, y, *_ in poly.exterior.coords)
                pel = ET.SubElement(gdef, "Polygon")
                ext_el = ET.SubElement(pel, "Exterior")
                lr = ET.SubElement(ext_el, "LinearRing")
                cel = ET.SubElement(lr, "Coordinates")
                cel.text = coords_txt
                count += 1
        if count == 0:
            raise ValueError("ROI 输入需要至少一个有效多边形要素或 ENVI ROI XML。")
        roi_out = scratch / "_input_roi.xml"
        roi_out.write_bytes(b'<?xml version="1.0" encoding="UTF-8"?>\n' + ET.tostring(root, encoding="utf-8"))
        return roi_out
    raise ValueError("ROI 输入仅支持 ENVI ROI (.xml/.roi)、Shapefile (.shp) 或 GeoJSON。")


def _prepare_vector(vec_path: Path, scratch: Path) -> Path:
    ext = vec_path.suffix.lower()
    if ext == ".shp":
        for comp in (".shx", ".dbf"):
            cp = vec_path.with_suffix(comp)
            if not cp.is_file() or cp.is_symlink():
                raise ValueError(f"矢量文件缺少配套 {comp} 文件。")
        return vec_path
    if ext in {".geojson", ".json"}:
        import geopandas as gpd
        gdf = gpd.read_file(vec_path)
        if gdf.empty:
            raise ValueError("输入矢量不包含有效几何要素。")
        shp_out = scratch / "_input_vector.shp"
        gdf.to_file(shp_out)
        return shp_out
    raise ValueError("矢量输入仅支持 Shapefile (.shp) 或 GeoJSON。")


def _extract_array_output(stdout_bytes: bytes, scratch: Path) -> Path | None:
    scratch_res = scratch.resolve()
    try:
        text = stdout_bytes.decode("utf-8", errors="replace").strip()
        start = text.find("{")
        if start >= 0:
            data = json.loads(text[start:])
            out_params = data.get("outputParameters") or {}
            for val in out_params.values():
                items = val if isinstance(val, list) else [val]
                for item in items:
                    url = item.get("url") if isinstance(item, dict) else (item if isinstance(item, str) else None)
                    if url:
                        cand = Path(url)
                        if cand.is_file() and not cand.is_symlink() and cand.resolve().is_relative_to(scratch_res):
                            return cand
    except Exception:
        pass
    for cand in sorted(scratch.glob("*")):
        if (
            cand.is_file()
            and not cand.is_symlink()
            and cand.suffix.lower() in _SAFE_OUTPUT_EXTS
            and not cand.name.startswith("_input_")
        ):
            return cand
    return None


def _virtual_urls_safe(obj: Any, scratch_res: Path) -> bool:
    if isinstance(obj, dict):
        if "url" in obj and isinstance(obj["url"], str):
            p = Path(obj["url"])
            if p.is_symlink() or not p.resolve().is_relative_to(scratch_res):
                return False
        if "auxiliary_url" in obj and isinstance(obj["auxiliary_url"], list):
            for u in obj["auxiliary_url"]:
                if isinstance(u, str):
                    p = Path(u)
                    if p.is_symlink() or not p.resolve().is_relative_to(scratch_res):
                        return False
        return all(_virtual_urls_safe(v, scratch_res) for v in obj.values())
    if isinstance(obj, list):
        return all(_virtual_urls_safe(v, scratch_res) for v in obj)
    return True


def _materialize_virtual_output(stdout_bytes: bytes, scratch: Path, env: dict[str, str]) -> Path | None:
    """Materialize a virtual raster object (or in-place updated staged copy) via native ExportRasterToTIFF."""
    scratch_res = scratch.resolve()
    try:
        text = stdout_bytes.decode("utf-8", errors="replace").strip()
        start = text.find("{")
        if start < 0:
            return None
        data = json.loads(text[start:])
        out_params = data.get("outputParameters") or {}
    except Exception:
        return None

    candidate: dict[str, Any] | None = None
    for val in out_params.values():
        items = val if isinstance(val, list) else [val]
        for item in items:
            if isinstance(item, dict) and isinstance(item.get("factory"), str) and item["factory"]:
                if _virtual_urls_safe(item, scratch_res):
                    candidate = item
                    break
        if candidate is not None:
            break
    if candidate is None:
        return None

    dest = scratch / "output_virtual.tif"
    payload = json.dumps({
        "taskName": "ExportRasterToTIFF",
        "inputParameters": {
            "INPUT_RASTER": candidate,
            "OUTPUT_RASTER_URI": dest.as_posix(),
        },
    }).encode("utf-8")
    try:
        proc = subprocess.run(
            [str(ENGINE), "ENVI"],
            cwd=scratch,
            env=env,
            input=payload,
            capture_output=True,
            timeout=900,
            creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0),
        )
    except subprocess.TimeoutExpired as e:
        raise ValueError("ENVI 处理超过 15 分钟，请缩小范围后重试。") from e
    if proc.returncode == 0 and dest.is_file() and not dest.is_symlink():
        return dest
    return None


def _run(
    name: str,
    spec: dict[str, Any],
    source: Path,
    scratch: Path,
    options: dict[str, Any],
    secondary: Path | None = None,
    vector: Path | None = None,
) -> Path:
    # No shell or client-controlled executable, URI, task path or IDL expression.
    call_opts = dict(options)
    pri_ras = spec["primary_raster"]
    sec_ras = spec["secondary_raster"]
    vec_par = spec["vector_param"]

    pri_obj = {"url": source.as_posix(), "factory": "URLRaster"}
    if pri_ras["type_norm"] == "ENVIRASTERARRAY":
        ras_list = [pri_obj]
        if secondary is not None and sec_ras is None:
            ras_list.append({"url": secondary.as_posix(), "factory": "URLRaster"})
        call_opts[pri_ras["name"]] = ras_list
    else:
        call_opts[pri_ras["name"]] = pri_obj

    if secondary is not None and sec_ras is not None:
        sec_obj = {"url": secondary.as_posix(), "factory": "URLRaster"}
        call_opts[sec_ras["name"]] = (
            [sec_obj] if sec_ras["type_norm"] == "ENVIRASTERARRAY" else sec_obj
        )

    if vector is not None and vec_par is not None:
        if vec_par["type_norm"] in ("ENVIROI", "ENVIROIARRAY"):
            prepared_roi = _prepare_roi(vector, scratch)
            roi_obj = {"url": prepared_roi.as_posix(), "factory": "URLROI"}
            call_opts[vec_par["name"]] = (
                [roi_obj] if vec_par["type_norm"] == "ENVIROIARRAY" else roi_obj
            )
        else:
            prepared_vec = _prepare_vector(vector, scratch)
            vec_obj = {"url": prepared_vec.as_posix(), "factory": "URLVector"}
            call_opts[vec_par["name"]] = (
                [vec_obj] if vec_par["type_norm"] == "ENVIVECTORARRAY" else vec_obj
            )

    dest: Path | None = None
    if spec["out_mode"] == "uri":
        dest = scratch / ("output" + spec["primary_ext"])
        call_opts[spec["primary_uri_param"]] = dest.as_posix()
        for idx, (extra_name, extra_ext) in enumerate(spec["extra_req_uri_params"], start=2):
            call_opts[extra_name] = (scratch / f"output_{idx}{extra_ext}").as_posix()
    else:
        if spec["dir_uri_param"]:
            call_opts[spec["dir_uri_param"]] = scratch.as_posix()
        if spec["suppress_display_param"] and name != "PanSharpening4ServerDuBatch":
            call_opts[spec["suppress_display_param"]] = False

    payload = json.dumps({"taskName": name, "inputParameters": call_opts}).encode("utf-8")
    env = dict(os.environ, TEMP=str(scratch), TMP=str(scratch), IDL_TMPDIR=str(scratch))
    try:
        proc = subprocess.run(
            [str(ENGINE), "ENVI"],
            cwd=scratch,
            env=env,
            input=payload,
            capture_output=True,
            timeout=900,
            creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0),
        )
    except subprocess.TimeoutExpired as e:
        raise ValueError("ENVI 处理超过 15 分钟，请缩小范围后重试。") from e

    if proc.returncode == 0 and (dest is None or not dest.is_file()):
        if dest is None:
            dest = _extract_array_output(proc.stdout, scratch)
        if (
            dest is None
            or not dest.is_file()
            or name in {"DiceRasterBySubrects", "ExtractBandsFromRaster", "SetRasterMetadata"}
        ):
            mat = _materialize_virtual_output(proc.stdout, scratch, env)
            if mat is not None:
                dest = mat

    if proc.returncode or dest is None or not dest.is_file() or dest.is_symlink():
        err_lower = (proc.stderr + b" " + proc.stdout).lower()
        if b"licens" in err_lower:
            raise ValueError("ENVI 许可不可用，请检查本机及相关扩展模块许可。")
        hint = {
            "RadiometricCalibration": "请检查传感器、增益偏移、太阳高度角等定标元数据。",
            "QUAC": "请检查大气校正模块许可、传感器和波长元数据。",
        }.get(name, "请检查影像波段、数据类型、元数据及本机许可。")
        reason = proc.stderr.decode("utf-8",errors="replace").strip().replace(str(scratch), "[工作目录]")
        raise ValueError(f"ENVI 未生成 {name} 成果。{reason[:250] or hint}")
    return dest


def _check_studio_file(raw: str | Path) -> Path:
    p = Path(raw)
    if p.is_symlink():
        raise ValueError("禁止使用符号链接路径。")
    resolved = p.resolve(strict=True)
    if not resolved.is_relative_to(HERE) or not resolved.is_file():
        raise ValueError("任务必须使用工作台内已预检的文件。")
    return resolved


def _check_input_raster(raster_path: Path) -> tuple[int, int, Any, Any]:
    with rio.open(raster_path) as ds:
        if ds.driver not in {"ENVI", "GTiff", "HFA", "JP2OpenJPEG"}:
            raise ValueError("此文件格式请使用原版 ENVI。")
        if ds.width < 1 or ds.height < 1 or ds.count < 1:
            raise ValueError("输入影像尺寸或波段异常。")
        if ds.width * ds.height * ds.count * 4 > 768 * 1024**2:
            raise ValueError("请先将输入影像裁剪到 768 MiB 以内（按浮点数估算）。")
        return ds.width, ds.height, ds.crs, ds.transform


def execute(
    name: str,
    source: str | Path,
    outdir: str | Path,
    params: dict[str, Any],
    secondary: str | Path | None = None,
    vector: str | Path | None = None,
) -> Path:
    """source, secondary, vector and outdir are server-created paths within the studio only."""
    options = _validate(name, params, secondary=secondary, vector=vector)
    specs = _load_all_specs() if not _SPECS else _SPECS
    spec = specs[name]
    try:
        raw_out = Path(outdir)
        if raw_out.is_symlink():
            raise ValueError("任务必须使用工作台内已预检的影像和新的空目录。")
        src_path = _check_studio_file(source)
        out_path = raw_out.resolve(strict=True)
        if (
            not out_path.is_relative_to(HERE)
            or out_path == HERE
            or not out_path.is_dir()
            or any(out_path.iterdir())
        ):
            raise ValueError("任务必须使用工作台内已预检的影像和新的空目录。")

        sec_path = _check_studio_file(secondary) if secondary is not None else None
        vec_path = _check_studio_file(vector) if vector is not None else None

        with rio.Env(GDAL_PAM_ENABLED="NO", GDAL_TIFF_INTERNAL_MASK=True):
            width, height, crs, transform = _check_input_raster(src_path)
            if sec_path is not None:
                _check_input_raster(sec_path)

            with TemporaryDirectory(prefix="tj_envi_") as tmp:
                ascii_scratch = Path(tmp)
                inputs = ascii_scratch / "inputs"
                inputs.mkdir()
                run_src = (
                    src_path
                    if src_path.as_posix().isascii() and ascii_scratch.as_posix().isascii()
                    else _stage_ascii_raster(src_path, inputs, "_in_pri")
                )
                run_sec = (
                    None
                    if sec_path is None
                    else (
                        sec_path
                        if sec_path.as_posix().isascii() and ascii_scratch.as_posix().isascii()
                        else _stage_ascii_raster(sec_path, inputs, "_in_sec")
                    )
                )
                run_vec = (
                    None
                    if vec_path is None
                    else (
                        vec_path
                        if vec_path.as_posix().isascii() and ascii_scratch.as_posix().isascii()
                        else _stage_ascii_vector(vec_path, inputs, "_in_vec")
                    )
                )
                native = _run(
                    name,
                    spec,
                    run_src,
                    ascii_scratch,
                    options,
                    secondary=run_sec,
                    vector=run_vec,
                )
                if native.resolve().is_relative_to(inputs.resolve()):
                    raise ValueError("任务没有生成独立的输出栅格。")
                final = out_path / "result.tif"
                with rio.open(native) as ds:
                    if ds.width < 1 or ds.height < 1 or ds.count < 1:
                        raise ValueError("ENVI 输出网格异常。")
                    if crs and not ds.crs:
                        if ds.width == width and ds.height == height:
                            profile = ds.profile.copy()
                            profile.pop("blockxsize", None)
                            profile.pop("blockysize", None)
                            profile.update(
                                driver="GTiff",
                                crs=crs,
                                transform=transform,
                                tiled=True,
                                compress="deflate",
                                BIGTIFF="IF_SAFER",
                            )
                            with rio.open(final, "w", **profile) as dst:
                                dst.write(ds.read())
                                if ds.count == 1:
                                    try:
                                        cmap = ds.colormap(1)
                                        if cmap:
                                            dst.write_colormap(1, cmap)
                                    except ValueError:
                                        pass
                        else:
                            raise ValueError("ENVI 输出缺少输入影像的空间参考。")
                    else:
                        copy_raster(
                            ds,
                            final,
                            driver="GTiff",
                            tiled=True,
                            compress="deflate",
                            BIGTIFF="IF_SAFER",
                        )
                with rio.open(final) as check:
                    check.read(1, window=((0, 1), (0, 1)))
                return final
    except ValueError:
        raise
    except (OSError, rio.errors.RasterioError, subprocess.SubprocessError) as exc:
        raise ValueError("无法执行 ENVI 或读取任务成果，请检查数据和本机环境。") from exc
