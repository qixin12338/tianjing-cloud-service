"""ENVI 5.6 Vector / ROI / PointCloud / Conversion headless task adapter."""
from __future__ import annotations

import json
import os
from pathlib import Path
import shutil
import subprocess
from tempfile import TemporaryDirectory
from typing import Any
import zipfile

import engine

KEYWORDS = ("vector", "roi", "pointcloud", "geojson", "shapefile", "geopackage", "ascii")
EXCLUDE = frozenset({
    "DownloadOSMVectors",
    "UploadVectorToArcGISPortal",
    "RegisterVectorWithGeoServer",
    "RegisterRasterWithGeoServer",
})

_URI_INPUT_NAMES = frozenset({
    "INPUT_URI",
    "INPUT_FEATURE_COUNT_URI",
})
_OUTPUT_URI_NAMES = frozenset({
    "OUTPUT_ROI_URI",
    "OUTPUT_VECTOR_URI",
    "OUTPUT_GEOJSON_URI",
    "OUTPUT_FEATURE_COUNT_URI",
    "OUTPUT_REPORT_URI",
    "OUTPUT_POINTCLOUD_URI",
    "OUTPUT_URI",
})
_INTERNAL_PARAMS = _URI_INPUT_NAMES | _OUTPUT_URI_NAMES | frozenset({
    "INPUT_RASTER",
    "INPUT_VECTOR",
    "INPUT_ROI",
    "INPUT_GEOJSON",
    "INPUT_POINTCLOUD",
    "INPUT_POINT_CLOUD",
    "OUTPUT_DIRECTORY",
    "PRODUCTS_LOCATION",
    "URI",
})

_DEFAULT_OUT_EXT = {
    "OUTPUT_ROI_URI": ".xml",
    "OUTPUT_VECTOR_URI": ".shp",
    "OUTPUT_GEOJSON_URI": ".geojson",
    "OUTPUT_FEATURE_COUNT_URI": ".efc",
    "OUTPUT_REPORT_URI": ".txt",
    "OUTPUT_POINTCLOUD_URI": ".las",
    "OUTPUT_URI": ".las",
}

_WGS84_COORD_SYS = {
    "factory": "ENVICoordSys",
    "coord_sys_str": 'GEOGCS["GCS_WGS_1984",DATUM["D_WGS_1984",SPHEROID["WGS_1984",6378137.0,298.257223563]],PRIMEM["Greenwich",0.0],UNIT["Degree",0.0174532925199433]]',
}


def _discover_tasks() -> dict[str, dict[str, Any]]:
    found: dict[str, dict[str, Any]] = {}
    for f in engine._iter_template_files():
        try:
            raw = engine._decode_task_json(f)
        except Exception:
            continue
        name = str(raw.get("name") or f.stem)
        if name in engine.ALLOWED or name in EXCLUDE:
            continue
        if not any(k in name.lower() for k in KEYWORDS):
            continue
        found[name] = raw
    return dict(sorted(found.items()))


_TASKS: dict[str, dict[str, Any]] = _discover_tasks()


def _build_schema(raw: dict[str, Any]) -> list[dict[str, Any]]:
    schema: list[dict[str, Any]] = []
    params = raw.get("parameters") or []
    has_raster = False
    has_vector = False
    for p in params:
        if str(p.get("direction", "input")).lower() != "input":
            continue
        pname = str(p.get("name") or "")
        ptype = str(p.get("type") or p.get("dataType") or "").strip().upper()
        if pname == "INPUT_RASTER":
            has_raster = True
            schema.append({"name": "secondary_raster", "label": "输入栅格", "type": "secondary_raster", "required": True})
            continue
        if pname in ("INPUT_VECTOR", "INPUT_ROI", "INPUT_GEOJSON") or pname in _URI_INPUT_NAMES:
            if not has_vector:
                has_vector = True
                schema.append({"name": "vector_file", "label": "输入矢量/ROI/文件", "type": "vector_file", "required": True})
            continue
        if pname in _INTERNAL_PARAMS or pname.endswith("_URI") or ptype in ("ENVIURI", "ENVIURIARRAY"):
            continue
        raw_choices = p.get("choice_list") if "choice_list" in p else p.get("choiceList")
        if isinstance(raw_choices, dict):
            choices = list(raw_choices.keys())
        elif isinstance(raw_choices, list):
            choices = list(raw_choices)
        else:
            choices = None
        if choices:
            field_type = "select"
        elif ptype in ("BOOL", "BOOLEAN"):
            field_type = "boolean"
        elif ptype in ("INT", "UINT", "LONG", "ULONG", "BYTE", "SHORT", "USHORT"):
            field_type = "integer"
        elif ptype in ("DOUBLE", "FLOAT"):
            field_type = "number"
        elif ptype in ("INTARRAY", "UINTARRAY", "LONGARRAY", "ULONGARRAY", "BYTEARRAY", "SHORTARRAY", "USHORTARRAY", "DOUBLEARRAY", "FLOATARRAY"):
            field_type = "number_list"
        elif ptype in ("STRINGARRAY",):
            field_type = "string_list"
        else:
            field_type = "text"
        entry: dict[str, Any] = {
            "name": pname,
            "label": str(p.get("display_name") or p.get("displayName") or pname),
            "type": field_type,
            "required": bool(p.get("required") or str(p.get("parameterType", "")).lower() == "required"),
        }
        if choices:
            entry["choices"] = choices
        default = p.get("default") if "default" in p else p.get("defaultValue")
        if default is not None:
            entry["default"] = default
        schema.append(entry)
    return schema


def catalog() -> list[dict[str, Any]]:
    items: list[dict[str, Any]] = []
    for name, raw in _TASKS.items():
        if "pointcloud" in name.lower():
            cat = "点云"
        elif "roi" in name.lower():
            cat = "ROI与矢量"
        elif "ascii" in name.lower() or "geopackage" in name.lower() or "geojson" in name.lower():
            cat = "格式转换"
        else:
            cat = "ROI与矢量"
        items.append({
            "name": name,
            "display": str(raw.get("display_name") or raw.get("displayName") or name),
            "category": cat,
            "description": str(raw.get("description") or ""),
            "enabled": True,
            "mode": "envi_report",
            "schema": _build_schema(raw),
        })
    return items


def _safe_copy(src: Path, dst_dir: Path) -> Path:
    p = Path(src)
    if p.is_symlink() or not p.is_file():
        raise ValueError("输入文件无效或为符号链接")
    dst = dst_dir / p.name
    shutil.copy2(p, dst)
    # Copy shapefile / ENVI sidecars when present
    if p.suffix.lower() == ".shp":
        for ext in (".dbf", ".shx", ".prj", ".cpg"):
            side = p.with_suffix(ext)
            if side.is_file() and not side.is_symlink():
                shutil.copy2(side, dst_dir / side.name)
    elif p.suffix.lower() in (".dat", ".img", ".bil", ".bip", ".bsq", ""):
        for hdr in (p.with_suffix(".hdr"), Path(str(p) + ".hdr")):
            if hdr.is_file() and not hdr.is_symlink():
                shutil.copy2(hdr, dst_dir / hdr.name)
                break
    return dst


def _sanitize_json_value(val: Any, scratch_str: str, scratch_posix: str) -> Any:
    if isinstance(val, (int, float, bool)) or val is None:
        return val
    if isinstance(val, str):
        s = val.replace(scratch_str, "<out>").replace(scratch_posix, "<out>")
        return s
    if isinstance(val, list):
        return [_sanitize_json_value(x, scratch_str, scratch_posix) for x in val]
    if isinstance(val, dict):
        return {
            str(k): _sanitize_json_value(v, scratch_str, scratch_posix)
            for k, v in val.items()
        }
    return str(val)


def _reject_path_params(params: dict[str, Any]) -> None:
    for k, v in params.items():
        if isinstance(v, str) and ("://" in v or ":\\" in v or ":/" in v or ".." in v):
            raise ValueError(f"参数 {k} 禁止包含路径或外部地址")


def execute(
    name: str,
    source: Path | None,
    outdir: Path,
    params: dict[str, Any] | None = None,
    secondary: Path | None = None,
    vector: Path | None = None,
) -> dict[str, Any]:
    if name not in _TASKS:
        raise ValueError(f"不支持或未列入白名单的任务: {name}")
    if not engine.ENGINE.is_file():
        raise ValueError("未找到本机正版 ENVI taskengine.exe")

    params = dict(params or {})
    _reject_path_params(params)

    out_dir = Path(outdir)
    out_dir.mkdir(parents=True, exist_ok=True)
    raw_spec = _TASKS[name]
    in_specs = {
        str(p.get("name")): p
        for p in (raw_spec.get("parameters") or [])
        if str(p.get("direction", "input")).lower() == "input"
    }

    with TemporaryDirectory(prefix="tj_vec_") as tmp:
        scratch = Path(tmp)
        call_opts: dict[str, Any] = {}

        raster_src = secondary if secondary is not None else (source if source and Path(source).suffix.lower() in (".tif", ".tiff", ".dat", ".img", "") else None)
        vec_src = vector if vector is not None else (source if source and Path(source).suffix.lower() in (".shp", ".xml", ".geojson", ".json", ".txt", ".csv", ".gpkg", ".efc", ".las", ".laz") else None)

        input_copied_names: set[str] = set()
        if "INPUT_RASTER" in in_specs and raster_src is not None:
            r_local = _safe_copy(Path(raster_src), scratch)
            input_copied_names = {p.name for p in scratch.rglob("*") if p.is_file()}
            call_opts["INPUT_RASTER"] = {"url": r_local.as_posix(), "factory": "URLRaster"}

        if vec_src is not None:
            v_local = _safe_copy(Path(vec_src), scratch)
            input_copied_names = {p.name for p in scratch.rglob("*") if p.is_file()}
            if "INPUT_VECTOR" in in_specs:
                call_opts["INPUT_VECTOR"] = {"url": v_local.as_posix(), "factory": "URLVector"}
            elif "INPUT_ROI" in in_specs:
                call_opts["INPUT_ROI"] = {"url": v_local.as_posix(), "factory": "URLROI"}
            elif "INPUT_GEOJSON" in in_specs:
                gj_obj = json.loads(v_local.read_text(encoding="utf-8"))
                call_opts["INPUT_GEOJSON"] = gj_obj
            elif "INPUT_URI" in in_specs:
                t = str(in_specs["INPUT_URI"].get("type") or "").upper()
                call_opts["INPUT_URI"] = [v_local.as_posix()] if "ARRAY" in t else v_local.as_posix()
            elif "INPUT_FEATURE_COUNT_URI" in in_specs:
                call_opts["INPUT_FEATURE_COUNT_URI"] = v_local.as_posix()
            elif "INPUT_POINTCLOUD" in in_specs:
                call_opts["INPUT_POINTCLOUD"] = {"url": v_local.as_posix(), "factory": "URLPointCloud"}
            elif "INPUT_POINT_CLOUD" in in_specs:
                call_opts["INPUT_POINT_CLOUD"] = {"url": v_local.as_posix(), "factory": "URLPointCloud"}

        if "COORD_SYS" in in_specs and "COORD_SYS" not in params:
            call_opts["COORD_SYS"] = _WGS84_COORD_SYS

        expected_outputs: list[Path] = []
        for pname in in_specs:
            if pname == "OUTPUT_URI" and name == "CreatePointCloud":
                odir = scratch / "pc_out"
                odir.mkdir(parents=True, exist_ok=True)
                call_opts[pname] = odir.as_posix()
            elif pname == "URI" and name == "CreatePointCloudSubProject":
                dest = scratch / "pc_sub.ini"
                call_opts[pname] = dest.as_posix()
                expected_outputs.append(dest)
            elif pname in _OUTPUT_URI_NAMES:
                ext = _DEFAULT_OUT_EXT.get(pname, ".dat")
                dest = scratch / f"{name.lower()}_out{ext}"
                call_opts[pname] = dest.as_posix()
                expected_outputs.append(dest)
            elif pname == "OUTPUT_DIRECTORY":
                odir = scratch / "out_sub"
                odir.mkdir(parents=True, exist_ok=True)
                call_opts[pname] = odir.as_posix()

        for k, v in params.items():
            if k in in_specs and k not in _INTERNAL_PARAMS and k not in call_opts:
                call_opts[k] = v

        payload = json.dumps({"taskName": name, "inputParameters": call_opts}).encode("utf-8")
        env = dict(os.environ, TEMP=str(scratch), TMP=str(scratch), IDL_TMPDIR=str(scratch))
        proc = subprocess.run(
            [str(engine.ENGINE), "ENVI"],
            cwd=scratch,
            env=env,
            input=payload,
            capture_output=True,
            timeout=120,
            creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0),
        )

        stdout_text = proc.stdout.decode("utf-8", errors="replace").strip()
        stderr_text = proc.stderr.decode("utf-8", errors="replace").strip()
        if proc.returncode != 0:
            msg = stderr_text or stdout_text or f"返回码 {proc.returncode}"
            if "licens" in msg.lower():
                raise ValueError("ENVI 扩展许可不可用")
            raise ValueError(f"ENVI 任务 {name} 执行失败: {msg[:300]}")

        parsed: dict[str, Any] = {}
        if stdout_text:
            try:
                parsed = json.loads(stdout_text)
            except json.JSONDecodeError:
                # Find last JSON object line
                for line in reversed(stdout_text.splitlines()):
                    line = line.strip()
                    if line.startswith("{") and line.endswith("}"):
                        try:
                            parsed = json.loads(line)
                            break
                        except json.JSONDecodeError:
                            continue

        out_files: list[Path] = []
        created_files = [
            p for p in sorted(scratch.rglob("*"))
            if p.is_file() and p.name not in input_copied_names
            and p.relative_to(scratch).as_posix() not in input_copied_names
        ]
        # Copy flat outputs directly; bundle nested project directories into a zip
        top_files = [p for p in created_files if p.parent == scratch]
        nested_files = [p for p in created_files if p.parent != scratch]

        for p in top_files:
            dst = out_dir / p.name
            shutil.copy2(p, dst)
            out_files.append(dst)

        if nested_files:
            bundle_path = out_dir / f"{name.lower()}_output.zip"
            with zipfile.ZipFile(bundle_path, "w", compression=zipfile.ZIP_DEFLATED) as zf:
                for p in nested_files:
                    zf.write(p, arcname=p.relative_to(scratch).as_posix())
            out_files.append(bundle_path)

        output_params = parsed.get("outputParameters") if isinstance(parsed, dict) else {}
        if not isinstance(output_params, dict):
            output_params = {}
        clean_out = _sanitize_json_value(output_params, str(scratch), scratch.as_posix())

        if not out_files and clean_out:
            json_path = out_dir / f"{name.lower()}_result.json"
            json_path.write_text(json.dumps(clean_out, ensure_ascii=False, indent=2), encoding="utf-8")
            out_files.append(json_path)

        return {
            "task": name,
            "summary": f"{name} 执行完成，输出 {len(out_files)} 个文件（含 {len(nested_files)} 个工程/子目录文件）" if nested_files else f"{name} 执行完成，输出 {len(out_files)} 个文件",
            "outputs": clean_out,
            "files": out_files,
        }
