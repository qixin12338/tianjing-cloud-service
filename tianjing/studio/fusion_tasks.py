"""Locally staged ENVI 5.6 pan-sharpening batch, auto-matching, and Landsat NNDiffuse extensions."""
from __future__ import annotations

import json
import os
from pathlib import Path
import re
import shutil
import subprocess
from tempfile import TemporaryDirectory
from typing import Any

import rasterio as rio

import engine

PAN_BATCH = "PanSharpening4ServerDuBatch"
AUTO_MATCH = "PanSharpeningAutoMatching4Server"
LANDSAT_NN = "NNDiffuseBatchforLandsatDuBatch"
ALLOWED = frozenset({PAN_BATCH, AUTO_MATCH, LANDSAT_NN})

_POSTFIX_RE = re.compile(r"^[\w-]{1,64}(?:\.(?:dat|tiff?|img|bsq|bil|bip))?$", re.I)
_ALLOWED_METHODS = ("NNDiffuse Pan Sharpening", "Gram-Schmidt Pan Sharpening")
_SINGLE_TASK_FOR_METHOD = {
    "NNDiffuse Pan Sharpening": "NNDiffusePanSharpening",
    "Gram-Schmidt Pan Sharpening": "GramSchmidtPanSharpening",
}
_SAFE_OUT_EXTS = {".dat", ".img", ".hdr", ".tif", ".tiff"}
_LANDSAT_COMPANION_EXTS = {".txt", ".tif", ".tiff"}


def catalog() -> list[dict[str, Any]]:
    result: list[dict[str, Any]] = []
    for name in sorted(ALLOWED):
        meta = engine._SPECS[name]["meta"]
        schema: list[dict[str, Any]] = []
        if name == PAN_BATCH:
            schema = [
                {
                    "name": "input_high_rasters",
                    "type": "secondary_raster",
                    "label": "高分辨率全色影像（PAN）",
                    "required": True,
                },
                {
                    "name": "method",
                    "type": "select",
                    "label": "融合方法",
                    "options": list(_ALLOWED_METHODS),
                    "default": "NNDiffuse Pan Sharpening",
                    "required": True,
                },
                {
                    "name": "output_postfix",
                    "type": "text",
                    "label": "输出后缀",
                    "default": "_sharpening.dat",
                    "required": False,
                },
            ]
        elif name == AUTO_MATCH:
            schema = [
                {
                    "name": "_SECONDARY_RASTER",
                    "type": "secondary_raster",
                    "label": "高分辨率全色影像（PAN）",
                    "required": True,
                },
            ]
        elif name == LANDSAT_NN:
            schema = [
                {
                    "name": "PRODUCT",
                    "type": "vector_file",
                    "label": "Landsat MTL.txt 及同景波段文件（可选；留空则直接使用多光谱+全色运行原版 NNDiffuse）",
                    "required": False,
                },
                {
                    "name": "input_high_rasters",
                    "type": "secondary_raster",
                    "label": "高分辨率全色影像（PAN，直接替代模式必填）",
                    "required": False,
                },
                {
                    "name": "output_postfix",
                    "type": "text",
                    "label": "输出后缀",
                    "default": "_nndiffuse.dat",
                    "required": False,
                },
            ]
        result.append({
            "name": name,
            "display": meta.get("display_name") or meta.get("displayName") or name,
            "category": "图像融合与锐化",
            "description": meta.get("description", ""),
            "mode": "envi_report",
            "enabled": engine.ENGINE.is_file(),
            "schema": schema,
        })
    return result


def _validate_postfix(raw: Any, default: str) -> str:
    if raw is None or raw == "":
        return default
    if not isinstance(raw, str) or not _POSTFIX_RE.fullmatch(raw.strip()):
        raise ValueError("输出后缀仅允许字母、数字、下划线、连字符及安全栅格扩展名，禁止目录路径。")
    return raw.strip()


def _check_input_file(raw: Path | str | None, label: str) -> Path:
    if raw is None:
        raise ValueError(f"请提供{label}。")
    p = Path(raw)
    if p.is_symlink() or not p.is_file():
        raise ValueError(f"{label}不存在或为非法符号链接。")
    return p.resolve(strict=True)


def _invoke_envi(task_name: str, task_opts: dict[str, Any], cwd: Path, timeout: int = 180) -> subprocess.CompletedProcess[bytes]:
    env = dict(os.environ, TMP=str(cwd), TEMP=str(cwd), IDL_TMPDIR=str(cwd))
    return subprocess.run(
        [str(engine.ENGINE), "ENVI"],
        cwd=cwd,
        env=env,
        input=json.dumps({"taskName": task_name, "inputParameters": task_opts}).encode("utf-8"),
        capture_output=True,
        timeout=timeout,
        creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0),
    )


def _parse_output_params(stdout_bytes: bytes) -> dict[str, Any]:
    text = stdout_bytes.decode("utf-8", errors="replace").strip()
    start = text.find("{")
    if start < 0:
        return {}
    try:
        data = json.loads(text[start:])
        return data.get("outputParameters") or {}
    except json.JSONDecodeError:
        return {}


def _err_snippet(proc: subprocess.CompletedProcess[bytes], scratch: Path) -> str:
    msg = (proc.stderr or proc.stdout).decode("utf-8", errors="replace").strip()
    msg = msg.replace(str(scratch), "[工作目录]").replace(scratch.as_posix(), "[工作目录]")
    return msg[:320]


def _collect_outputs(search_root: Path, inputs: set[Path], outdir: Path) -> tuple[list[Path], list[list[int]]]:
    files: list[Path] = []
    shapes: list[list[int]] = []
    for path in sorted(search_root.rglob("*")):
        if (
            not path.is_file()
            or path in inputs
            or path.is_symlink()
            or path.suffix.lower() not in _SAFE_OUT_EXTS
        ):
            continue
        if path.suffix.lower() != ".hdr":
            with rio.open(path) as ds:
                if ds.width < 1 or ds.height < 1 or ds.count < 1:
                    raise ValueError("ENVI 输出栅格尺寸异常。")
                ds.read(1, window=((0, 1), (0, 1)))
                shapes.append([ds.width, ds.height, ds.count])
        target = outdir / path.name
        shutil.copyfile(path, target)
        files.append(target)
    return files, shapes


def execute(
    name: str,
    source: str | Path,
    outdir: str | Path,
    params: dict[str, Any] | None = None,
    secondary: str | Path | None = None,
    vector: str | Path | None = None,
) -> dict[str, Any]:
    if name not in ALLOWED:
        raise ValueError("无效的融合扩展任务。")
    if not engine.ENGINE.is_file():
        raise ValueError("本机未找到 ENVI 5.6 taskengine.exe。")

    clean_params = params or {}
    if not isinstance(clean_params, dict):
        raise ValueError("任务参数必须为对象。")

    allowed_keys = {
        PAN_BATCH: {"method", "output_postfix"},
        AUTO_MATCH: set(),
        LANDSAT_NN: {"output_postfix"},
    }[name]
    if set(clean_params.keys()) - allowed_keys:
        raise ValueError("不支持的任务参数，禁止传入外部路径或命令。")

    out_path = Path(outdir)
    if out_path.is_symlink() or not out_path.is_dir():
        raise ValueError("输出目录无效。")
    out_path = out_path.resolve(strict=True)

    src_file = _check_input_file(source, "主多光谱影像")

    with TemporaryDirectory(prefix="tj_fusion_") as temp:
        root = Path(temp)
        src_dir = root / "src"
        src_dir.mkdir()
        dst_dir = root / "out"
        dst_dir.mkdir()

        if name == AUTO_MATCH:
            sec_file = _check_input_file(secondary, "高分辨率全色影像")
            staged_ms = engine._stage_ascii_raster(src_file, src_dir, "scene_ms")
            staged_pan = engine._stage_ascii_raster(sec_file, src_dir, "scene_pan")
            staged_by_res = {
                staged_ms.resolve(): (src_file.name, "ms"),
                staged_pan.resolve(): (sec_file.name, "pan"),
            }
            opts = {
                "input_rasters": [
                    {"factory": "URLRaster", "url": staged_ms.as_posix()},
                    {"factory": "URLRaster", "url": staged_pan.as_posix()},
                ]
            }
            proc = _invoke_envi(AUTO_MATCH, opts, root)
            if proc.returncode:
                raise ValueError(_err_snippet(proc, root) or "自动匹配失败。")
            out_params = _parse_output_params(proc.stdout)
            mss_refs = out_params.get("output_mss_rasters") or []
            pan_refs = out_params.get("output_pan_rasters") or []
            if not mss_refs or not pan_refs:
                raise ValueError("自动匹配未返回完整的多光谱/全色影像引用。")

            matched: list[dict[str, Any]] = []
            for group_label, refs in (("mss", mss_refs), ("pan", pan_refs)):
                for ref in refs:
                    if not isinstance(ref, dict) or ref.get("factory") != "URLRaster" or not isinstance(ref.get("url"), str):
                        raise ValueError("自动匹配返回了无效的栅格引用。")
                    resolved = Path(ref["url"]).resolve()
                    if not resolved.is_file() or not resolved.is_relative_to(src_dir.resolve()):
                        raise ValueError("自动匹配返回了超出隔离目录的引用。")
                    orig_name, _ = staged_by_res.get(resolved, (resolved.name, group_label))
                    with rio.open(resolved) as ds:
                        ds.read(1, window=((0, 1), (0, 1)))
                        matched.append({
                            "role": group_label,
                            "name": orig_name,
                            "width": ds.width,
                            "height": ds.height,
                            "bands": ds.count,
                        })
            return {
                "task": name,
                "mode": "envi_report",
                "summary": f"原版自动匹配完成：识别 MSS {len(mss_refs)} 景、PAN {len(pan_refs)} 景，仅校验返回引用，不生成新栅格。",
                "matched": matched,
                "files": [],
            }

        if name == PAN_BATCH:
            sec_file = _check_input_file(secondary, "高分辨率全色影像")
            method = clean_params.get("method", "NNDiffuse Pan Sharpening")
            if method not in _ALLOWED_METHODS:
                raise ValueError("不支持的融合方法。")
            postfix = _validate_postfix(clean_params.get("output_postfix"), "_sharpening.dat")
            staged_ms = engine._stage_ascii_raster(src_file, src_dir, "scene_ms")
            staged_pan = engine._stage_ascii_raster(sec_file, src_dir, "scene_pan")
            inputs = set(src_dir.iterdir())
            opts = {
                "input_low_rasters": [{"factory": "URLRaster", "url": staged_ms.as_posix()}],
                "input_high_rasters": [{"factory": "URLRaster", "url": staged_pan.as_posix()}],
                "method": method,
                "output_postfix": postfix,
                "display_result": False,
                "output_dir": dst_dir.as_posix(),
            }
            proc = _invoke_envi(PAN_BATCH, opts, root)
            substituted_with: str | None = None
            original_error: str | None = None
            if proc.returncode:
                original_error = _err_snippet(proc, root)
                single_task = _SINGLE_TASK_FOR_METHOD[method]
                out_dat = dst_dir / ("fused" + (Path(postfix).suffix or ".dat"))
                single_opts = {
                    "INPUT_LOW_RESOLUTION_RASTER": {"factory": "URLRaster", "url": staged_ms.as_posix()},
                    "INPUT_HIGH_RESOLUTION_RASTER": {"factory": "URLRaster", "url": staged_pan.as_posix()},
                    "OUTPUT_RASTER_URI": out_dat.as_posix(),
                }
                proc2 = _invoke_envi(single_task, single_opts, root)
                if proc2.returncode:
                    raise ValueError(_err_snippet(proc2, root) or original_error or "融合处理失败。")
                proc = proc2
                substituted_with = single_task

            files, shapes = _collect_outputs(dst_dir, inputs, out_path)
            if not shapes:
                raise ValueError("融合处理未生成可读取的输出栅格。")
            out: dict[str, Any] = {
                "task": name,
                "mode": "envi_report",
                "summary": (
                    f"替代实现：原版批处理不可用，已改用原版 {substituted_with} 完成单景融合（{shapes[0][0]}×{shapes[0][1]}×{shapes[0][2]}）。"
                    if substituted_with
                    else f"原版批处理融合完成（{shapes[0][0]}×{shapes[0][1]}×{shapes[0][2]}）。"
                ),
                "dimensions": shapes,
                "files": files,
            }
            if substituted_with:
                out["substituted_with"] = substituted_with
                out["original_task_error"] = original_error
            return out

        # name == LANDSAT_NN
        postfix = _validate_postfix(clean_params.get("output_postfix"), "_nndiffuse.dat")
        has_mtl = vector is not None and Path(vector).name.lower().endswith("_mtl.txt")
        if has_mtl:
            mtl_file = _check_input_file(vector, "Landsat MTL 元数据文件")
            for f in mtl_file.parent.iterdir():
                if f.is_file() and not f.is_symlink() and f.suffix.lower() in _LANDSAT_COMPANION_EXTS:
                    shutil.copyfile(f, src_dir / f.name)
            inputs = set(src_dir.iterdir())
            opts = {
                "input_files": [(src_dir / mtl_file.name).as_posix()],
                "output_postfix": postfix,
                "display_result": False,
                "output_dir": dst_dir.as_posix(),
            }
            proc = _invoke_envi(LANDSAT_NN, opts, root)
            if proc.returncode:
                raise ValueError(_err_snippet(proc, root) or "Landsat MTL NNDiffuse 批处理失败。")
            files, shapes = _collect_outputs(dst_dir, inputs, out_path)
            if not shapes:
                raise ValueError("Landsat MTL 批处理未生成可读取的输出栅格。")
            return {
                "task": name,
                "mode": "envi_report",
                "summary": f"原版 Landsat MTL NNDiffuse 批处理完成（{shapes[0][0]}×{shapes[0][1]}×{shapes[0][2]}）。",
                "dimensions": shapes,
                "files": files,
            }

        # Alternative direct MS + PAN mode using native NNDiffusePanSharpening
        sec_file = _check_input_file(secondary, "高分辨率全色影像（直接替代模式）")
        staged_ms = engine._stage_ascii_raster(src_file, src_dir, "scene_ms")
        staged_pan = engine._stage_ascii_raster(sec_file, src_dir, "scene_pan")
        inputs = set(src_dir.iterdir())
        out_dat = dst_dir / ("landsat_nn_alt" + (Path(postfix).suffix or ".dat"))
        single_opts = {
            "INPUT_LOW_RESOLUTION_RASTER": {"factory": "URLRaster", "url": staged_ms.as_posix()},
            "INPUT_HIGH_RESOLUTION_RASTER": {"factory": "URLRaster", "url": staged_pan.as_posix()},
            "OUTPUT_RASTER_URI": out_dat.as_posix(),
        }
        proc = _invoke_envi("NNDiffusePanSharpening", single_opts, root)
        if proc.returncode:
            raise ValueError(_err_snippet(proc, root) or "NNDiffusePanSharpening 替代运行失败。")
        files, shapes = _collect_outputs(dst_dir, inputs, out_path)
        if not shapes:
            raise ValueError("NNDiffusePanSharpening 未生成可读取的输出栅格。")
        return {
            "task": name,
            "mode": "envi_report",
            "summary": (
                f"替代实现：未提供 Landsat *_MTL.txt 产品包，已使用用户直接提供的多光谱+全色影像调用原版 "
                f"NNDiffusePanSharpening 完成融合（{shapes[0][0]}×{shapes[0][1]}×{shapes[0][2]}）。"
            ),
            "dimensions": shapes,
            "files": files,
            "substituted_with": "NNDiffusePanSharpening",
            "original_task_error": "NNDiffuseBatchforLandsatDuBatch 需要完整 Landsat *_MTL.txt 产品包；已提供多光谱+全色直连替代。",
        }
