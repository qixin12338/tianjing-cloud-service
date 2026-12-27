"""ENVI 5.6 numerical, kernel, statistics, coordinate, and query report tasks."""
from __future__ import annotations

import json
import math
import os
from pathlib import Path
import re
import shutil
import subprocess
from tempfile import TemporaryDirectory
from typing import Any

import engine

_INCLUDE_RE = re.compile(
    r"Kernel|Statistics|Histogram|RasterProperties|RasterMetadataItem|"
    r"Coordinates|Subrects|Threshold|GridDefinition|QUACGainOffset|"
    r"IndexArray|FromArray|GetColor|QuerySpectralIndices|GetVersion"
)
_EXCLUDE_TOKENS = (
    "Vector",
    "ROI",
    "PointCloud",
    "GeoJSON",
    "Shapefile",
    "GeoPackage",
    "ASCII",
)
_ENGINE = engine.ENGINE
_RASTER_TYPES = frozenset({"ENVIRASTER", "ENVIRASTERARRAY"})
_VECTOR_TYPES = frozenset({"ENVIVECTOR", "ENVIVECTORARRAY"})
_SPATIAL_REF_TYPE = "ENVISTANDARDRASTERSPATIALREF"
_URI_OUTPUT_NAMES = frozenset({"OUTPUT_REPORT_URI"})
_CLIENT_PATH_BLOCK_RE = re.compile(r"(^[a-zA-Z]:[\\/]|\\\\|^/|\.\.[\\/])")


def _safe_json(val: Any) -> Any:
    if isinstance(val, float) and not math.isfinite(val):
        return None
    if isinstance(val, dict):
        return {str(k): _safe_json(v) for k, v in val.items()}
    if isinstance(val, (list, tuple)):
        return [_safe_json(v) for v in val]
    if isinstance(val, (str, int, float, bool)) or val is None:
        return val
    return str(val)


def _reject_path_string(val: Any, key: str) -> None:
    if isinstance(val, str) and _CLIENT_PATH_BLOCK_RE.search(val.strip()):
        raise ValueError(f"参数 {key} 不允许包含本地路径或上级目录引用")


def _discover_specs() -> dict[str, dict[str, Any]]:
    specs: dict[str, dict[str, Any]] = {}
    for path in engine._iter_template_files():
        try:
            meta = engine._decode_task_json(path)
        except (OSError, ValueError):
            continue
        name = str(meta.get("name") or path.stem).strip()
        if not name or name in engine.ALLOWED or name in specs:
            continue
        if not _INCLUDE_RE.search(name):
            continue
        if any(tok in name for tok in _EXCLUDE_TOKENS):
            continue

        raw_params = [
            engine._normalize_param(p) for p in (meta.get("parameters") or [])
        ]
        inputs = [p for p in raw_params if p["direction"] == "input"]
        outputs = [p for p in raw_params if p["direction"] == "output"]

        primary_raster = None
        secondary_raster = None
        vector_param = None
        spatial_ref_param = None
        dsr_uri_param = None
        report_uri_param = None
        user_params: dict[str, dict[str, Any]] = {}

        for p in inputs:
            tn = p["type_norm"]
            pn = p["name"]
            if tn in _RASTER_TYPES:
                if primary_raster is None:
                    primary_raster = p
                elif secondary_raster is None:
                    secondary_raster = p
                continue
            if tn in _VECTOR_TYPES and vector_param is None:
                vector_param = p
                continue
            if tn == _SPATIAL_REF_TYPE and spatial_ref_param is None:
                spatial_ref_param = p
                continue
            if pn == "INPUT_DSR_URI" and dsr_uri_param is None:
                dsr_uri_param = p
                continue
            if pn in _URI_OUTPUT_NAMES and report_uri_param is None:
                report_uri_param = p
                continue
            if tn in engine._URI_TYPES:
                continue
            if pn == "OPERATION" and name in (
                "CalculateGridDefinitionFromRasterIntersection",
                "CalculateGridDefinitionFromRasterUnion",
            ):
                continue
            user_params[pn] = p

        cats = meta.get("categories") or []
        raw_cat = str(cats[0]).strip() if cats else "Miscellaneous"
        category = engine.CATEGORIES.get(raw_cat, raw_cat)
        display = str(meta.get("display_name") or name).strip()
        desc = str(meta.get("description") or "").strip()

        specs[name] = {
            "name": name,
            "display": display,
            "category": category,
            "description": desc,
            "primary_raster": primary_raster,
            "secondary_raster": secondary_raster,
            "vector_param": vector_param,
            "spatial_ref_param": spatial_ref_param,
            "dsr_uri_param": dsr_uri_param,
            "report_uri_param": report_uri_param,
            "user_params": user_params,
            "outputs": outputs,
        }
    return specs


_SPECS = _discover_specs()


def _build_schema(spec: dict[str, Any]) -> list[dict[str, Any]]:
    schema: list[dict[str, Any]] = []
    sec = spec["secondary_raster"]
    if sec is not None:
        schema.append({
            "name": sec["name"],
            "label": sec["display"],
            "display": sec["display"],
            "type": "secondary_raster",
            "raw_type": sec["raw_type"],
            "required": sec["required"],
            "description": sec["description"],
        })
    elif spec["primary_raster"] and spec["primary_raster"]["type_norm"] == "ENVIRASTERARRAY":
        schema.append({
            "name": "_SECONDARY_RASTER",
            "label": "辅助栅格（可选）",
            "display": "辅助栅格（可选）",
            "type": "secondary_raster",
            "raw_type": "ENVIRaster",
            "required": False,
            "description": "可选提供第二景栅格共同参与交集或并集网格计算。",
        })
    vec = spec["vector_param"]
    if vec is not None:
        schema.append({
            "name": vec["name"],
            "label": vec["display"],
            "display": vec["display"],
            "type": "vector_file",
            "raw_type": vec["raw_type"],
            "required": vec["required"],
            "description": vec["description"],
        })
    if spec["dsr_uri_param"] is not None:
        dp = spec["dsr_uri_param"]
        schema.append({
            "name": dp["name"],
            "label": dp["display"],
            "display": dp["display"],
            "type": "vector_file",
            "raw_type": dp["raw_type"],
            "required": dp["required"],
            "description": "上传密度分割配置文件（.dsr）。",
        })
    for p in spec["user_params"].values():
        schema.append(engine._ui_schema_entry(p))
    return schema


def catalog() -> list[dict[str, Any]]:
    engine_ok = _ENGINE.is_file()
    items: list[dict[str, Any]] = []
    for name in sorted(_SPECS):
        spec = _SPECS[name]
        items.append({
            "name": name,
            "display": spec["display"],
            "category": spec["category"],
            "description": spec["description"],
            "enabled": engine_ok,
            "mode": "envi_report",
            "schema": _build_schema(spec),
        })
    return items


def _coerce_param(val: Any, p: dict[str, Any]) -> Any:
    tn = p["type_norm"]
    name = p["name"]
    if tn in engine._INT_TYPES:
        return engine._coerce_int(val, p)
    if tn in engine._FLOAT_TYPES:
        return engine._coerce_float(val, p)
    if tn in engine._BOOL_TYPES:
        return engine._coerce_bool(val)
    if tn in engine._STRING_TYPES:
        s = engine._coerce_str(val, p)
        _reject_path_string(s, name)
        return s
    if tn in engine._ARRAY_TYPES:
        if isinstance(val, str):
            text = val.strip()
            if text.startswith("["):
                parsed = json.loads(text)
                if isinstance(parsed, list):
                    return parsed
        if isinstance(val, list) and any(isinstance(x, list) for x in val):
            return val
        return engine._coerce_array(val, p)
    if isinstance(val, str):
        _reject_path_string(val, name)
    return val


def _run_taskengine(task_name: str, input_params: dict[str, Any], scratch: Path) -> dict[str, Any]:
    payload = json.dumps(
        {"taskName": task_name, "inputParameters": input_params},
        ensure_ascii=False,
    ).encode("utf-8")
    env = dict(os.environ, TEMP=str(scratch), TMP=str(scratch), IDL_TMPDIR=str(scratch))
    try:
        proc = subprocess.run(
            [str(_ENGINE), "ENVI"],
            cwd=scratch,
            env=env,
            input=payload,
            capture_output=True,
            timeout=180,
            creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0),
        )
    except subprocess.TimeoutExpired as exc:
        raise ValueError(f"ENVI 任务 {task_name} 执行超时") from exc

    stdout_text = proc.stdout.decode("utf-8", errors="replace").strip()
    stderr_text = proc.stderr.decode("utf-8", errors="replace").strip()
    parsed: dict[str, Any] | None = None
    for line in reversed(stdout_text.splitlines()):
        line = line.strip()
        if line.startswith("{") and line.endswith("}"):
            try:
                obj = json.loads(line)
                if isinstance(obj, dict) and "outputParameters" in obj:
                    parsed = obj
                    break
            except ValueError:
                continue

    if proc.returncode != 0 or parsed is None:
        detail = stderr_text or stdout_text or f"退出码 {proc.returncode}"
        detail = re.sub(r"[A-Za-z]:\\[^\s\"']+", "<local>", detail)
        if "licens" in detail.lower():
            raise ValueError(f"ENVI 许可不可用: {detail[:240]}")
        raise ValueError(f"ENVI 任务 {task_name} 执行失败: {detail[:240]}")
    return _safe_json(parsed.get("outputParameters") or {})


def execute(
    name: str,
    source: str | Path | None,
    outdir: str | Path,
    params: dict[str, Any] | None = None,
    secondary: str | Path | None = None,
    vector: str | Path | None = None,
) -> dict[str, Any]:
    if not isinstance(name, str) or name not in _SPECS:
        raise ValueError(f"不支持或未列入白名单的报告任务: {name}")
    if not _ENGINE.is_file():
        raise ValueError("未找到本机 ENVI taskengine.exe")

    spec = _SPECS[name]
    raw_params = dict(params or {})
    if not isinstance(raw_params, dict):
        raise ValueError("params 必须为 JSON 对象")

    allowed_keys = set(spec["user_params"].keys())
    unknown = sorted(set(raw_params.keys()) - allowed_keys)
    if unknown:
        raise ValueError(f"存在不支持或被拒绝的参数: {', '.join(unknown)}")

    out_path = Path(outdir).resolve()
    out_path.mkdir(parents=True, exist_ok=True)

    call_opts: dict[str, Any] = {}
    for pname, pmeta in spec["user_params"].items():
        if pname not in raw_params or raw_params[pname] is None or raw_params[pname] == "":
            if pmeta["required"] and not pmeta["has_default"]:
                raise ValueError(f"缺少必填参数: {pname}")
            continue
        call_opts[pname] = _coerce_param(raw_params[pname], pmeta)

    files_out: list[Path] = []
    with TemporaryDirectory(prefix="tj_report_") as td:
        scratch = Path(td).resolve()

        staged_source: Path | None = None
        if source is not None and str(source).strip():
            src_path = Path(source).resolve()
            if not src_path.is_file():
                raise ValueError("输入栅格文件不存在")
            staged_source = engine._stage_ascii_raster(src_path, scratch, "src")

        staged_secondary: Path | None = None
        if secondary is not None and str(secondary).strip():
            sec_path = Path(secondary).resolve()
            if not sec_path.is_file():
                raise ValueError("辅助栅格文件不存在")
            staged_secondary = engine._stage_ascii_raster(sec_path, scratch, "sec")

        pri_ras = spec["primary_raster"]
        if pri_ras is not None:
            if staged_source is None:
                raise ValueError(f"任务 {name} 需要输入栅格")
            pri_obj = {"url": staged_source.as_posix(), "factory": "URLRaster"}
            if pri_ras["type_norm"] == "ENVIRASTERARRAY":
                ras_list = [pri_obj]
                if staged_secondary is not None:
                    ras_list.append({"url": staged_secondary.as_posix(), "factory": "URLRaster"})
                call_opts[pri_ras["name"]] = ras_list
            else:
                call_opts[pri_ras["name"]] = pri_obj

        sec_ras = spec["secondary_raster"]
        if sec_ras is not None and staged_secondary is not None:
            sec_obj = {"url": staged_secondary.as_posix(), "factory": "URLRaster"}
            call_opts[sec_ras["name"]] = (
                [sec_obj] if sec_ras["type_norm"] == "ENVIRASTERARRAY" else sec_obj
            )

        vec_par = spec["vector_param"]
        if vec_par is not None:
            if vector is None or not str(vector).strip():
                if vec_par["required"]:
                    raise ValueError(f"任务 {name} 需要上传矢量文件")
            else:
                vec_path = Path(vector).resolve()
                if not vec_path.is_file():
                    raise ValueError("输入矢量文件不存在")
                prepared_vec = engine._prepare_vector(vec_path, scratch)
                vec_obj = {"url": prepared_vec.as_posix(), "factory": "URLVector"}
                call_opts[vec_par["name"]] = (
                    [vec_obj] if vec_par["type_norm"] == "ENVIVECTORARRAY" else vec_obj
                )

        dsr_par = spec["dsr_uri_param"]
        if dsr_par is not None:
            if vector is None or not str(vector).strip():
                raise ValueError(f"任务 {name} 需要上传 .dsr 密度分割配置文件")
            dsr_path = Path(vector).resolve()
            if not dsr_path.is_file():
                raise ValueError("密度分割配置文件不存在")
            staged_dsr = scratch / "input.dsr"
            shutil.copy2(dsr_path, staged_dsr)
            call_opts[dsr_par["name"]] = staged_dsr.as_posix()

        sr_par = spec["spatial_ref_param"]
        if sr_par is not None:
            if staged_source is None:
                raise ValueError(f"任务 {name} 需要提供含空间参考的栅格")
            props = _run_taskengine(
                "RasterProperties",
                {"INPUT_RASTER": {"url": staged_source.as_posix(), "factory": "URLRaster"}},
                scratch,
            )
            sr = props.get("SPATIAL_REFERENCE")
            if not isinstance(sr, dict):
                raise ValueError("未能从输入栅格读取空间参考信息")
            call_opts[sr_par["name"]] = sr

        report_par = spec["report_uri_param"]
        report_tmp: Path | None = None
        if report_par is not None:
            report_tmp = scratch / "envi_report.txt"
            call_opts[report_par["name"]] = report_tmp.as_posix()

        output_params = _run_taskengine(name, call_opts, scratch)

        if report_tmp is not None and report_tmp.is_file():
            dest_txt = out_path / f"{name}_report.txt"
            shutil.copy2(report_tmp, dest_txt)
            files_out.append(dest_txt)

    report_json = out_path / f"{name}.json"
    result_payload = {
        "task": name,
        "display": spec["display"],
        "mode": "envi_report",
        "outputParameters": output_params,
    }
    report_json.write_text(
        json.dumps(result_payload, ensure_ascii=False, indent=2),
        encoding="utf-8",
    )
    files_out.insert(0, report_json)

    return {
        **result_payload,
        "files": files_out,
    }
