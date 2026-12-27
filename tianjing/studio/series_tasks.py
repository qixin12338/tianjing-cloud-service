"""ENVI 5.6 Raster Series, Time Series, Spectral Library & Video headless adapter."""
from __future__ import annotations

import json
import os
from pathlib import Path
import re
import shutil
import subprocess
from tempfile import TemporaryDirectory
from typing import Any
import zipfile

import rasterio

import engine

TASK_NAMES: tuple[str, ...] = (
    "BuildRasterSeries",
    "BuildTimeSeries",
    "ExtractRastersFromRasterSeries",
    "RegridRasterSeries",
    "RegridRasterSeriesByIndex",
    "RegridRasterSeriesByIntersection",
    "RegridRasterSeriesByUnion",
    "GetSpectrumFromLibrary",
    "QuerySpectralLibrary",
    "ResampleSpectrum",
    "DimensionalityExpansionSpectralLibrary",
    "VideoToRasterSeries",
)

SERIES_TASKS = frozenset({
    "BuildRasterSeries",
    "BuildTimeSeries",
    "ExtractRastersFromRasterSeries",
    "RegridRasterSeries",
    "RegridRasterSeriesByIndex",
    "RegridRasterSeriesByIntersection",
    "RegridRasterSeriesByUnion",
})
REGRID_TASKS = frozenset({
    "RegridRasterSeries",
    "RegridRasterSeriesByIndex",
    "RegridRasterSeriesByIntersection",
    "RegridRasterSeriesByUnion",
})
SPECLIB_TASKS = frozenset({
    "GetSpectrumFromLibrary",
    "QuerySpectralLibrary",
    "DimensionalityExpansionSpectralLibrary",
})

_INTERNAL_PARAMS = frozenset({
    "INPUT_RASTERS",
    "INPUT_RASTER",
    "INPUT_RASTERSERIES",
    "INPUT_RASTER_SERIES",
    "INPUT_SPECTRAL_LIBRARY",
    "INPUT_VIDEO_URI",
    "GRID_DEFINITION",
    "OUTPUT_RASTERSERIES_URI",
    "OUTPUT_SPECTRAL_LIBRARY_URI",
})

_RESAMPLING_CHOICES = ["Nearest Neighbor", "Bilinear", "Cubic Convolution"]
_TRANSFORM_CHOICES = ["Polynomial", "Rigorous"]
_UNITS_CHOICES = ["Micrometers", "Nanometers", "Wavenumber", "GHz", "MHz", "Index", "Unknown"]


def _discover_tasks() -> dict[str, dict[str, Any]]:
    found: dict[str, dict[str, Any]] = {}
    base = engine.TEMPLATES
    for name in TASK_NAMES:
        f = base / f"{name}.task"
        if not f.is_file():
            continue
        raw = f.read_bytes()
        try:
            meta = json.loads(raw.decode("utf-8-sig"))
        except UnicodeDecodeError:
            meta = json.loads(raw.decode("gb18030"))
        found[name] = meta
    return found


_TASKS: dict[str, dict[str, Any]] = _discover_tasks()


def _build_schema(name: str, raw: dict[str, Any]) -> list[dict[str, Any]]:
    schema: list[dict[str, Any]] = []
    if name in SERIES_TASKS:
        schema.append({
            "name": "secondary_raster",
            "label": "第二景栅格（用于构建两景序列）",
            "type": "secondary_raster",
            "required": True,
        })
    elif name == "QuerySpectralLibrary":
        schema.append({
            "name": "vector_file",
            "label": "波谱库文件（.sli，需同名 .hdr）",
            "type": "vector_file",
            "required": True,
        })
    elif name == "GetSpectrumFromLibrary":
        schema.append({
            "name": "vector_file",
            "label": "波谱库文件（.sli，需同名 .hdr）",
            "type": "vector_file",
            "required": True,
        })
    elif name == "DimensionalityExpansionSpectralLibrary":
        schema.append({
            "name": "vector_file",
            "label": "波谱库文件（.sli，需同名 .hdr）",
            "type": "vector_file",
            "required": True,
        })
        schema.append({
            "name": "secondary_raster",
            "label": "目标匹配栅格",
            "type": "secondary_raster",
            "required": False,
        })
    elif name == "VideoToRasterSeries":
        schema.append({
            "name": "vector_file",
            "label": "视频文件",
            "type": "vector_file",
            "required": True,
        })

    for p in raw.get("parameters") or []:
        if str(p.get("direction", "input")).lower() != "input":
            continue
        pname = str(p.get("name") or "")
        if pname in _INTERNAL_PARAMS or pname.endswith("_URI"):
            continue
        ptype = str(p.get("type") or "").strip().lower()
        choices = p.get("choice_list")
        if isinstance(choices, list) and choices:
            ftype = "select"
        elif ptype in ("boolean", "bool"):
            ftype = "bool"
        elif ptype in ("int", "uint", "long", "ulong", "byte"):
            ftype = "int"
        elif ptype in ("double", "float"):
            ftype = "float"
        elif ptype == "doublearray":
            ftype = "number_list"
        else:
            ftype = "string"
        entry: dict[str, Any] = {
            "name": pname,
            "label": str(p.get("display_name") or pname),
            "type": ftype,
            "required": bool(p.get("required", False)),
        }
        if isinstance(choices, list) and choices:
            entry["options"] = [str(c) for c in choices]
        if p.get("default") is not None:
            entry["default"] = p.get("default")
        schema.append(entry)
    return schema


def catalog() -> list[dict[str, Any]]:
    items: list[dict[str, Any]] = []
    for name in TASK_NAMES:
        raw = _TASKS.get(name)
        if not raw:
            continue
        if name in SPECLIB_TASKS or name == "ResampleSpectrum":
            cat = "光谱工具"
        elif name == "VideoToRasterSeries":
            cat = "栅格序列"
        else:
            cat = "栅格序列"
        items.append({
            "name": name,
            "display": str(raw.get("display_name") or name),
            "category": cat,
            "description": str(raw.get("description") or ""),
            "enabled": engine.ENGINE.is_file(),
            "mode": "envi_report",
            "schema": _build_schema(name, raw),
        })
    return items


def _safe_copy(src: Path, dst_dir: Path, dst_name: str | None = None) -> Path:
    p = Path(src)
    if p.is_symlink() or not p.is_file():
        raise ValueError("输入文件无效或为符号链接")
    target_name = dst_name or p.name
    dst = dst_dir / target_name
    shutil.copy2(p, dst)
    # Copy sidecar .hdr for ENVI / spectral library files
    if p.suffix.lower() in (".sli", ".dat", ".img", ".bil", ".bip", ".bsq", ""):
        for hdr in (p.with_suffix(".hdr"), Path(str(p) + ".hdr")):
            if hdr.is_file() and not hdr.is_symlink():
                dst_hdr = dst.with_suffix(".hdr") if hdr.name == p.with_suffix(".hdr").name else Path(str(dst) + ".hdr")
                shutil.copy2(hdr, dst_hdr)
                break
    return dst


def _reject_path_params(params: dict[str, Any]) -> None:
    for k, v in params.items():
        if isinstance(v, str) and ("://" in v or ":\\" in v or ":/" in v or ".." in v):
            raise ValueError(f"参数 {k} 禁止包含路径或外部地址")


def _parse_float_array(raw: Any, param_name: str) -> list[float]:
    if isinstance(raw, (list, tuple)):
        return [float(x) for x in raw]
    if isinstance(raw, str):
        parts = [x.strip() for x in raw.split(",") if x.strip()]
        if not parts:
            raise ValueError(f"参数 {param_name} 不能为空")
        return [float(x) for x in parts]
    raise ValueError(f"参数 {param_name} 必须为数值数组或逗号分隔字符串")


def _run_taskengine(task_name: str, input_params: dict[str, Any], scratch: Path, timeout: int = 120) -> dict[str, Any]:
    payload = json.dumps({"taskName": task_name, "inputParameters": input_params}).encode("utf-8")
    env = dict(os.environ, TEMP=str(scratch), TMP=str(scratch), IDL_TMPDIR=str(scratch))
    proc = subprocess.run(
        [str(engine.ENGINE), "ENVI"],
        cwd=scratch,
        env=env,
        input=payload,
        capture_output=True,
        timeout=timeout,
        creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0),
    )
    stdout_text = proc.stdout.decode("utf-8", errors="replace").strip()
    stderr_text = proc.stderr.decode("utf-8", errors="replace").strip()
    if proc.returncode != 0:
        msg = stderr_text or stdout_text or f"返回码 {proc.returncode}"
        if "licens" in msg.lower():
            raise ValueError("ENVI 扩展许可不可用")
        raise ValueError(f"ENVI 任务 {task_name} 执行失败: {msg[:350]}")

    if not stdout_text:
        return {}
    try:
        return json.loads(stdout_text)
    except json.JSONDecodeError:
        for line in reversed(stdout_text.splitlines()):
            line = line.strip()
            if line.startswith("{") and line.endswith("}"):
                try:
                    return json.loads(line)
                except json.JSONDecodeError:
                    continue
    return {}


def _grid_definition_from_raster(raster_path: Path) -> dict[str, Any]:
    with rasterio.open(raster_path) as ds:
        if ds.crs is None:
            raise ValueError("构建 ENVIGridDefinition 需要源栅格包含有效坐标系 CRS")
        wkt = ds.crs.to_wkt()
        t = ds.transform
        return {
            "factory": "ENVIGridDefinition",
            "coord_sys": {"factory": "ENVICoordSys", "coord_sys_str": wkt},
            "pixel_size": [abs(float(t.a)), abs(float(t.e))],
            "tie_point_pixel": [0.0, 0.0],
            "tie_point_map": [float(t.c), float(t.f)],
            "ncolumns": int(ds.width),
            "nrows": int(ds.height),
        }


def _relativize_series_text(txt: str, scratch: Path, out_dir: Path, name_map: dict[str, Path]) -> str:
    """Convert absolute scratch/outdir paths inside a .series file into bare filenames."""
    updated = txt
    for old_s, new_p in name_map.items():
        if old_s in updated:
            updated = updated.replace(old_s, new_p.name)
    scratch_posix = scratch.as_posix().rstrip("/")
    scratch_win = str(scratch).rstrip("\\")
    out_posix = out_dir.as_posix().rstrip("/")
    out_win = str(out_dir).rstrip("\\")
    for prefix in (
        scratch_win.replace("\\", "\\\\") + "\\\\",
        scratch_win.replace("\\", "\\\\") + "\\",
        scratch_win + "\\",
        scratch_posix + "/",
        out_win.replace("\\", "\\\\") + "\\\\",
        out_win.replace("\\", "\\\\") + "\\",
        out_win + "\\",
        out_posix + "/",
    ):
        updated = re.sub(re.escape(prefix), "", updated, flags=re.IGNORECASE)
    # Also strip any residual directory prefix in JSON/XML path strings pointing to scratch/out_dir
    for prefix in (
        scratch_win.replace("\\", "\\\\"),
        scratch_posix,
        scratch_win,
        out_posix,
        out_win,
    ):
        updated = re.sub(re.escape(prefix) + r"[\\/]+", "", updated, flags=re.IGNORECASE)
    return updated


def _rewrite_and_copy_outputs(scratch: Path, out_dir: Path, input_names: set[str]) -> list[Path]:
    """Copy produced files into out_dir and rewrite scratch paths (relative bare names in .series)."""
    copied: list[Path] = []
    name_map: dict[str, Path] = {}
    allowed_exts = {".series", ".dat", ".hdr", ".tif", ".tiff", ".sli", ".xml", ".json", ".txt", ".csv"}
    scratch_posix = scratch.as_posix().rstrip("/")
    scratch_win = str(scratch).rstrip("\\")

    for p in sorted(scratch.rglob("*")):
        if not p.is_file() or p.name in input_names:
            continue
        if p.suffix.lower() not in allowed_exts:
            continue
        dst = out_dir / p.name
        if dst.exists():
            dst = out_dir / f"{p.stem}_{len(copied)}{p.suffix}"
        shutil.copy2(p, dst)
        copied.append(dst)
        name_map[p.as_posix()] = dst
        name_map[str(p)] = dst
        name_map[str(p).replace("\\", "\\\\")] = dst

    out_posix = out_dir.as_posix().rstrip("/")
    out_win = str(out_dir).rstrip("\\")
    scratch_win_esc = scratch_win.replace("\\", "\\\\")
    out_win_esc = out_win.replace("\\", "\\\\")
    for dst in copied:
        ext = dst.suffix.lower()
        if ext in (".series", ".json", ".txt", ".xml"):
            try:
                txt = dst.read_bytes().decode("utf-8-sig")
            except Exception:
                continue
            if ext == ".series":
                updated = _relativize_series_text(txt, scratch, out_dir, name_map)
            else:
                updated = txt
                for old_s, new_p in name_map.items():
                    if old_s in updated:
                        updated = updated.replace(old_s, new_p.name)
                for old_dir, new_dir in (
                    (scratch_win_esc, out_win_esc),
                    (scratch_posix, out_posix),
                    (scratch_win, out_win),
                ):
                    updated = re.sub(re.escape(old_dir), lambda _: new_dir, updated, flags=re.IGNORECASE)
            if updated != txt:
                dst.write_text(updated, encoding="utf-8")

    return copied


def _sanitize_value(val: Any, scratch: Path, out_dir: Path) -> Any:
    scratch_posix = scratch.as_posix().rstrip("/")
    scratch_win = str(scratch).rstrip("\\")
    out_posix = out_dir.as_posix().rstrip("/")
    if isinstance(val, str):
        return val.replace(scratch_posix, out_posix).replace(scratch_win, str(out_dir))
    if isinstance(val, (int, float, bool)) or val is None:
        return val
    if isinstance(val, list):
        return [_sanitize_value(x, scratch, out_dir) for x in val]
    if isinstance(val, dict):
        # Never expose raw deleted temp URL objects untouched
        return {str(k): _sanitize_value(v, scratch, out_dir) for k, v in val.items()}
    return str(val)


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

    with TemporaryDirectory(prefix="tj_ser_") as tmp:
        scratch = Path(tmp)
        input_names: set[str] = set()
        call_opts: dict[str, Any] = {}

        if name in SERIES_TASKS:
            if source is None or secondary is None:
                raise ValueError(f"{name} 需要提供两景栅格（source 与 secondary）")
            r1 = _safe_copy(Path(source), scratch, dst_name=f"scene1{Path(source).suffix or '.tif'}")
            r2 = _safe_copy(Path(secondary), scratch, dst_name=f"scene2{Path(secondary).suffix or '.tif'}")
            input_names.update({r1.name, r2.name, r1.with_suffix(".hdr").name, r2.with_suffix(".hdr").name})

            if name in ("BuildRasterSeries", "BuildTimeSeries"):
                call_opts["INPUT_RASTERS"] = [
                    {"url": r1.as_posix(), "factory": "URLRaster"},
                    {"url": r2.as_posix(), "factory": "URLRaster"},
                ]
                dest_series = scratch / f"{name.lower()}_out.series"
                call_opts["OUTPUT_RASTERSERIES_URI"] = dest_series.as_posix()
            else:
                # Build an intermediate 2-scene series first, then execute extract/regrid on it
                pre_series = scratch / "input_2scene.series"
                _run_taskengine(
                    "BuildRasterSeries",
                    {
                        "INPUT_RASTERS": [
                            {"url": r1.as_posix(), "factory": "URLRaster"},
                            {"url": r2.as_posix(), "factory": "URLRaster"},
                        ],
                        "OUTPUT_RASTERSERIES_URI": pre_series.as_posix(),
                    },
                    scratch,
                )
                if not pre_series.is_file():
                    raise ValueError("前置 BuildRasterSeries 未生成有效 .series 文件")
                # Keep pre_series as output reference only if needed by extract; regrid creates its own series
                series_obj = {"url": pre_series.as_posix(), "factory": "URLRasterSeries"}
                if name == "ExtractRastersFromRasterSeries":
                    call_opts["INPUT_RASTER_SERIES"] = series_obj
                else:
                    call_opts["INPUT_RASTERSERIES"] = series_obj
                    resamp = str(params.get("RESAMPLING", "Nearest Neighbor"))
                    if resamp in _RESAMPLING_CHOICES:
                        call_opts["RESAMPLING"] = resamp
                    if name == "RegridRasterSeries":
                        call_opts["GRID_DEFINITION"] = _grid_definition_from_raster(r1)
                    elif name == "RegridRasterSeriesByIndex":
                        call_opts["RASTER_INDEX"] = int(params.get("RASTER_INDEX", 0))
                    dest_series = scratch / f"{name.lower()}_out.series"
                    call_opts["OUTPUT_RASTERSERIES_URI"] = dest_series.as_posix()

        elif name in SPECLIB_TASKS:
            lib_src = vector if vector is not None else source
            if lib_src is None:
                raise ValueError(f"{name} 需要提供波谱库文件（.sli 及同名 .hdr）")
            sli_local = _safe_copy(Path(lib_src), scratch)
            input_names.update({sli_local.name, sli_local.with_suffix(".hdr").name})
            call_opts["INPUT_SPECTRAL_LIBRARY"] = {"url": sli_local.as_posix(), "factory": "URLSpectralLibrary"}

            if name == "GetSpectrumFromLibrary":
                spec_name = str(params.get("SPECTRUM_NAME", "")).strip()
                if not spec_name:
                    raise ValueError("GetSpectrumFromLibrary 需要提供 SPECTRUM_NAME")
                call_opts["SPECTRUM_NAME"] = spec_name
            elif name == "DimensionalityExpansionSpectralLibrary":
                raster_src = secondary if secondary is not None else source
                if raster_src is None or Path(raster_src).suffix.lower() == ".sli":
                    raise ValueError("DimensionalityExpansionSpectralLibrary 需要提供目标匹配栅格")
                r_local = _safe_copy(Path(raster_src), scratch)
                input_names.update({r_local.name, r_local.with_suffix(".hdr").name})
                call_opts["INPUT_RASTER"] = {"url": r_local.as_posix(), "factory": "URLRaster"}
                if params.get("REFLECTANCE_SCALE_FACTOR") is not None:
                    call_opts["REFLECTANCE_SCALE_FACTOR"] = float(params["REFLECTANCE_SCALE_FACTOR"])
                dest_sli = scratch / "expanded_speclib.sli"
                call_opts["OUTPUT_SPECTRAL_LIBRARY_URI"] = dest_sli.as_posix()

        elif name == "ResampleSpectrum":
            call_opts["INPUT_SPECTRUM"] = _parse_float_array(params.get("INPUT_SPECTRUM"), "INPUT_SPECTRUM")
            call_opts["INPUT_WAVELENGTHS"] = _parse_float_array(params.get("INPUT_WAVELENGTHS"), "INPUT_WAVELENGTHS")
            call_opts["RESAMPLE_WAVELENGTHS"] = _parse_float_array(params.get("RESAMPLE_WAVELENGTHS"), "RESAMPLE_WAVELENGTHS")
            in_u = params.get("INPUT_WAVELENGTH_UNITS")
            if in_u in _UNITS_CHOICES:
                call_opts["INPUT_WAVELENGTH_UNITS"] = in_u
            out_u = params.get("RESAMPLE_WAVELENGTH_UNITS")
            if out_u in _UNITS_CHOICES:
                call_opts["RESAMPLE_WAVELENGTH_UNITS"] = out_u
            if params.get("MISSING") is not None:
                call_opts["MISSING"] = float(params["MISSING"])

        elif name == "VideoToRasterSeries":
            vid_src = vector if vector is not None else source
            if vid_src is None:
                raise ValueError("VideoToRasterSeries 需要提供本地视频文件")
            v_local = _safe_copy(Path(vid_src), scratch)
            input_names.add(v_local.name)
            call_opts["INPUT_VIDEO_URI"] = v_local.as_posix()
            for opt_key in ("START_FRAME", "SKIP_FRAMES", "TOTAL_FRAMES"):
                if params.get(opt_key) is not None:
                    call_opts[opt_key] = int(params[opt_key])
            for opt_key in ("START_SECONDS", "SKIP_SECONDS", "TOTAL_SECONDS"):
                if params.get(opt_key) is not None:
                    call_opts[opt_key] = float(params[opt_key])
            for opt_key in ("COMPUTE_SKIP", "SEEK_TO_METADATA"):
                if params.get(opt_key) is not None:
                    call_opts[opt_key] = bool(params[opt_key])
            if params.get("FRAME_BASENAME"):
                call_opts["FRAME_BASENAME"] = str(params["FRAME_BASENAME"])
            dest_series = scratch / "video_series_out.series"
            call_opts["OUTPUT_RASTERSERIES_URI"] = dest_series.as_posix()

        parsed = _run_taskengine(name, call_opts, scratch)
        raw_out = parsed.get("outputParameters") if isinstance(parsed, dict) else {}
        if not isinstance(raw_out, dict):
            raw_out = {}

        out_files = _rewrite_and_copy_outputs(scratch, out_dir, input_names)
        # Ensure any output .series file also keeps referenced scenes inside out_dir with bare relative names
        if name in SERIES_TASKS or name == "VideoToRasterSeries":
            for scene_name in ("scene1", "scene2"):
                for ext in (".tif", ".tiff", ".dat", ".hdr"):
                    cand = scratch / f"{scene_name}{ext}"
                    if cand.is_file():
                        dst_scene = out_dir / cand.name
                        if not dst_scene.exists():
                            shutil.copy2(cand, dst_scene)
                            out_files.append(dst_scene)
            name_map = {f.as_posix(): f for f in out_files}
            for f in out_files:
                if f.suffix.lower() == ".series":
                    try:
                        txt = f.read_text(encoding="utf-8-sig")
                        updated = _relativize_series_text(txt, scratch, out_dir, name_map)
                        if updated != txt:
                            f.write_text(updated, encoding="utf-8")
                    except Exception:
                        pass

        # Package complete self-contained ZIP whenever a .series file is produced
        series_files = [f for f in out_files if f.suffix.lower() == ".series"]
        if series_files:
            bundle_zip = out_dir / f"{name.lower()}_bundle.zip"
            with zipfile.ZipFile(bundle_zip, "w", compression=zipfile.ZIP_DEFLATED) as zf:
                added: set[str] = set()
                for f in out_files:
                    if f.is_file() and f.name not in added:
                        zf.write(f, arcname=f.name)
                        added.add(f.name)
            out_files.append(bundle_zip)

        clean_out = _sanitize_value(raw_out, scratch, out_dir)
        report_path = out_dir / f"{name.lower()}_report.json"
        report_path.write_text(
            json.dumps({"task": name, "outputs": clean_out, "files": [f.name for f in out_files]}, ensure_ascii=False, indent=2),
            encoding="utf-8",
        )
        out_files.append(report_path)

        return {
            "task": name,
            "summary": f"{name} 执行完成，输出 {len(out_files)} 个文件",
            "outputs": clean_out,
            "files": out_files,
        }
