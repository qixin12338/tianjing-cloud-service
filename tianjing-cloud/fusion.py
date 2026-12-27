"""Cloud-native, ENVI-free batch implementations for RF classification, pan-sharpening, and Landsat NNDiffuse."""
from __future__ import annotations

import csv
import json
import math
from pathlib import Path
import re
from typing import Any

import numpy as np
import rasterio as rio
from rasterio.enums import Resampling
from rasterio.warp import reproject

TOOLS: dict[str, dict[str, Any]] = {
    "RandomForestClassifyRasterBatch": {
        "title": "随机森林批量分类（云端开源版）",
        "description": (
            "使用 scikit-learn RandomForestClassifier 进行多景栅格分类。"
            "先选训练样本 CSV 或单波段标签栅格，再选待分类影像，严禁反序列化外部模型文件（如 .rfc/.pkl/.joblib）。"
        ),
        "defaults": {
            "n_estimators": 100,
            "max_depth": 0,
            "random_state": 42,
            "label_column": "class",
            "x_column": "x",
            "y_column": "y",
            "nodata": 0,
        },
        "min_files": 2,
        "max_files": 20,
    },
    "PanSharpening4ServerDuBatch": {
        "title": "全色锐化批量融合（云端开源版）",
        "description": (
            "对低分辨率多光谱（MS）与高分辨率全色（PAN）影像执行批处理融合。"
            "支持开源邻域扩散融合（nndiffuse）、Brovey 与 Gram-Schmidt 近似算法（与 ENVI 商业闭源核存在数值差异）。"
        ),
        "defaults": {
            "method": "nndiffuse",
            "spatial_sigma": 2.5,
            "intensity_sigma": 0.15,
            "k_neighbors": 4,
        },
        "min_files": 2,
        "max_files": 20,
    },
    "NNDiffuseBatchforLandsatDuBatch": {
        "title": "Landsat 邻域扩散融合批处理（云端开源版）",
        "description": (
            "解析 Landsat *_MTL.txt 元数据并匹配同景多光谱与全色波段（或直接传入 MS+PAN），"
            "运行开源邻域扩散（NNDiffuse）融合。明确标注与 ENVI 原版在定标与核权重实现上的算法差异。"
        ),
        "defaults": {
            "spatial_sigma": 2.5,
            "intensity_sigma": 0.15,
            "k_neighbors": 4,
            "use_mtl_radiance": True,
        },
        "min_files": 2,
        "max_files": 30,
    },
}

_FORBIDDEN_MODEL_EXTS = {".pkl", ".pickle", ".joblib", ".rfc", ".sav", ".pt", ".pth", ".onnx", ".h5"}
_RASTER_EXTS = {".tif", ".tiff", ".img", ".dat", ".jp2"}
_COL_NAME_RE = re.compile(r"^[\w\u4e00-\u9fff-]{1,64}$")
_CHUNK_ROWS = 512
_MAX_TOTAL_PIXELS = 64_000_000  # 64 MP safety cap per output image


def _safe_stem(name: str) -> str:
    stem = Path(name).stem
    cleaned = re.sub(r"[^\w\u4e00-\u9fff-]+", "_", stem).strip("_")
    return cleaned[:64] or "scene"


def _check_safe_string_param(value: Any, label: str) -> str:
    if not isinstance(value, str):
        raise ValueError(f"参数 {label} 必须为字符串。")
    s = value.strip()
    if not s or ".." in s or "/" in s or "\\" in s or "://" in s or any(ord(c) < 32 for c in s):
        raise ValueError(f"参数 {label} 禁止包含路径、URL 或控制字符。")
    if not _COL_NAME_RE.fullmatch(s):
        raise ValueError(f"参数 {label} 格式无效。")
    return s


def _check_int(value: Any, label: str, lo: int, hi: int) -> int:
    if isinstance(value, bool) or not isinstance(value, int):
        if isinstance(value, str) and re.fullmatch(r"[+-]?\d+", value.strip()):
            value = int(value.strip())
        else:
            raise ValueError(f"参数 {label} 必须为整数。")
    if not (lo <= value <= hi):
        raise ValueError(f"参数 {label} 超出允许范围 [{lo}, {hi}]。")
    return value


def _check_float(value: Any, label: str, lo: float, hi: float) -> float:
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        try:
            value = float(str(value).strip())
        except Exception as exc:
            raise ValueError(f"参数 {label} 必须为有限数值。") from exc
    val = float(value)
    if not math.isfinite(val) or not (lo <= val <= hi):
        raise ValueError(f"参数 {label} 超出允许范围 [{lo}, {hi}]。")
    return val


def _check_bool(value: Any, label: str) -> bool:
    if isinstance(value, bool):
        return value
    if isinstance(value, int) and value in (0, 1):
        return bool(value)
    if isinstance(value, str) and value.strip().lower() in ("true", "false", "1", "0"):
        return value.strip().lower() in ("true", "1")
    raise ValueError(f"参数 {label} 必须为布尔值。")


def _validate_inputs_and_outdir(tool: str, inputs: list[Path], outdir: Path, params: dict[str, Any]) -> tuple[list[Path], Path, dict[str, Any]]:
    if tool not in TOOLS:
        raise ValueError(f"不支持的工具：{tool}")
    spec = TOOLS[tool]
    if not isinstance(params, dict):
        raise ValueError("参数 params 必须为字典对象。")
    extra = set(params.keys()) - set(spec["defaults"].keys())
    if extra:
        raise ValueError(f"包含不支持的参数：{', '.join(sorted(extra))}")
    merged = dict(spec["defaults"])
    merged.update(params)

    if not isinstance(inputs, list) or not (spec["min_files"] <= len(inputs) <= spec["max_files"]):
        raise ValueError(f"输入文件数量须在 {spec['min_files']} 至 {spec['max_files']} 之间。")

    norm_inputs: list[Path] = []
    seen_names: set[str] = set()
    for raw in inputs:
        p = Path(raw)
        if p.is_symlink() or not p.is_file():
            raise ValueError(f"输入文件不存在或为非法符号链接：{p.name}")
        if p.suffix.lower() in _FORBIDDEN_MODEL_EXTS:
            raise ValueError(f"出于安全策略，禁止导入或反序列化外部模型文件：{p.name}")
        if p.name in seen_names:
            raise ValueError(f"存在重复输入文件名：{p.name}")
        seen_names.add(p.name)
        norm_inputs.append(p.resolve(strict=True))

    out = Path(outdir)
    if out.is_symlink() or not out.is_dir():
        raise ValueError("输出目录无效。")
    out_resolved = out.resolve(strict=True)
    return norm_inputs, out_resolved, merged


def _ensure_safe_outputs(paths: list[Path], out_resolved: Path) -> list[Path]:
    checked: list[Path] = []
    for p in paths:
        if p.is_symlink() or not p.is_file():
            raise ValueError("输出产物缺失或为非法符号链接。")
        res = p.resolve(strict=True)
        if not res.is_relative_to(out_resolved):
            raise ValueError("输出产物超出允许的输出目录。")
        checked.append(res)
    return checked


# ---------------------------------------------------------------------------
# 1) RandomForestClassifyRasterBatch (scikit-learn, no model deserialization)
# ---------------------------------------------------------------------------

def _load_training_from_csv(
    csv_path: Path,
    ref_raster: Path,
    label_col: str,
    x_col: str,
    y_col: str,
) -> tuple[np.ndarray, np.ndarray]:
    with csv_path.open("r", encoding="utf-8-sig", newline="") as fh:
        reader = csv.DictReader(fh)
        headers = [h.strip() for h in (reader.fieldnames or []) if h]
        if label_col not in headers:
            raise ValueError(f"训练 CSV 缺少标签列：{label_col}")
        rows = list(reader)
    if len(rows) < 4:
        raise ValueError("训练 CSV 样本数不足（至少需要 4 行）。")

    with rio.open(ref_raster) as ds:
        nbands = ds.count
        feature_cols = [h for h in headers if h not in {label_col, x_col, y_col}]
        if x_col in headers and y_col in headers:
            coords: list[tuple[float, float]] = []
            labels: list[int] = []
            for r in rows:
                try:
                    x = float(r[x_col])
                    y = float(r[y_col])
                    lbl = int(float(r[label_col]))
                except (TypeError, ValueError) as exc:
                    raise ValueError("训练 CSV 坐标或标签数值格式无效。") from exc
                if not (math.isfinite(x) and math.isfinite(y)):
                    raise ValueError("训练 CSV 坐标包含非有限数值。")
                coords.append((x, y))
                labels.append(lbl)
            sampled = np.asarray(list(ds.sample(coords)), dtype=np.float64)
            y_arr = np.asarray(labels, dtype=np.int32)
            valid = np.all(np.isfinite(sampled), axis=1)
            if ds.nodata is not None:
                valid &= ~np.all(sampled == ds.nodata, axis=1)
            X, y_out = sampled[valid], y_arr[valid]
        elif len(feature_cols) == nbands:
            feats: list[list[float]] = []
            labels = []
            for r in rows:
                try:
                    feats.append([float(r[c]) for c in feature_cols])
                    labels.append(int(float(r[label_col])))
                except (TypeError, ValueError) as exc:
                    raise ValueError("训练 CSV 特征或标签数值格式无效。") from exc
            X = np.asarray(feats, dtype=np.float64)
            y_out = np.asarray(labels, dtype=np.int32)
            valid = np.all(np.isfinite(X), axis=1)
            X, y_out = X[valid], y_out[valid]
        else:
            raise ValueError(
                f"训练 CSV 需提供坐标列（{x_col},{y_col}）或与影像波段数一致的 {nbands} 个特征列。"
            )

    if len(y_out) < 4 or len(np.unique(y_out)) < 2:
        raise ValueError("有效训练样本不足或类别数少于 2 类。")
    return X, y_out


def _load_training_from_label_raster(label_path: Path, ref_raster: Path, nodata: int) -> tuple[np.ndarray, np.ndarray]:
    with rio.open(ref_raster) as src, rio.open(label_path) as lbl_ds:
        if src.width * src.height > _MAX_TOTAL_PIXELS:
            raise ValueError("参考影像尺寸过大，请先裁剪。")
        feats = src.read().astype(np.float64)
        lbl_raw = lbl_ds.read(1)
        if lbl_ds.shape != src.shape or (lbl_ds.crs and src.crs and lbl_ds.crs != src.crs) or lbl_ds.transform != src.transform:
            aligned = np.full(src.shape, nodata, dtype=lbl_raw.dtype)
            reproject(
                source=lbl_raw,
                destination=aligned,
                src_transform=lbl_ds.transform,
                src_crs=lbl_ds.crs or src.crs,
                dst_transform=src.transform,
                dst_crs=src.crs,
                resampling=Resampling.nearest,
            )
            lbl = aligned
        else:
            lbl = lbl_raw

        valid = (lbl != nodata) & np.all(np.isfinite(feats), axis=0)
        if lbl_ds.nodata is not None:
            valid &= lbl != lbl_ds.nodata
        if src.nodata is not None:
            valid &= ~np.all(feats == src.nodata, axis=0)

        ys, xs = np.where(valid)
        if ys.size < 4:
            raise ValueError("标签栅格与参考影像重叠区有效训练像元不足（至少 4 个）。")
        # Cap training samples to keep memory and runtime bounded
        if ys.size > 50_000:
            rng = np.random.default_rng(42)
            pick = rng.choice(ys.size, size=50_000, replace=False)
            ys, xs = ys[pick], xs[pick]
        X = feats[:, ys, xs].T
        y_out = lbl[ys, xs].astype(np.int32)
        if len(np.unique(y_out)) < 2:
            raise ValueError("有效训练标签类别数少于 2 类。")
        return X, y_out


def _run_rf_batch(inputs: list[Path], outdir: Path, params: dict[str, Any]) -> list[Path]:
    n_estimators = _check_int(params["n_estimators"], "n_estimators", 10, 500)
    max_depth_raw = _check_int(params["max_depth"], "max_depth", 0, 64)
    max_depth = None if max_depth_raw == 0 else max_depth_raw
    random_state = _check_int(params["random_state"], "random_state", 0, 2_147_483_647)
    label_col = _check_safe_string_param(params["label_column"], "label_column")
    x_col = _check_safe_string_param(params["x_column"], "x_column")
    y_col = _check_safe_string_param(params["y_column"], "y_column")
    nodata = _check_int(params["nodata"], "nodata", 0, 65535)

    try:
        from sklearn.ensemble import RandomForestClassifier
    except ImportError as exc:
        raise ValueError("当前云端环境尚未安装 scikit-learn，暂无法执行随机森林分类。") from exc

    csv_files = [p for p in inputs if p.suffix.lower() == ".csv"]
    rasters = [p for p in inputs if p.suffix.lower() in _RASTER_EXTS]
    if not rasters:
        raise ValueError("至少需要 1 景待分类栅格影像。")

    if csv_files:
        if len(csv_files) != 1:
            raise ValueError("最多提供 1 份训练样本 CSV。")
        target_rasters = rasters
        X_train, y_train = _load_training_from_csv(csv_files[0], target_rasters[0], label_col, x_col, y_col)
        training_source = f"csv:{csv_files[0].name}"
    else:
        single_band: list[Path] = []
        multi_band: list[Path] = []
        for p in rasters:
            with rio.open(p) as ds:
                if ds.count == 1:
                    single_band.append(p)
                else:
                    multi_band.append(p)
        if not single_band or not multi_band:
            raise ValueError("未提供训练 CSV 时，需至少包含 1 景单波段标签栅格与 1 景多波段待分类影像。")
        label_raster = single_band[0]
        target_rasters = multi_band
        X_train, y_train = _load_training_from_label_raster(label_raster, target_rasters[0], nodata)
        training_source = f"label_raster:{label_raster.name}"

    expected_bands = X_train.shape[1]
    clf = RandomForestClassifier(
        n_estimators=n_estimators,
        max_depth=max_depth,
        random_state=random_state,
        n_jobs=1,
    )
    clf.fit(X_train, y_train)
    train_acc = float(clf.score(X_train, y_train))
    classes = [int(c) for c in clf.classes_.tolist()]

    outputs: list[Path] = []
    report_items: list[dict[str, Any]] = []
    for ras_path in target_rasters:
        with rio.open(ras_path) as src:
            if src.count != expected_bands:
                raise ValueError(f"影像 {ras_path.name} 波段数 {src.count} 与训练特征数 {expected_bands} 不一致。")
            if src.width * src.height > _MAX_TOTAL_PIXELS:
                raise ValueError(f"影像 {ras_path.name} 尺寸超出 64 MP 安全上限。")
            out_file = outdir / f"{_safe_stem(ras_path.name)}_rf.tif"
            profile = {
                "driver": "GTiff",
                "width": src.width,
                "height": src.height,
                "count": 1,
                "dtype": "uint16",
                "crs": src.crs,
                "transform": src.transform,
                "nodata": nodata,
                "tiled": True,
                "compress": "deflate",
            }
            counts: dict[str, int] = {}
            with rio.open(out_file, "w", **profile) as dst:
                for row_off in range(0, src.height, _CHUNK_ROWS):
                    win_h = min(_CHUNK_ROWS, src.height - row_off)
                    win = rio.windows.Window(0, row_off, src.width, win_h)
                    block = src.read(window=win).astype(np.float64)
                    valid = np.all(np.isfinite(block), axis=0)
                    if src.nodata is not None:
                        valid &= ~np.all(block == src.nodata, axis=0)
                    pred_grid = np.full((win_h, src.width), nodata, dtype=np.uint16)
                    if valid.any():
                        feats_flat = block[:, valid].T
                        preds = clf.predict(feats_flat).astype(np.uint16)
                        pred_grid[valid] = preds
                        uniq, cnts = np.unique(preds, return_counts=True)
                        for u, c in zip(uniq.tolist(), cnts.tolist()):
                            key = str(u)
                            counts[key] = counts.get(key, 0) + int(c)
                    dst.write(pred_grid, 1, window=win)
            outputs.append(out_file)
            report_items.append({
                "input": ras_path.name,
                "output": out_file.name,
                "width": src.width,
                "height": src.height,
                "class_pixel_counts": counts,
            })

    summary_path = outdir / "rf_summary.json"
    summary_path.write_text(
        json.dumps({
            "tool": "RandomForestClassifyRasterBatch",
            "engine": "scikit-learn RandomForestClassifier (no model deserialization)",
            "training_source": training_source,
            "n_samples": int(len(y_train)),
            "n_features": int(expected_bands),
            "classes": classes,
            "train_accuracy": round(train_acc, 4),
            "n_estimators": n_estimators,
            "max_depth": max_depth,
            "results": report_items,
            "note": "开源 sklearn 实现，不读取或反序列化 ENVI .rfc / pickle / joblib 模型文件。",
        }, ensure_ascii=False, indent=2),
        encoding="utf-8",
    )
    outputs.append(summary_path)
    return outputs


# ---------------------------------------------------------------------------
# 2) PanSharpening4ServerDuBatch (open-source NNDiffuse / Brovey / Gram-Schmidt)
# ---------------------------------------------------------------------------

def _nndiffuse_fuse(
    ms_up: np.ndarray,
    pan: np.ndarray,
    valid: np.ndarray,
    spatial_sigma: float,
    intensity_sigma: float,
) -> np.ndarray:
    """Open-source Nearest-Neighbor Diffusion (NNDiffuse) style pan-sharpening."""
    # ms_up: (C, H, W) float64, pan: (H, W) float64
    c, h, w = ms_up.shape
    pan_safe = np.where(valid, pan, 0.0)
    pan_mean = float(np.mean(pan_safe[valid])) if valid.any() else 1.0
    pan_std = float(np.std(pan_safe[valid])) if valid.any() else 1.0
    scale = max(pan_std, 1e-6)
    sigma_i = max(intensity_sigma * scale, 1e-6)
    w_spatial = math.exp(-1.0 / (2.0 * max(spatial_sigma, 0.25) ** 2))

    # Build 4-neighbor diffused spectrum and intensity weights from PAN
    num = np.zeros_like(ms_up, dtype=np.float64)
    den = np.zeros((h, w), dtype=np.float64)

    # Center weight
    c_wt = np.where(valid, 1.0, 0.0)
    num += ms_up * c_wt[None, :, :]
    den += c_wt

    shifts = ((-1, 0), (1, 0), (0, -1), (0, 1))
    for dy, dx in shifts:
        p_shift = np.roll(np.roll(pan_safe, dy, axis=0), dx, axis=1)
        m_shift = np.roll(np.roll(ms_up, dy, axis=0), dx, axis=1)
        v_shift = np.roll(np.roll(valid, dy, axis=0), dx, axis=1)
        if dy == -1:
            v_shift[-1, :] = False
        elif dy == 1:
            v_shift[0, :] = False
        if dx == -1:
            v_shift[:, -1] = False
        elif dx == 1:
            v_shift[:, 0] = False
        diff = (pan_safe - p_shift) / sigma_i
        wt = np.where(valid & v_shift, w_spatial * np.exp(-0.5 * np.minimum(diff * diff, 40.0)), 0.0)
        num += m_shift * wt[None, :, :]
        den += wt

    diffused = np.where(den[None, :, :] > 0, num / np.maximum(den[None, :, :], 1e-9), ms_up)

    # Modulate diffused spectral distribution by high-res PAN brightness ratio
    ms_intensity = np.mean(diffused, axis=0)
    ms_mean_val = float(np.mean(ms_intensity[valid])) if valid.any() else 1.0
    # Radiometrically align PAN mean/std to MS intensity mean/std for stability
    pan_aligned = ((pan_safe - pan_mean) / scale) * max(float(np.std(ms_intensity[valid])) if valid.any() else 1.0, 1e-6) + ms_mean_val
    ratio = pan_aligned / np.maximum(ms_intensity, 1e-6)
    ratio = np.clip(ratio, 0.25, 4.0)
    fused = diffused * ratio[None, :, :]
    fused[:, ~valid] = np.nan
    return fused.astype(np.float32)


def _brovey_fuse(ms_up: np.ndarray, pan: np.ndarray, valid: np.ndarray) -> np.ndarray:
    ms_sum = np.mean(ms_up, axis=0)
    pan_mean = float(np.mean(pan[valid])) if valid.any() else 1.0
    ms_mean = float(np.mean(ms_sum[valid])) if valid.any() else 1.0
    pan_scaled = pan * (ms_mean / max(pan_mean, 1e-6))
    ratio = pan_scaled / np.maximum(ms_sum, 1e-6)
    fused = ms_up * np.clip(ratio, 0.25, 4.0)[None, :, :]
    fused[:, ~valid] = np.nan
    return fused.astype(np.float32)


def _gram_schmidt_fuse(ms_up: np.ndarray, pan: np.ndarray, valid: np.ndarray) -> np.ndarray:
    c, h, w = ms_up.shape
    sim_pan = np.mean(ms_up, axis=0)
    v_sim = sim_pan[valid]
    v_pan = pan[valid]
    sim_mean = float(np.mean(v_sim)) if v_sim.size else 0.0
    sim_std = max(float(np.std(v_sim)) if v_sim.size else 1.0, 1e-6)
    pan_mean = float(np.mean(v_pan)) if v_pan.size else 0.0
    pan_std = max(float(np.std(v_pan)) if v_pan.size else 1.0, 1e-6)

    pan_matched = ((pan - pan_mean) / pan_std) * sim_std + sim_mean
    sim_centered = sim_pan - sim_mean
    denom = max(float(np.dot(sim_centered[valid], sim_centered[valid])) if valid.any() else 1.0, 1e-6)

    fused = np.empty((c, h, w), dtype=np.float32)
    delta = pan_matched - sim_pan
    for i in range(c):
        b = ms_up[i]
        b_mean = float(np.mean(b[valid])) if valid.any() else 0.0
        cov = float(np.dot((b[valid] - b_mean), sim_centered[valid])) if valid.any() else 0.0
        gain = cov / denom
        out_b = b + gain * delta
        out_b[~valid] = np.nan
        fused[i] = out_b.astype(np.float32)
    return fused


def _fuse_pair(
    ms_path: Path,
    pan_path: Path,
    out_file: Path,
    method: str,
    spatial_sigma: float,
    intensity_sigma: float,
) -> dict[str, Any]:
    with rio.open(ms_path) as ms_ds, rio.open(pan_path) as pan_ds:
        if pan_ds.width * pan_ds.height > _MAX_TOTAL_PIXELS:
            raise ValueError(f"全色影像 {pan_path.name} 尺寸超出 64 MP 安全上限。")
        h, w = pan_ds.height, pan_ds.width
        c = ms_ds.count
        pan_arr = pan_ds.read(1).astype(np.float64)
        valid = np.isfinite(pan_arr)
        if pan_ds.nodata is not None:
            valid &= pan_arr != pan_ds.nodata

        ms_up = np.zeros((c, h, w), dtype=np.float64)
        for i in range(1, c + 1):
            src_band = ms_ds.read(i).astype(np.float64)
            reproject(
                source=src_band,
                destination=ms_up[i - 1],
                src_transform=ms_ds.transform,
                src_crs=ms_ds.crs or pan_ds.crs,
                src_nodata=ms_ds.nodata,
                dst_transform=pan_ds.transform,
                dst_crs=pan_ds.crs or ms_ds.crs,
                dst_nodata=np.nan,
                resampling=Resampling.bilinear,
            )
            valid &= np.isfinite(ms_up[i - 1])

        if not valid.any():
            raise ValueError(f"多光谱 {ms_path.name} 与全色 {pan_path.name} 无有效重叠像元。")

        if method == "nndiffuse":
            fused = _nndiffuse_fuse(ms_up, pan_arr, valid, spatial_sigma, intensity_sigma)
        elif method == "brovey":
            fused = _brovey_fuse(ms_up, pan_arr, valid)
        else:
            fused = _gram_schmidt_fuse(ms_up, pan_arr, valid)

        profile = {
            "driver": "GTiff",
            "width": w,
            "height": h,
            "count": c,
            "dtype": "float32",
            "crs": pan_ds.crs or ms_ds.crs,
            "transform": pan_ds.transform,
            "nodata": float("nan"),
            "tiled": True,
            "compress": "deflate",
        }
        with rio.open(out_file, "w", **profile) as dst:
            dst.write(fused)

        return {
            "ms": ms_path.name,
            "pan": pan_path.name,
            "output": out_file.name,
            "method": method,
            "width": w,
            "height": h,
            "bands": c,
        }


def _run_pansharp_batch(inputs: list[Path], outdir: Path, params: dict[str, Any]) -> list[Path]:
    method = str(params["method"]).strip().lower()
    if method not in {"nndiffuse", "brovey", "gram_schmidt"}:
        raise ValueError("不支持的融合方法，仅支持 nndiffuse / brovey / gram_schmidt。")
    spatial_sigma = _check_float(params["spatial_sigma"], "spatial_sigma", 0.25, 20.0)
    intensity_sigma = _check_float(params["intensity_sigma"], "intensity_sigma", 0.01, 5.0)
    _check_int(params["k_neighbors"], "k_neighbors", 1, 8)

    ms_list: list[Path] = []
    pan_list: list[Path] = []
    for p in inputs:
        if p.suffix.lower() not in _RASTER_EXTS:
            continue
        with rio.open(p) as ds:
            if ds.count == 1:
                pan_list.append(p)
            elif ds.count >= 3:
                ms_list.append(p)
    if not ms_list or not pan_list:
        raise ValueError("需至少提供 1 景多光谱影像（>=3 波段）和 1 景单波段全色影像。")
    if len(pan_list) == 1 and len(ms_list) > 1:
        pairs = [(ms, pan_list[0]) for ms in ms_list]
    elif len(pan_list) == len(ms_list):
        pairs = list(zip(ms_list, pan_list))
    else:
        raise ValueError("多光谱与全色影像数量不匹配（需 1:1 或 N:1）。")

    outputs: list[Path] = []
    items: list[dict[str, Any]] = []
    for ms, pan in pairs:
        out_file = outdir / f"{_safe_stem(ms.name)}_pansharp_{method}.tif"
        items.append(_fuse_pair(ms, pan, out_file, method, spatial_sigma, intensity_sigma))
        outputs.append(out_file)

    summary_path = outdir / "pansharp_summary.json"
    summary_path.write_text(
        json.dumps({
            "tool": "PanSharpening4ServerDuBatch",
            "method": method,
            "algorithm_note": (
                "开源 NumPy/Rasterio 实现，与 ENVI 商业闭源核心在边界处理、核权重与直方图匹配细节上存在数值差异。"
            ),
            "results": items,
        }, ensure_ascii=False, indent=2),
        encoding="utf-8",
    )
    outputs.append(summary_path)
    return outputs


# ---------------------------------------------------------------------------
# 3) NNDiffuseBatchforLandsatDuBatch (Landsat MTL + bands or direct MS+PAN)
# ---------------------------------------------------------------------------

def _parse_mtl(mtl_path: Path) -> dict[str, str]:
    kv: dict[str, str] = {}
    for line in mtl_path.read_text(encoding="utf-8", errors="replace").splitlines():
        if "=" not in line:
            continue
        k, v = line.split("=", 1)
        kv[k.strip().upper()] = v.strip().strip('"').strip("'")
    return kv


def _run_landsat_nndiffuse(inputs: list[Path], outdir: Path, params: dict[str, Any]) -> list[Path]:
    spatial_sigma = _check_float(params["spatial_sigma"], "spatial_sigma", 0.25, 20.0)
    intensity_sigma = _check_float(params["intensity_sigma"], "intensity_sigma", 0.01, 5.0)
    _check_int(params["k_neighbors"], "k_neighbors", 1, 8)
    use_radiance = _check_bool(params["use_mtl_radiance"], "use_mtl_radiance")

    by_name = {p.name: p for p in inputs}
    by_name_lower = {p.name.lower(): p for p in inputs}
    mtl_files = [p for p in inputs if p.name.lower().endswith("_mtl.txt")]

    outputs: list[Path] = []
    report_items: list[dict[str, Any]] = []

    if mtl_files:
        for mtl_path in mtl_files:
            kv = _parse_mtl(mtl_path)
            scene_id = kv.get("LANDSAT_SCENE_ID") or kv.get("LANDSAT_PRODUCT_ID") or _safe_stem(mtl_path.name)
            pan_name = kv.get("FILE_NAME_BAND_8", "")
            pan_path = by_name.get(pan_name) or by_name_lower.get(pan_name.lower())
            if pan_path is None:
                raise ValueError(f"MTL {mtl_path.name} 引用的全色波段（FILE_NAME_BAND_8={pan_name}）未在输入文件中提供。")

            ms_keys = [k for k in ("FILE_NAME_BAND_2", "FILE_NAME_BAND_3", "FILE_NAME_BAND_4", "FILE_NAME_BAND_5") if k in kv]
            if len(ms_keys) < 3:
                raise ValueError(f"MTL {mtl_path.name} 缺少足够的多光谱波段记录（至少需 B2/B3/B4/B5 中 3 个）。")

            ms_paths: list[tuple[str, Path]] = []
            for key in ms_keys:
                bnum = key.rsplit("_", 1)[-1]
                fname = kv[key]
                fp = by_name.get(fname) or by_name_lower.get(fname.lower())
                if fp is None:
                    raise ValueError(f"MTL {mtl_path.name} 引用的波段文件 {fname} 未在输入文件中提供。")
                ms_paths.append((bnum, fp))

            with rio.open(pan_path) as pan_ds:
                h, w = pan_ds.height, pan_ds.width
                if h * w > _MAX_TOTAL_PIXELS:
                    raise ValueError(f"全色波段 {pan_path.name} 尺寸超出 64 MP 安全上限。")
                pan_arr = pan_ds.read(1).astype(np.float64)
                if use_radiance and "RADIANCE_MULT_BAND_8" in kv and "RADIANCE_ADD_BAND_8" in kv:
                    pan_arr = pan_arr * float(kv["RADIANCE_MULT_BAND_8"]) + float(kv["RADIANCE_ADD_BAND_8"])
                valid = np.isfinite(pan_arr)
                if pan_ds.nodata is not None:
                    valid &= pan_arr != pan_ds.nodata

                ms_up = np.zeros((len(ms_paths), h, w), dtype=np.float64)
                for idx, (bnum, bp) in enumerate(ms_paths):
                    with rio.open(bp) as bds:
                        band_raw = bds.read(1).astype(np.float64)
                        if use_radiance and f"RADIANCE_MULT_BAND_{bnum}" in kv and f"RADIANCE_ADD_BAND_{bnum}" in kv:
                            band_raw = band_raw * float(kv[f"RADIANCE_MULT_BAND_{bnum}"]) + float(kv[f"RADIANCE_ADD_BAND_{bnum}"])
                        reproject(
                            source=band_raw,
                            destination=ms_up[idx],
                            src_transform=bds.transform,
                            src_crs=bds.crs or pan_ds.crs,
                            src_nodata=bds.nodata,
                            dst_transform=pan_ds.transform,
                            dst_crs=pan_ds.crs or bds.crs,
                            dst_nodata=np.nan,
                            resampling=Resampling.bilinear,
                        )
                        valid &= np.isfinite(ms_up[idx])

                if not valid.any():
                    raise ValueError(f"Landsat 场景 {scene_id} 无有效重叠像元。")

                fused = _nndiffuse_fuse(ms_up, pan_arr, valid, spatial_sigma, intensity_sigma)
                out_file = outdir / f"{_safe_stem(scene_id)}_nndiffuse.tif"
                profile = {
                    "driver": "GTiff",
                    "width": w,
                    "height": h,
                    "count": len(ms_paths),
                    "dtype": "float32",
                    "crs": pan_ds.crs,
                    "transform": pan_ds.transform,
                    "nodata": float("nan"),
                    "tiled": True,
                    "compress": "deflate",
                }
                with rio.open(out_file, "w", **profile) as dst:
                    dst.write(fused)
                outputs.append(out_file)
                report_items.append({
                    "mode": "mtl_landsat",
                    "mtl": mtl_path.name,
                    "scene_id": scene_id,
                    "bands": [b for b, _ in ms_paths],
                    "pan": pan_path.name,
                    "output": out_file.name,
                    "width": w,
                    "height": h,
                })
    else:
        # Direct MS + PAN fallback mode
        ms_list: list[Path] = []
        pan_list: list[Path] = []
        for p in inputs:
            if p.suffix.lower() not in _RASTER_EXTS:
                continue
            with rio.open(p) as ds:
                if ds.count == 1:
                    pan_list.append(p)
                elif ds.count >= 3:
                    ms_list.append(p)
        if not ms_list or not pan_list:
            raise ValueError("请提供 Landsat *_MTL.txt 及波段文件，或直接提供多光谱（>=3波段）与全色（1波段）影像。")
        pairs = [(ms, pan_list[0]) for ms in ms_list] if len(pan_list) == 1 else list(zip(ms_list, pan_list))
        for ms, pan in pairs:
            out_file = outdir / f"{_safe_stem(ms.name)}_nndiffuse.tif"
            info = _fuse_pair(ms, pan, out_file, "nndiffuse", spatial_sigma, intensity_sigma)
            info["mode"] = "direct_ms_pan"
            report_items.append(info)
            outputs.append(out_file)

    summary_path = outdir / "landsat_nndiffuse_summary.json"
    summary_path.write_text(
        json.dumps({
            "tool": "NNDiffuseBatchforLandsatDuBatch",
            "engine": "open-source NumPy/Rasterio NNDiffuse approximation",
            "algorithm_difference_note": (
                "本实现采用开源 4 邻域双边扩散与亮度比调节近似 ENVI NNDiffuse 算法；"
                "与 ENVI 商业闭源核在超像元自适应核、太阳角度辐射校正与边缘填充细节上存在数值差异。"
            ),
            "use_mtl_radiance": use_radiance,
            "results": report_items,
        }, ensure_ascii=False, indent=2),
        encoding="utf-8",
    )
    outputs.append(summary_path)
    return outputs


def run(tool: str, inputs: list[Path], outdir: Path, params: dict[str, Any] | None = None) -> list[Path]:
    norm_inputs, out_resolved, merged = _validate_inputs_and_outdir(tool, inputs, outdir, params or {})
    if tool == "RandomForestClassifyRasterBatch":
        raw_out = _run_rf_batch(norm_inputs, out_resolved, merged)
    elif tool == "PanSharpening4ServerDuBatch":
        raw_out = _run_pansharp_batch(norm_inputs, out_resolved, merged)
    else:
        raw_out = _run_landsat_nndiffuse(norm_inputs, out_resolved, merged)
    return _ensure_safe_outputs(raw_out, out_resolved)
