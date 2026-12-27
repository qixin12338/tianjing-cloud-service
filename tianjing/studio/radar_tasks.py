"""RadarBackscatter ENVI task adapter with explicit amplitude/power sigma0 dB fallback."""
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

import numpy as np
import rasterio

import engine

TASK_NAME = "RadarBackscatter"


def catalog() -> list[dict[str, Any]]:
    return [
        {
            "name": TASK_NAME,
            "display": "ALOS 雷达后向散射 - Radar Backscatter",
            "category": "雷达",
            "description": (
                "优先调用本机 ENVI 原版 RadarBackscatter（ALOS-1/2 PALSAR Level-1.5/2.5/3.1）；"
                "当数据缺少原版 ALOS 元数据时，可按用户明确指定的振幅/功率模式与定标因子（dB）计算 sigma0 后向散射。"
            ),
            "mode": "envi_report",
            "enabled": True,
            "schema": [
                {
                    "name": "engine_mode",
                    "label": "计算方式",
                    "type": "select",
                    "choices": ["auto", "envi", "fallback"],
                    "default": "auto",
                    "required": False,
                },
                {
                    "name": "value_mode",
                    "label": "像元物理量（备用 sigma0）",
                    "type": "select",
                    "choices": ["amplitude", "power"],
                    "default": "amplitude",
                    "required": False,
                },
                {
                    "name": "calibration_factor",
                    "label": "定标因子 CF（dB，备用 sigma0）",
                    "type": "number",
                    "default": None,
                    "required": False,
                },
            ],
        }
    ]


def _reject_path_params(params: dict[str, Any]) -> None:
    for k, v in params.items():
        if isinstance(v, str) and ("://" in v or ":\\" in v or ":/" in v or ".." in v or re.search(r"[\x00-\x1f;|`]", v)):
            raise ValueError(f"参数 {k} 包含非法路径或控制字符")


def _run_envi_native(source: Path, out_dir: Path) -> dict[str, Any]:
    if not engine.ENGINE.is_file():
        raise ValueError("未找到本机正版 ENVI taskengine.exe")
    with TemporaryDirectory(prefix="tj_radar_") as tmp:
        scratch = Path(tmp)
        local_src = scratch / source.name
        shutil.copy2(source, local_src)
        if source.suffix.lower() in (".dat", ".img", ".bil", ".bip", ".bsq", ""):
            for hdr in (source.with_suffix(".hdr"), Path(str(source) + ".hdr")):
                if hdr.is_file() and not hdr.is_symlink():
                    shutil.copy2(hdr, scratch / hdr.name)
                    break
        dest = scratch / "radar_backscatter_out.dat"
        payload = json.dumps({
            "taskName": TASK_NAME,
            "inputParameters": {
                "INPUT_RASTER": {"url": local_src.as_posix(), "factory": "URLRaster"},
                "OUTPUT_RASTER_URI": dest.as_posix(),
            },
        }).encode("utf-8")
        env = dict(os.environ, TEMP=str(scratch), TMP=str(scratch), IDL_TMPDIR=str(scratch))
        proc = subprocess.run(
            [str(engine.ENGINE), "ENVI"],
            cwd=scratch,
            env=env,
            input=payload,
            capture_output=True,
            timeout=180,
            creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0),
        )
        if proc.returncode != 0 or not dest.is_file():
            err = (proc.stderr + b" " + proc.stdout).decode("utf-8", errors="replace").strip()
            if "licens" in err.lower():
                raise ValueError("ENVI 雷达模块许可不可用")
            raise ValueError(f"ENVI 原版 RadarBackscatter 未生成成果: {err[:280]}")

        out_files: list[Path] = []
        for p in sorted(scratch.iterdir()):
            if p.is_file() and p.name.startswith("radar_backscatter_out"):
                dst = out_dir / p.name
                shutil.copy2(p, dst)
                out_files.append(dst)
        return {
            "task": TASK_NAME,
            "engine": "envi_native",
            "summary": f"ENVI 原版 RadarBackscatter 完成，输出 {len(out_files)} 个文件",
            "files": out_files,
        }


def _run_sigma0_fallback(source: Path, out_dir: Path, value_mode: str, cf: float) -> dict[str, Any]:
    if value_mode not in ("amplitude", "power"):
        raise ValueError("value_mode 仅支持 amplitude 或 power")
    if isinstance(cf, bool) or not math.isfinite(float(cf)):
        raise ValueError("calibration_factor 必须为有限数值（dB）")
    cf_f = float(cf)
    coeff = 20.0 if value_mode == "amplitude" else 10.0

    out_tif = out_dir / "radar_backscatter_sigma0_db.tif"
    with rasterio.open(source) as ds:
        if any(t.startswith("complex") for t in ds.dtypes):
            raise ValueError("请提供实数振幅或功率，不能直接输入复数数据")
        prof = dict(driver="GTiff", width=ds.width, height=ds.height, count=ds.count,
                    crs=ds.crs, transform=ds.transform, dtype="float32", nodata=np.nan,
                    compress="deflate", tiled=True, blockxsize=512, blockysize=512, BIGTIFF="IF_SAFER")
        n, total, lo, hi = 0, 0., math.inf, -math.inf
        with rasterio.open(out_tif, "w", **prof) as dst:
            for i in ds.indexes:
                dst.set_band_description(i, f"sigma0_dB_{value_mode}")
                for _, win in dst.block_windows(i):
                    a = ds.read(i, window=win, masked=True, out_dtype="float64").filled(np.nan)
                    valid = np.isfinite(a) & (a > 0)
                    result = np.full(a.shape, np.nan, dtype=np.float32)
                    vals = (coeff*np.log10(a[valid])+cf_f).astype(np.float32)
                    if vals.size:
                        n += vals.size
                        total += float(vals.sum(dtype=np.float64))
                        lo, hi = min(lo,float(vals.min())), max(hi,float(vals.max()))
                        result[valid] = vals
                    dst.write(result,i,window=win)
        if not n:
            raise ValueError("无有效的正值振幅或功率像元")
        stats = dict(value_mode=value_mode,calibration_factor_db=cf_f,valid_pixels=n,
                     masked_pixels=ds.count*ds.width*ds.height-n, crs=str(ds.crs) if ds.crs else None,
                     min_db=round(lo,4),max_db=round(hi,4),mean_db=round(total/n,4))

    return {
        "task": TASK_NAME,
        "engine": "fallback_sigma0_db",
        "summary": (
            f"已按备用公式计算 sigma0（{value_mode}，{int(coeff)}*log10(DN)+({cf_f}) dB），"
            f"有效像元 {stats['valid_pixels']}，掩膜像元 {stats['masked_pixels']}"
        ),
        "stats": stats,
        "files": [out_tif],
    }


def execute(
    name: str,
    source: Path,
    outdir: Path,
    params: dict[str, Any] | None = None,
    secondary: Path | None = None,
    vector: Path | None = None,
) -> dict[str, Any]:
    if name != TASK_NAME:
        raise ValueError(f"不支持的任务: {name}")
    params = dict(params or {})
    _reject_path_params(params)

    src = Path(source)
    if src.is_symlink() or not src.is_file():
        raise ValueError("输入雷达栅格文件无效")
    out_dir = Path(outdir)
    out_dir.mkdir(parents=True, exist_ok=True)

    engine_mode = str(params.get("engine_mode") or "auto").lower()
    if engine_mode not in ("auto", "envi", "fallback"):
        raise ValueError("engine_mode 仅支持 auto / envi / fallback")

    value_mode = str(params.get("value_mode") or "amplitude").lower()
    has_cf = "calibration_factor" in params and params["calibration_factor"] is not None
    cf = float(params["calibration_factor"]) if has_cf else None

    if engine_mode == "fallback" and not has_cf:
        raise ValueError("请按产品说明填写定标因子（dB），并核对输入为振幅或功率。")
    if engine_mode == "fallback":
        return _run_sigma0_fallback(src, out_dir, value_mode, cf)

    if engine_mode == "envi":
        return _run_envi_native(src, out_dir)

    # auto: try native ENVI first; if unsupported non-ALOS data, fall back to explicit sigma0
    try:
        return _run_envi_native(src, out_dir)
    except ValueError as exc:
        if has_cf:
            res = _run_sigma0_fallback(src, out_dir, value_mode, cf)
            res["native_error"] = str(exc)
            return res
        raise
