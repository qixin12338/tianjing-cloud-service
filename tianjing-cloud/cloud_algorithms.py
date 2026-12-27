"""Built-in remote sensing algorithms and raster accuracy sampler.

Uses only installed packages: numpy, rasterio, PIL, geopandas (pyogrio),
shapely, pyproj, pandas, and Python standard library. No scipy/sklearn/fiona.
"""

from __future__ import annotations

import ast
import collections
import math
import operator
import pathlib
import re
import xml.etree.ElementTree as ET
from typing import Any

import geopandas as gpd
import numpy as np
import pandas as pd
import pyproj
import rasterio
from rasterio import features, warp, windows
from rasterio.enums import Resampling
from rasterio.transform import from_bounds
from shapely.geometry import Point, Polygon

MAX_SAMPLES_PER_POLY = 200
MAX_TOTAL_SAMPLES = 20000
MAX_WINDOW_PIXELS = 25_000_000
MAX_BUILTIN_PIXELS = 25_000_000
MAX_BUILTIN_ELEMENTS = 100_000_000


def _check_array_budget(height: int, width: int, bands: int = 1, op: str = "") -> None:
    pixels = max(0, int(height)) * max(0, int(width))
    elems = pixels * max(1, int(bands))
    if height <= 0 or width <= 0:
        raise ValueError(f"栅格尺寸无效（{width}x{height}）")
    if pixels > MAX_BUILTIN_PIXELS or elems > MAX_BUILTIN_ELEMENTS:
        label = f"算法 {op} " if op else ""
        raise ValueError(
            f"{label}像元规模过大（{width}x{height}，{bands} 波段），"
            "请先使用裁剪（subset）或重采样缩小范围后再运行"
        )

SPECTRAL_INDICES = (
    "NDVI",
    "EVI",
    "SAVI",
    "MSAVI2",
    "NDWI",
    "MNDWI",
    "NDBI",
    "NBR",
    "GNDVI",
    "RVI",
    "DVI",
    "ARVI",
    "BSI",
    "NDSI",
    "VARI",
    "ExG",
    "NDRE",
    "CIgreen",
)


def _ensure_outdir(outdir: pathlib.Path) -> pathlib.Path:
    out = pathlib.Path(outdir)
    out.mkdir(parents=True, exist_ok=True)
    return out


def _write_geotiff(
    out_path: pathlib.Path,
    data: np.ndarray,
    profile: dict[str, Any],
    nodata: float | int | None = None,
    descriptions: list[str] | None = None,
) -> pathlib.Path:
    arr = np.asarray(data)
    if arr.ndim == 2:
        arr = arr[np.newaxis, ...]
    prof = dict(profile)
    prof.update(
        {
            "driver": "GTiff",
            "count": int(arr.shape[0]),
            "height": int(arr.shape[1]),
            "width": int(arr.shape[2]),
            "dtype": str(arr.dtype),
            "compress": "deflate",
            "tiled": True,
            "blockxsize": 256,
            "blockysize": 256,
            "BIGTIFF": "IF_SAFER",
        }
    )
    if nodata is not None:
        prof["nodata"] = nodata
    elif "nodata" in prof and str(arr.dtype) != str(profile.get("dtype", arr.dtype)):
        prof["nodata"] = np.nan if np.issubdtype(arr.dtype, np.floating) else 0

    with rasterio.open(out_path, "w", **prof) as dst:
        dst.write(arr)
        if descriptions:
            for idx, desc in enumerate(descriptions[: arr.shape[0]], start=1):
                dst.set_band_description(idx, str(desc))
    return out_path


def _read_float_and_mask(ds: rasterio.io.DatasetReader, bands: list[int] | None = None) -> tuple[np.ndarray, np.ndarray]:
    band_list = bands if bands else list(range(1, ds.count + 1))
    arr = ds.read(band_list).astype(np.float32)
    mask = ds.read_masks(band_list[0]) > 0
    if ds.nodata is not None and math.isfinite(float(ds.nodata)):
        nd = float(ds.nodata)
        mask &= np.any(arr != nd, axis=0)
    mask &= np.all(np.isfinite(arr), axis=0)
    return arr, mask


def _get_band(ds: rasterio.io.DatasetReader, idx_1based: int | None, fallback: int = 1) -> np.ndarray:
    b = int(idx_1based) if idx_1based is not None else fallback
    if b < 1 or b > ds.count:
        raise ValueError(f"波段号 {b} 超出范围（1..{ds.count}）")
    return ds.read(b).astype(np.float32)


def _safe_div(num: np.ndarray, den: np.ndarray) -> np.ndarray:
    out = np.full(np.broadcast_shapes(num.shape, den.shape), np.nan, dtype=np.float32)
    valid = np.isfinite(num) & np.isfinite(den) & (np.abs(den) > 1e-12)
    np.divide(num, den, out=out, where=valid)
    return out


def _align_raster_to(src_ds: rasterio.io.DatasetReader, target_path: pathlib.Path, resampling: Resampling = Resampling.bilinear) -> np.ndarray:
    with rasterio.open(target_path) as sec:
        dst = np.zeros((sec.count, src_ds.height, src_ds.width), dtype=np.float32)
        for i in range(1, sec.count + 1):
            warp.reproject(
                source=rasterio.band(sec, i),
                destination=dst[i - 1],
                src_transform=sec.transform,
                src_crs=sec.crs,
                dst_transform=src_ds.transform,
                dst_crs=src_ds.crs,
                resampling=resampling,
                src_nodata=sec.nodata,
                dst_nodata=np.nan,
            )
    return dst


def _parse_float_list(raw: Any, count: int, default: float) -> list[float]:
    if raw is None or str(raw).strip() == "":
        return [default] * count
    if isinstance(raw, (int, float)):
        return [float(raw)] * count
    if isinstance(raw, (list, tuple)):
        vals = [float(x) for x in raw]
    else:
        vals = [float(x.strip()) for x in str(raw).split(",") if x.strip()]
    if not vals:
        return [default] * count
    if len(vals) == 1:
        return vals * count
    if len(vals) < count:
        return vals + [vals[-1]] * (count - len(vals))
    return vals[:count]


# ---------------------------------------------------------------------------
# Safe AST band math
# ---------------------------------------------------------------------------

_BIN_OPS = {
    ast.Add: operator.add,
    ast.Sub: operator.sub,
    ast.Mult: operator.mul,
    ast.Div: lambda a, b: _safe_div(np.asarray(a, dtype=np.float32), np.asarray(b, dtype=np.float32)),
    ast.Pow: np.power,
    ast.BitXor: np.power,
}

_CMP_OPS = {
    ast.Gt: operator.gt,
    ast.GtE: operator.ge,
    ast.Lt: operator.lt,
    ast.LtE: operator.le,
    ast.Eq: operator.eq,
    ast.NotEq: operator.ne,
}

_MATH_FUNCS: dict[str, Any] = {
    "sqrt": np.sqrt,
    "log": np.log,
    "log10": np.log10,
    "exp": np.exp,
    "sin": np.sin,
    "cos": np.cos,
    "tan": np.tan,
    "abs": np.abs,
    "minimum": np.minimum,
    "maximum": np.maximum,
    "clip": np.clip,
    "where": np.where,
    "float": lambda x: np.asarray(x, dtype=np.float32),
}


def _eval_band_math(expr: str, env: dict[str, np.ndarray]) -> np.ndarray:
    if not isinstance(expr, str) or not expr.strip():
        raise ValueError("波段运算表达式不能为空")
    tree = ast.parse(expr.strip(), mode="eval")

    def _eval(node: ast.AST) -> Any:
        if isinstance(node, ast.Expression):
            return _eval(node.body)
        if isinstance(node, ast.Constant) and isinstance(node.value, (int, float)) and not isinstance(node.value, bool):
            return np.float32(node.value)
        if isinstance(node, ast.Name):
            key = node.id.lower()
            if key == "pi":
                return np.float32(math.pi)
            if key == "e":
                return np.float32(math.e)
            if key in env:
                return env[key]
            raise ValueError(f"不支持的波段或变量名: {node.id}")
        if isinstance(node, ast.UnaryOp):
            val = _eval(node.operand)
            if isinstance(node.op, ast.UAdd):
                return +val
            if isinstance(node.op, ast.USub):
                return -val
            raise ValueError("不支持的一元运算符")
        if isinstance(node, ast.BinOp):
            op_fn = _BIN_OPS.get(type(node.op))
            if op_fn is None:
                raise ValueError("不支持的二元运算符")
            return op_fn(_eval(node.left), _eval(node.right))
        if isinstance(node, ast.Compare):
            if len(node.ops) != 1 or len(node.comparators) != 1:
                raise ValueError("仅支持单次比较运算")
            cmp_fn = _CMP_OPS.get(type(node.ops[0]))
            if cmp_fn is None:
                raise ValueError("不支持的比较运算符")
            left = _eval(node.left)
            right = _eval(node.comparators[0])
            return np.asarray(cmp_fn(left, right), dtype=np.float32)
        if isinstance(node, ast.Call):
            if not isinstance(node.func, ast.Name):
                raise ValueError("不支持的函数调用形式")
            fname = node.func.id.lower()
            fn = _MATH_FUNCS.get(fname)
            if fn is None:
                raise ValueError(f"不支持的函数: {node.func.id}")
            args = [_eval(a) for a in node.args]
            return fn(*args)
        raise ValueError(f"不支持的表达式节点: {type(node).__name__}")

    with np.errstate(all="ignore"):
        res = _eval(tree)
    return np.asarray(res, dtype=np.float32)


# ---------------------------------------------------------------------------
# Pure NumPy filters (sliding_window_view)
# ---------------------------------------------------------------------------

def _gaussian_kernel_2d(ksize: int, sigma: float | None = None) -> np.ndarray:
    s = sigma if sigma is not None else max(0.8, ksize / 3.0)
    ax = np.arange(ksize, dtype=np.float32) - (ksize - 1) / 2.0
    xx, yy = np.meshgrid(ax, ax)
    k = np.exp(-(xx**2 + yy**2) / (2.0 * s**2))
    return (k / np.sum(k)).astype(np.float32)


def _convolve_2d(arr: np.ndarray, kernel: np.ndarray) -> np.ndarray:
    k = kernel.shape[0]
    pad = k // 2
    padded = np.pad(arr.astype(np.float32), pad, mode="edge")
    win = np.lib.stride_tricks.sliding_window_view(padded, (k, k))
    return np.einsum("ijkl,kl->ij", win, kernel).astype(np.float32)


def _filter_2d(arr: np.ndarray, mode: str, ksize: int) -> np.ndarray:
    k = int(ksize) if int(ksize) in (3, 5, 7, 9) else 3
    pad = k // 2
    a = arr.astype(np.float32)
    padded = np.pad(a, pad, mode="edge")
    win = np.lib.stride_tricks.sliding_window_view(padded, (k, k))

    if mode == "mean":
        return np.nanmean(win, axis=(2, 3)).astype(np.float32)
    if mode == "median":
        return np.nanmedian(win, axis=(2, 3)).astype(np.float32)
    if mode == "gaussian_low":
        return _convolve_2d(a, _gaussian_kernel_2d(k))
    if mode == "gaussian_high":
        return (a - _convolve_2d(a, _gaussian_kernel_2d(k))).astype(np.float32)
    if mode == "laplacian":
        kern = np.full((3, 3), -1.0, dtype=np.float32)
        kern[1, 1] = 8.0
        return _convolve_2d(a, kern)
    if mode == "sobel":
        kx = np.array([[-1, 0, 1], [-2, 0, 2], [-1, 0, 1]], dtype=np.float32)
        ky = kx.T
        gx = _convolve_2d(a, kx)
        gy = _convolve_2d(a, ky)
        return np.hypot(gx, gy).astype(np.float32)
    if mode == "roberts":
        kx = np.array([[1, 0, 0], [0, -1, 0], [0, 0, 0]], dtype=np.float32)
        ky = np.array([[0, 1, 0], [-1, 0, 0], [0, 0, 0]], dtype=np.float32)
        return np.hypot(_convolve_2d(a, kx), _convolve_2d(a, ky)).astype(np.float32)
    if mode == "directional":
        kern = np.array([[-1, -1, 0], [-1, 0, 1], [0, 1, 1]], dtype=np.float32)
        return _convolve_2d(a, kern)
    if mode == "erode":
        return np.nanmin(win, axis=(2, 3)).astype(np.float32)
    if mode == "dilate":
        return np.nanmax(win, axis=(2, 3)).astype(np.float32)
    if mode == "open":
        return _filter_2d(_filter_2d(a, "erode", k), "dilate", k)
    if mode == "close":
        return _filter_2d(_filter_2d(a, "dilate", k), "erode", k)
    raise ValueError(f"不支持的滤波类型: {mode}")


# ---------------------------------------------------------------------------
# Pure NumPy clustering & supervised classifiers
# ---------------------------------------------------------------------------

def _kmeans_numpy(X: np.ndarray, k: int, max_iter: int = 25, seed: int = 42) -> tuple[np.ndarray, np.ndarray]:
    rng = np.random.default_rng(seed)
    n = X.shape[0]
    k = max(1, min(k, n))
    idx = rng.choice(n, size=k, replace=False)
    centers = X[idx].astype(np.float32, copy=True)
    labels = np.zeros(n, dtype=np.int32)
    for _ in range(max_iter):
        # Compute squared distances in chunks to cap memory
        dists = np.empty((n, k), dtype=np.float32)
        for ci in range(k):
            diff = X - centers[ci]
            dists[:, ci] = np.sum(diff * diff, axis=1)
        new_labels = np.argmin(dists, axis=1)
        if np.array_equal(new_labels, labels):
            break
        labels = new_labels
        for ci in range(k):
            pts = X[labels == ci]
            if len(pts) > 0:
                centers[ci] = np.mean(pts, axis=0)
    return labels, centers


def _isodata_numpy(X: np.ndarray, k_init: int, max_iter: int = 20, seed: int = 42) -> tuple[np.ndarray, np.ndarray]:
    labels, centers = _kmeans_numpy(X, k_init, max_iter=10, seed=seed)
    k = centers.shape[0]
    for _ in range(max_iter):
        if k > 2:
            # Merge very close clusters
            counts = np.bincount(labels, minlength=k)
            keep = counts >= max(1, len(X) // (k * 20))
            if np.sum(keep) >= 2 and np.sum(keep) < k:
                centers = centers[keep]
                k = centers.shape[0]
        # Re-assign
        dists = np.empty((X.shape[0], k), dtype=np.float32)
        for ci in range(k):
            diff = X - centers[ci]
            dists[:, ci] = np.sum(diff * diff, axis=1)
        new_labels = np.argmin(dists, axis=1)
        if np.array_equal(new_labels, labels):
            break
        labels = new_labels
        for ci in range(k):
            pts = X[labels == ci]
            if len(pts) > 0:
                centers[ci] = np.mean(pts, axis=0)
    return labels, centers


class _SimpleDecisionTree:
    def __init__(self, max_depth: int = 8, min_samples_leaf: int = 2, rng: np.random.Generator | None = None):
        self.max_depth = max_depth
        self.min_samples_leaf = min_samples_leaf
        self.rng = rng or np.random.default_rng(42)
        self.tree: Any = None

    def fit(self, X: np.ndarray, y: np.ndarray) -> None:
        self.classes_, y_idx = np.unique(y, return_inverse=True)
        self.n_features_ = X.shape[1]
        self.n_try_ = max(1, int(math.sqrt(self.n_features_)))
        self.tree = self._build(X, y_idx, 0)

    def _gini(self, y: np.ndarray) -> float:
        if len(y) == 0:
            return 0.0
        counts = np.bincount(y, minlength=len(self.classes_))
        probs = counts / len(y)
        return float(1.0 - np.sum(probs * probs))

    def _build(self, X: np.ndarray, y: np.ndarray, depth: int) -> Any:
        if depth >= self.max_depth or len(y) <= self.min_samples_leaf * 2 or len(np.unique(y)) == 1:
            return int(np.argmax(np.bincount(y, minlength=len(self.classes_))))
        feats = self.rng.choice(self.n_features_, size=self.n_try_, replace=False)
        best_gain = -1.0
        best_f = -1
        best_t = 0.0
        parent_g = self._gini(y)
        for f in feats:
            col = X[:, f]
            qs = np.unique(np.quantile(col, [0.2, 0.4, 0.5, 0.6, 0.8]))
            for t in qs:
                left_mask = col <= t
                n_l = int(np.sum(left_mask))
                n_r = len(y) - n_l
                if n_l < self.min_samples_leaf or n_r < self.min_samples_leaf:
                    continue
                g_l = self._gini(y[left_mask])
                g_r = self._gini(y[~left_mask])
                gain = parent_g - (n_l * g_l + n_r * g_r) / len(y)
                if gain > best_gain:
                    best_gain = gain
                    best_f = int(f)
                    best_t = float(t)
        if best_f < 0 or best_gain <= 1e-6:
            return int(np.argmax(np.bincount(y, minlength=len(self.classes_))))
        left_mask = X[:, best_f] <= best_t
        return (
            best_f,
            best_t,
            self._build(X[left_mask], y[left_mask], depth + 1),
            self._build(X[~left_mask], y[~left_mask], depth + 1),
        )

    def predict(self, X: np.ndarray) -> np.ndarray:
        out = np.empty(X.shape[0], dtype=np.int32)
        for i in range(X.shape[0]):
            node = self.tree
            row = X[i]
            while isinstance(node, tuple):
                f, t, l_node, r_node = node
                node = l_node if row[f] <= t else r_node
            out[i] = self.classes_[node]
        return out


# ---------------------------------------------------------------------------
# ENVI .hdr and ROI .xml helpers
# ---------------------------------------------------------------------------

def _parse_envi_hdr_classes(raster_path: pathlib.Path) -> list[tuple[int, str]]:
    candidates = [raster_path.with_suffix(".hdr"), pathlib.Path(str(raster_path) + ".hdr")]
    hdr = next((p for p in candidates if p.is_file()), None)
    if hdr is None:
        return []
    raw = hdr.read_bytes()
    text = None
    for enc in ("utf-8", "gb18030"):
        try:
            text = raw.decode(enc)
            break
        except UnicodeDecodeError:
            continue
    if text is None:
        return []
    m = re.search(r"class\s+names\s*=\s*\{([^}]*)\}", text, flags=re.IGNORECASE | re.DOTALL)
    if not m:
        return []
    names = [n.strip() for n in m.group(1).replace("\r", " ").replace("\n", " ").split(",") if n.strip()]
    return [(i, name) for i, name in enumerate(names)]


def _parse_envi_roi_xml(xml_path: pathlib.Path) -> tuple[gpd.GeoDataFrame, list[tuple[int, str]]]:
    tree = ET.parse(xml_path)
    root = tree.getroot()
    rows: list[dict[str, Any]] = []
    labels: list[tuple[int, str]] = []
    crs = None
    for idx, region in enumerate(root.findall(".//Region"), start=1):
        name = (region.attrib.get("name") or f"ROI_{idx}").strip()
        labels.append((idx, name))
        cs_el = region.find(".//CoordSysStr")
        if cs_el is not None and cs_el.text and crs is None:
            try:
                crs = pyproj.CRS.from_wkt(cs_el.text.strip())
            except Exception:
                crs = None
        for poly_el in region.findall(".//Polygon"):
            coord_el = poly_el.find(".//Exterior/LinearRing/Coordinates")
            if coord_el is None or not coord_el.text:
                continue
            nums = [float(x) for x in coord_el.text.split()]
            if len(nums) >= 6:
                pts = [(nums[i], nums[i + 1]) for i in range(0, len(nums) - 1, 2)]
                poly = Polygon(pts)
                if not poly.is_empty:
                    rows.append({"class_code": idx, "class_name": name, "geometry": poly})
        for pt_el in region.findall(".//Point"):
            coord_el = pt_el.find(".//Coordinates")
            if coord_el is None or not coord_el.text:
                continue
            nums = [float(x) for x in coord_el.text.split()]
            for i in range(0, len(nums) - 1, 2):
                rows.append({"class_code": idx, "class_name": name, "geometry": Point(nums[i], nums[i + 1])})
    if not rows:
        raise ValueError("ENVI ROI XML 文件中未解析到有效的点或面要素")
    gdf = gpd.GeoDataFrame(rows, geometry="geometry", crs=crs)
    return gdf, labels


def _load_vector_data(ref_path: pathlib.Path, target_crs: Any, field: str = "") -> tuple[gpd.GeoDataFrame, str, list[tuple[int, str]], list[str]]:
    ext = ref_path.suffix.lower()
    xml_labels: list[tuple[int, str]] = []
    if ext == ".xml":
        gdf, xml_labels = _parse_envi_roi_xml(ref_path)
        fields = [c for c in gdf.columns if c != "geometry"]
        use_field = field if field and field in gdf.columns else "class_code"
    elif ext == ".csv":
        df = pd.read_csv(ref_path)
        cols_lower = {c.lower(): c for c in df.columns}
        x_col = cols_lower.get("x") or cols_lower.get("lon") or cols_lower.get("lng") or cols_lower.get("longitude")
        y_col = cols_lower.get("y") or cols_lower.get("lat") or cols_lower.get("latitude")
        if not x_col or not y_col:
            raise ValueError("CSV 样本表缺少坐标列（需 x/y 或 lon/lat）")
        xs = pd.to_numeric(df[x_col], errors="coerce")
        ys = pd.to_numeric(df[y_col], errors="coerce")
        valid_coord = np.isfinite(xs.to_numpy(dtype=np.float64)) & np.isfinite(ys.to_numpy(dtype=np.float64))
        df = df.loc[valid_coord].copy()
        if df.empty:
            raise ValueError("CSV 样本表不包含有效有限坐标")
        geom = [Point(float(x), float(y)) for x, y in zip(xs.loc[valid_coord], ys.loc[valid_coord])]
        gdf = gpd.GeoDataFrame(df, geometry=geom, crs="EPSG:4326")
        fields = [c for c in df.columns if c not in (x_col, y_col)]
        use_field = (
            field
            if field and field in gdf.columns
            else cols_lower.get("class")
            or cols_lower.get("class_code")
            or cols_lower.get("label")
            or cols_lower.get("code")
            or (fields[0] if fields else "")
        )
    else:
        gdf = gpd.read_file(ref_path)
        fields = [c for c in gdf.columns if c != "geometry"]
        use_field = field if field and field in gdf.columns else ""
        if not use_field:
            # Prefer non-CID semantic fields
            preferred = ("class_code", "class", "code", "label", "type", "name", "id", "cid")
            cols_lower = {c.lower(): c for c in fields}
            for p in preferred:
                if p in cols_lower:
                    use_field = cols_lower[p]
                    break
            if not use_field and fields:
                use_field = fields[0]

    if gdf.empty:
        raise ValueError("矢量样本文件为空")

    # Detect point SHP containing only all-zero CID with no truth class column
    if not field and use_field and use_field.upper() == "CID" and len(fields) == 1:
        vals = pd.to_numeric(gdf[use_field], errors="coerce").dropna()
        if len(vals) > 0 and np.all(vals == 0):
            raise ValueError("该点文件不含真值类别属性列，请导入含实际类型的样本表或选择真值字段")

    if target_crs is not None and gdf.crs is not None:
        src_crs_obj = pyproj.CRS.from_user_input(gdf.crs)
        dst_crs_obj = pyproj.CRS.from_user_input(target_crs)
        if not src_crs_obj.equals(dst_crs_obj):
            gdf = gdf.to_crs(dst_crs_obj)
    return gdf, use_field, xml_labels, fields


# ---------------------------------------------------------------------------
# Public API 1: run_builtin
# ---------------------------------------------------------------------------

def run_builtin(
    name: str,
    source: pathlib.Path,
    outdir: pathlib.Path,
    params: dict[str, Any] | None = None,
    secondary: pathlib.Path | None = None,
    vector: pathlib.Path | None = None,
) -> tuple[pathlib.Path, dict[str, Any]]:
    params = dict(params or {})
    src_path = pathlib.Path(source)
    out_dir = _ensure_outdir(pathlib.Path(outdir))
    out_path = out_dir / "result.tif"

    with rasterio.open(src_path) as ds:
        prof = ds.profile.copy()

        if name == "subset":
            bands = params.get("bands") or list(range(1, ds.count + 1))
            bands = [int(b) for b in bands]
            win_param = params.get("window")
            if win_param and len(win_param) == 4:
                x0, y0, w, h = (int(v) for v in win_param)
                _check_array_budget(h, w, len(bands), name)
                win = windows.Window(x0, y0, w, h)
                arr = ds.read(bands, window=win)
                prof["transform"] = ds.window_transform(win)
            else:
                _check_array_budget(ds.height, ds.width, len(bands), name)
                arr = ds.read(bands)
            _write_geotiff(out_path, arr, prof)
            return out_path, {"summary": f"裁剪输出 {arr.shape[2]}x{arr.shape[1]}，{arr.shape[0]} 波段"}

        if name not in ("reproject_resample", "pansharpen_builtin", "layer_stack_builtin"):
            _check_array_budget(ds.height, ds.width, ds.count, name)

        if name == "ndvi":
            bands = params.get("bands") or ([4, 3] if ds.count >= 4 else [ds.count, 1])
            nir = _get_band(ds, bands[0])
            red = _get_band(ds, bands[1])
            res = _safe_div(nir - red, nir + red)
            _write_geotiff(out_path, res, prof, nodata=np.nan, descriptions=["NDVI"])
            return out_path, {"summary": "NDVI 计算完成", "min": float(np.nanmin(res)), "max": float(np.nanmax(res))}

        if name == "gain":
            gain = float(params.get("gain", 1.0))
            offset = float(params.get("offset", 0.0))
            arr = ds.read().astype(np.float32) * gain + offset
            _write_geotiff(out_path, arr, prof, nodata=np.nan)
            return out_path, {"summary": f"线性增益变换 gain={gain}, offset={offset}"}

        if name == "band_math":
            expr = params.get("expression") or params.get("expr") or ""
            env = {f"b{i}": ds.read(i).astype(np.float32) for i in range(1, min(ds.count, 128) + 1)}
            res = _eval_band_math(expr, env)
            dtype_name = str(params.get("output_dtype", "float32")).lower()
            if dtype_name == "uint8":
                res_out = np.clip(np.nan_to_num(res, nan=0.0), 0, 255).astype(np.uint8)
                nd: float | int | None = 0
            elif dtype_name == "uint16":
                res_out = np.clip(np.nan_to_num(res, nan=0.0), 0, 65535).astype(np.uint16)
                nd = 0
            else:
                res_out = res.astype(np.float32)
                nd = np.nan
            _write_geotiff(out_path, res_out, prof, nodata=nd, descriptions=["band_math"])
            return out_path, {"summary": f"波段运算完成: {expr}", "dtype": str(res_out.dtype)}

        if name == "spectral_index":
            idx_name = str(params.get("index", "NDVI"))
            if idx_name not in SPECTRAL_INDICES:
                raise ValueError(f"不支持的光谱指数: {idx_name}")
            n_b = ds.count
            def read_band(key,default):
                return _get_band(ds,params.get(key+"_band"),default)
            if idx_name not in {"MNDWI","NDSI","VARI","ExG"}:nir=read_band("nir",4)
            if idx_name in {"NDVI","EVI","SAVI","MSAVI2","RVI","DVI","ARVI","BSI","VARI","ExG"}:
                red=read_band("red",3)
            if idx_name in {"NDWI","MNDWI","GNDVI","NDSI","VARI","ExG","CIgreen"}:green=read_band("green",2)
            if idx_name in {"EVI","ARVI","BSI","VARI","ExG"}:blue=read_band("blue",1)
            if idx_name in {"MNDWI","NDBI","BSI","NDSI"}:swir1=read_band("swir1",5)
            if idx_name=="NBR":swir2=read_band("swir2",6)
            if idx_name=="NDRE" and int(params.get("nir_band",4))==int(params.get("rededge_band",4)):
                raise ValueError("NDRE 需要独立的红边和近红外波段")
            with np.errstate(all="ignore"):
                if idx_name == "NDVI":
                    res = _safe_div(nir - red, nir + red)
                elif idx_name == "EVI":
                    res = 2.5 * _safe_div(nir - red, nir + 6.0 * red - 7.5 * blue + 1.0)
                elif idx_name == "SAVI":
                    res = 1.5 * _safe_div(nir - red, nir + red + 0.5)
                elif idx_name == "MSAVI2":
                    res = (2.0 * nir + 1.0 - np.sqrt(np.maximum(0.0, (2.0 * nir + 1.0) ** 2 - 8.0 * (nir - red)))) / 2.0
                elif idx_name == "NDWI":
                    res = _safe_div(green - nir, green + nir)
                elif idx_name == "MNDWI":
                    res = _safe_div(green - swir1, green + swir1)
                elif idx_name == "NDBI":
                    res = _safe_div(swir1 - nir, swir1 + nir)
                elif idx_name == "NBR":
                    res = _safe_div(nir - swir2, nir + swir2)
                elif idx_name == "GNDVI":
                    res = _safe_div(nir - green, nir + green)
                elif idx_name == "RVI":
                    res = _safe_div(nir, red)
                elif idx_name == "DVI":
                    res = nir - red
                elif idx_name == "ARVI":
                    rb = red - (blue - red)
                    res = _safe_div(nir - rb, nir + rb)
                elif idx_name == "BSI":
                    res = _safe_div((swir1 + red) - (nir + blue), (swir1 + red) + (nir + blue))
                elif idx_name == "NDSI":
                    res = _safe_div(green - swir1, green + swir1)
                elif idx_name == "VARI":
                    res = _safe_div(green - red, green + red - blue)
                elif idx_name == "ExG":
                    res = 2.0 * green - red - blue
                elif idx_name == "NDRE":
                    re_band = _get_band(ds, params.get("rededge_band"), min(4, n_b))
                    res = _safe_div(nir - re_band, nir + re_band)
                elif idx_name == "CIgreen":
                    res = _safe_div(nir, green) - 1.0
                else:
                    raise ValueError(f"未实现的光谱指数: {idx_name}")
            res = res.astype(np.float32)
            _write_geotiff(out_path, res, prof, nodata=np.nan, descriptions=[idx_name])
            return out_path, {"summary": f"光谱指数 {idx_name} 计算完成", "index": idx_name}

        if name == "radiometric_builtin":
            arr = ds.read().astype(np.float32)
            gains = _parse_float_list(params.get("gains"), ds.count, 1.0)
            offsets = _parse_float_list(params.get("offsets"), ds.count, 0.0)
            out = np.empty_like(arr, dtype=np.float32)
            for i in range(ds.count):
                out[i] = arr[i] * gains[i] + offsets[i]
            mode = str(params.get("mode", "radiance")).lower()
            if mode == "toa_refl":
                elev = float(params.get("solar_elevation", 45.0))
                sin_e = max(1e-4, math.sin(math.radians(elev)))
                out = (math.pi * out) / (1000.0 * sin_e)
            _write_geotiff(out_path, out, prof, nodata=np.nan)
            return out_path, {"summary": f"辐射定标完成（mode={mode}）"}

        if name == "dos_atmospheric":
            arr, mask = _read_float_and_mask(ds)
            pct = float(params.get("percentile", 1.0))
            scale_out = str(params.get("scale_out", "float_0_1"))
            out = np.full_like(arr, np.nan, dtype=np.float32)
            for i in range(arr.shape[0]):
                vals = arr[i, mask]
                dark = float(np.percentile(vals, pct)) if vals.size else 0.0
                hi = float(np.percentile(vals, 99.5)) if vals.size else 1.0
                denom = max(hi - dark, 1e-6)
                corr = np.clip((arr[i] - dark) / denom, 0.0, 1.0)
                out[i, mask] = corr[mask]
            if scale_out == "uint16_10000":
                out_u16 = np.where(mask[np.newaxis, ...], np.clip(out * 10000.0, 0, 10000), 0).astype(np.uint16)
                _write_geotiff(out_path, out_u16, prof, nodata=0)
            else:
                _write_geotiff(out_path, out, prof, nodata=np.nan)
            return out_path, {"summary": f"DOS1 大气校正完成（percentile={pct}%，scale={scale_out}）"}

        if name == "pca":
            arr, mask = _read_float_and_mask(ds)
            b = arr.shape[0]
            n_comp = max(1, min(int(params.get("n_components", min(3, b))), b))
            X = arr[:, mask].T.astype(np.float64)
            if X.shape[0] < 2:
                raise ValueError("有效像元不足，无法执行 PCA")
            mean = np.mean(X, axis=0)
            Xc = X - mean
            cov = np.cov(Xc, rowvar=False)
            if cov.ndim == 0:
                cov = cov.reshape(1, 1)
            eigvals, eigvecs = np.linalg.eigh(cov)
            order = np.argsort(eigvals)[::-1]
            eigvals = np.maximum(eigvals[order], 0.0)
            eigvecs = eigvecs[:, order[:n_comp]]
            total = float(np.sum(eigvals)) or 1.0
            evr = [round(float(v / total), 6) for v in eigvals[:n_comp]]
            proj = (Xc @ eigvecs).T.astype(np.float32)
            out = np.full((n_comp, ds.height, ds.width), np.nan, dtype=np.float32)
            out[:, mask] = proj
            _write_geotiff(out_path, out, prof, nodata=np.nan, descriptions=[f"PC{i+1}" for i in range(n_comp)])
            return out_path, {"summary": f"PCA 完成，输出前 {n_comp} 主成分", "explained_variance_ratio": evr}

        if name == "stretch":
            method = str(params.get("method", "percent_2_98"))
            dtype_name = str(params.get("output_dtype", "uint8")).lower()
            arr, mask = _read_float_and_mask(ds)
            out_norm = np.zeros_like(arr, dtype=np.float32)
            for i in range(arr.shape[0]):
                vals = arr[i, mask]
                if vals.size == 0:
                    continue
                if method == "percent_2_98":
                    lo, hi = float(np.percentile(vals, 2)), float(np.percentile(vals, 98))
                    out_norm[i] = np.clip((arr[i] - lo) / max(hi - lo, 1e-6), 0.0, 1.0)
                elif method == "minmax":
                    lo, hi = float(np.min(vals)), float(np.max(vals))
                    out_norm[i] = np.clip((arr[i] - lo) / max(hi - lo, 1e-6), 0.0, 1.0)
                elif method == "equalize":
                    hist, edges = np.histogram(vals, bins=256)
                    cdf = np.cumsum(hist).astype(np.float32)
                    cdf = (cdf - cdf[0]) / max(cdf[-1] - cdf[0], 1e-6)
                    out_norm[i] = np.interp(arr[i], edges[:-1], cdf).astype(np.float32)
                elif method == "gaussian":
                    mu, sd = float(np.mean(vals)), max(float(np.std(vals)), 1e-6)
                    out_norm[i] = np.clip((arr[i] - (mu - 3.0 * sd)) / (6.0 * sd), 0.0, 1.0)
                else:
                    raise ValueError(f"不支持的拉伸方式: {method}")
            if dtype_name == "uint8":
                out_data = np.where(mask[np.newaxis, ...], out_norm * 255.0, 0).astype(np.uint8)
                _write_geotiff(out_path, out_data, prof, nodata=0)
            elif dtype_name == "uint16":
                out_data = np.where(mask[np.newaxis, ...], out_norm * 65535.0, 0).astype(np.uint16)
                _write_geotiff(out_path, out_data, prof, nodata=0)
            else:
                out_data = np.where(mask[np.newaxis, ...], out_norm, np.nan).astype(np.float32)
                _write_geotiff(out_path, out_data, prof, nodata=np.nan)
            return out_path, {"summary": f"对比度拉伸完成（{method}, {dtype_name}）"}

        if name == "filter_builtin":
            mode = str(params.get("mode", "mean"))
            ksize = int(params.get("kernel_size", 3))
            arr = ds.read().astype(np.float32)
            out = np.empty_like(arr, dtype=np.float32)
            for i in range(arr.shape[0]):
                out[i] = _filter_2d(arr[i], mode, ksize)
            _write_geotiff(out_path, out, prof, nodata=np.nan)
            return out_path, {"summary": f"滤波完成（{mode}, k={ksize}）"}

        if name == "unsupervised_classify":
            method = str(params.get("method", "kmeans")).lower()
            k = int(params.get("n_classes", 4))
            if k < 1 or k > 64:
                raise ValueError("非监督分类类别数须在 1..64 之间")
            arr, mask = _read_float_and_mask(ds)
            X = arr[:, mask].T
            if X.shape[0] < k:
                raise ValueError("有效像元数少于请求类别数")
            if method == "isodata":
                labels, _ = _isodata_numpy(X, k)
            else:
                labels, _ = _kmeans_numpy(X, k)
            cls_map = np.zeros((ds.height, ds.width), dtype=np.uint8)
            cls_map[mask] = (labels + 1).astype(np.uint8)
            _write_geotiff(out_path, cls_map, prof, nodata=0, descriptions=["class"])
            return out_path, {"summary": f"非监督分类完成（{method}, K={int(cls_map.max())}）", "classes": list(range(1, int(cls_map.max()) + 1))}

        if name == "supervised_classify":
            if vector is None:
                raise ValueError("监督分类需要提供矢量训练样本文件 vector")
            method = str(params.get("method", "min_distance")).lower()
            gdf, use_field, _, _ = _load_vector_data(pathlib.Path(vector), ds.crs, str(params.get("field", "")))
            if not use_field or use_field not in gdf.columns:
                raise ValueError("矢量样本缺少类别属性列")
            raw_labels = gdf[use_field]
            uniq_vals = sorted(raw_labels.dropna().unique().tolist(), key=lambda x: str(x))
            val_to_code = {v: i + 1 for i, v in enumerate(uniq_vals)}
            shapes = [(geom, val_to_code[v]) for geom, v in zip(gdf.geometry, raw_labels) if geom is not None and pd.notna(v)]
            train_mask = features.rasterize(
                shapes=shapes,
                out_shape=(ds.height, ds.width),
                transform=ds.transform,
                fill=0,
                dtype="uint8",
                all_touched=True,
            )
            arr, valid_mask = _read_float_and_mask(ds)
            t_valid = (train_mask > 0) & valid_mask
            X_train = arr[:, t_valid].T
            y_train = train_mask[t_valid]
            if X_train.shape[0] == 0:
                raise ValueError("训练样本与栅格范围无重叠有效像元")
            classes = sorted(np.unique(y_train).tolist())
            X_all = arr[:, valid_mask].T
            pred_valid = np.zeros(X_all.shape[0], dtype=np.uint8)

            if method == "min_distance":
                centers = np.array([np.mean(X_train[y_train == c], axis=0) for c in classes], dtype=np.float32)
                dists = np.stack([np.sum((X_all - ctr) ** 2, axis=1) for ctr in centers], axis=1)
                pred_valid = np.array([classes[i] for i in np.argmin(dists, axis=1)], dtype=np.uint8)
            elif method == "sam":
                centers = np.array([np.mean(X_train[y_train == c], axis=0) for c in classes], dtype=np.float32)
                c_norm = np.maximum(np.linalg.norm(centers, axis=1), 1e-8)
                x_norm = np.maximum(np.linalg.norm(X_all, axis=1), 1e-8)
                cos_sim = (X_all @ centers.T) / (x_norm[:, None] * c_norm[None, :])
                pred_valid = np.array([classes[i] for i in np.argmax(cos_sim, axis=1)], dtype=np.uint8)
            elif method == "max_likelihood":
                scores = []
                for c in classes:
                    pts = X_train[y_train == c].astype(np.float64)
                    mu = np.mean(pts, axis=0)
                    cov = np.cov(pts, rowvar=False) if len(pts) > 1 else np.eye(X_train.shape[1])
                    if cov.ndim == 0:
                        cov = cov.reshape(1, 1)
                    cov = cov + np.eye(cov.shape[0]) * 1e-4
                    inv_cov = np.linalg.inv(cov)
                    sign, logdet = np.linalg.slogdet(cov)
                    diff = X_all.astype(np.float64) - mu
                    mahal = np.einsum("ij,jk,ik->i", diff, inv_cov, diff)
                    scores.append(-0.5 * (mahal + logdet))
                score_mat = np.stack(scores, axis=1)
                pred_valid = np.array([classes[i] for i in np.argmax(score_mat, axis=1)], dtype=np.uint8)
            elif method == "random_forest":
                n_trees = max(1, min(50, int(params.get("n_trees", 7))))
                max_depth = max(1, min(16, int(params.get("max_depth", 6))))
                rng = np.random.default_rng(42)
                if len(X_train) > 50_000:
                    sub_idx = rng.choice(len(X_train), size=50_000, replace=False)
                    X_fit, y_fit = X_train[sub_idx], y_train[sub_idx]
                else:
                    X_fit, y_fit = X_train, y_train
                votes = np.zeros((X_all.shape[0], len(classes)), dtype=np.int32)
                cls_to_idx = {c: i for i, c in enumerate(classes)}
                for _ in range(n_trees):
                    boot = rng.choice(len(X_fit), size=len(X_fit), replace=True)
                    tree = _SimpleDecisionTree(max_depth=max_depth, rng=rng)
                    tree.fit(X_fit[boot], y_fit[boot])
                    p = tree.predict(X_all)
                    for row_i, c_val in enumerate(p):
                        votes[row_i, cls_to_idx[int(c_val)]] += 1
                pred_valid = np.array([classes[i] for i in np.argmax(votes, axis=1)], dtype=np.uint8)
            else:
                raise ValueError(f"不支持的监督分类方法: {method}")

            cls_map = np.zeros((ds.height, ds.width), dtype=np.uint8)
            cls_map[valid_mask] = pred_valid
            _write_geotiff(out_path, cls_map, prof, nodata=0, descriptions=["class"])
            return out_path, {"summary": f"监督分类完成（{method}，共 {len(classes)} 类）", "classes": classes}

        if name == "classification_post":
            ksize = int(params.get("kernel_size", 3))
            min_patch = int(params.get("min_patch_size", 4))
            arr = ds.read(1).astype(np.int32)
            pad = max(1, ksize // 2)
            padded = np.pad(arr, pad, mode="edge")
            win = np.lib.stride_tricks.sliding_window_view(padded, (pad * 2 + 1, pad * 2 + 1))
            H, W = arr.shape
            flat = win.reshape(H, W, -1)
            uniq = [int(v) for v in np.unique(arr) if v > 0]
            if uniq:
                counts = np.stack([np.sum(flat == v, axis=2) for v in uniq], axis=2)
                best_idx = np.argmax(counts, axis=2)
                lut = np.array(uniq, dtype=np.int32)
                smoothed = np.where(arr > 0, lut[best_idx], 0)
            else:
                smoothed = arr.copy()

            # Prune small connected patches
            visited = np.zeros((H, W), dtype=bool)
            out_cls = smoothed.copy()
            for r in range(H):
                for c in range(W):
                    val = int(smoothed[r, c])
                    if val <= 0 or visited[r, c]:
                        continue
                    q = collections.deque([(r, c)])
                    visited[r, c] = True
                    patch = [(r, c)]
                    neighbors: list[int] = []
                    while q:
                        cr, cc = q.popleft()
                        for dr, dc in ((-1, 0), (1, 0), (0, -1), (0, 1)):
                            nr, nc = cr + dr, cc + dc
                            if 0 <= nr < H and 0 <= nc < W:
                                nv = int(smoothed[nr, nc])
                                if nv == val and not visited[nr, nc]:
                                    visited[nr, nc] = True
                                    q.append((nr, nc))
                                    patch.append((nr, nc))
                                elif nv > 0 and nv != val:
                                    neighbors.append(nv)
                    if len(patch) < min_patch and neighbors:
                        rep = collections.Counter(neighbors).most_common(1)[0][0]
                        for pr, pc in patch:
                            out_cls[pr, pc] = rep
            _write_geotiff(out_path, out_cls.astype(np.uint8), prof, nodata=0, descriptions=["post_class"])
            return out_path, {"summary": f"分类后处理完成（平滑核 {pad*2+1}，最小斑块 {min_patch}）"}

        if name == "threshold_mask":
            b = int(params.get("band", 1))
            min_v = float(params.get("min_val", -1e30))
            max_v = float(params.get("max_val", 1e30))
            mode = str(params.get("mode", "binary"))
            band_arr = _get_band(ds, b)
            keep = np.isfinite(band_arr) & (band_arr >= min_v) & (band_arr <= max_v)
            if mode == "mask_outside":
                arr = ds.read().astype(np.float32)
                arr[:, ~keep] = np.nan
                _write_geotiff(out_path, arr, prof, nodata=np.nan)
            else:
                _write_geotiff(out_path, keep.astype(np.uint8), prof, nodata=0, descriptions=["mask"])
            return out_path, {"summary": f"阈值掩膜完成（{mode}，[{min_v}, {max_v}]）"}

        if name == "reproject_resample":
            target_epsg = params.get("target_epsg")
            pixel_size = params.get("pixel_size")
            method_s = str(params.get("resampling", "bilinear")).lower()
            resamp = {"nearest": Resampling.nearest, "cubic": Resampling.cubic}.get(method_s, Resampling.bilinear)
            dst_crs = rasterio.CRS.from_epsg(int(target_epsg)) if target_epsg else ds.crs
            res = float(pixel_size) if pixel_size else None
            transform, width, height = warp.calculate_default_transform(
                ds.crs, dst_crs, ds.width, ds.height, *ds.bounds, resolution=res
            )
            _check_array_budget(height, width, ds.count, name)
            dst_arr = np.full((ds.count, height, width), np.nan, dtype=np.float32)
            for i in range(1, ds.count + 1):
                warp.reproject(
                    source=rasterio.band(ds, i),
                    destination=dst_arr[i - 1],
                    src_transform=ds.transform,
                    src_crs=ds.crs,
                    dst_transform=transform,
                    dst_crs=dst_crs,
                    resampling=resamp,
                )
            new_prof = prof.copy()
            new_prof.update({"crs": dst_crs, "transform": transform, "width": width, "height": height})
            _write_geotiff(out_path, dst_arr, new_prof, nodata=np.nan)
            return out_path, {"summary": f"重投影/重采样完成（{dst_crs}, {width}x{height}）"}

        if name == "pansharpen_builtin":
            if secondary is None:
                raise ValueError("全色锐化需要提供全色影像 secondary")
            method = str(params.get("method", "brovey")).lower()
            with rasterio.open(secondary) as pan_ds:
                _check_array_budget(pan_ds.height, pan_ds.width, ds.count, name)
                pan = pan_ds.read(1).astype(np.float32)
                ms = np.zeros((ds.count, pan_ds.height, pan_ds.width), dtype=np.float32)
                for i in range(1, ds.count + 1):
                    warp.reproject(
                        source=rasterio.band(ds, i),
                        destination=ms[i - 1],
                        src_transform=ds.transform,
                        src_crs=ds.crs,
                        dst_transform=pan_ds.transform,
                        dst_crs=pan_ds.crs,
                        resampling=Resampling.bilinear,
                    )
                pan_prof = pan_ds.profile.copy()
            mean_ms = np.mean(ms, axis=0)
            if method == "brovey":
                ratio = _safe_div(pan, mean_ms)
                out = ms * ratio[np.newaxis, ...]
            elif method == "ihs":
                delta = pan - mean_ms
                out = ms + delta[np.newaxis, ...]
            elif method == "gram_schmidt":
                p_mu, p_sd = float(np.nanmean(pan)), max(float(np.nanstd(pan)), 1e-6)
                m_mu, m_sd = float(np.nanmean(mean_ms)), max(float(np.nanstd(mean_ms)), 1e-6)
                pan_match = (pan - p_mu) / p_sd * m_sd + m_mu
                delta = pan_match - mean_ms
                out = ms + delta[np.newaxis, ...]
            else:
                raise ValueError(f"不支持的全色锐化方法: {method}")
            _write_geotiff(out_path, out.astype(np.float32), pan_prof, nodata=np.nan)
            return out_path, {"summary": f"全色锐化完成（{method}）"}

        if name == "change_builtin":
            if secondary is None:
                raise ValueError("变化检测需要提供第二时相影像 secondary")
            mode = str(params.get("mode", "difference")).lower()
            resamp = Resampling.nearest if mode == "thematic" else Resampling.bilinear
            a1 = ds.read().astype(np.float32)
            a2 = _align_raster_to(ds, pathlib.Path(secondary), resampling=resamp)
            if mode == "thematic":
                c1 = np.nan_to_num(a1[0], nan=0).astype(np.int32)
                c2 = np.nan_to_num(a2[0], nan=0).astype(np.int32)
                out = np.where((c1 > 0) & (c2 > 0), c1 * 100 + c2, 0).astype(np.uint16)
                _write_geotiff(out_path, out, prof, nodata=0, descriptions=["transition_code"])
            elif mode == "ratio":
                out = _safe_div(a2, a1[: a2.shape[0]] if a1.shape[0] >= a2.shape[0] else a1)
                _write_geotiff(out_path, out, prof, nodata=np.nan)
            else:
                bands_n = min(a1.shape[0], a2.shape[0])
                out = (a2[:bands_n] - a1[:bands_n]).astype(np.float32)
                _write_geotiff(out_path, out, prof, nodata=np.nan)
            return out_path, {"summary": f"双时相变化检测完成（{mode}）"}

        if name == "layer_stack_builtin":
            if secondary is None:
                raise ValueError("波段叠加/镶嵌需要提供第二栅格 secondary")
            mode = str(params.get("mode", "band_stack")).lower()
            if mode == "mosaic":
                with rasterio.open(secondary) as sec:
                    w = min(ds.bounds.left, sec.bounds.left)
                    s = min(ds.bounds.bottom, sec.bounds.bottom)
                    e = max(ds.bounds.right, sec.bounds.right)
                    n = max(ds.bounds.top, sec.bounds.top)
                    px = abs(ds.transform.a)
                    py = abs(ds.transform.e)
                    width = max(1, int(math.ceil((e - w) / px)))
                    height = max(1, int(math.ceil((n - s) / py)))
                    transform = from_bounds(w, s, e, n, width, height)
                    nb = min(ds.count, sec.count)
                    _check_array_budget(height, width, nb, name)
                    out = np.full((nb, height, width), np.nan, dtype=np.float32)
                    tmp = np.full((nb, height, width), np.nan, dtype=np.float32)
                    for i in range(1, nb + 1):
                        warp.reproject(
                            source=rasterio.band(ds, i), destination=out[i - 1],
                            src_transform=ds.transform, src_crs=ds.crs,
                            dst_transform=transform, dst_crs=ds.crs,
                            dst_nodata=np.nan,
                        )
                        warp.reproject(
                            source=rasterio.band(sec, i), destination=tmp[i - 1],
                            src_transform=sec.transform, src_crs=sec.crs,
                            dst_transform=transform, dst_crs=ds.crs,
                            dst_nodata=np.nan,
                        )
                    out = np.where(np.isfinite(out), out, tmp)
                    new_prof = prof.copy()
                    new_prof.update({"transform": transform, "width": width, "height": height})
                _write_geotiff(out_path, out, new_prof, nodata=np.nan)
                return out_path, {"summary": f"空间镶嵌完成（{width}x{height}，{nb} 波段）"}
            else:
                a1 = ds.read().astype(np.float32)
                a2 = _align_raster_to(ds, pathlib.Path(secondary))
                out = np.concatenate([a1, a2], axis=0)
                _write_geotiff(out_path, out, prof, nodata=np.nan)
                return out_path, {"summary": f"波段叠加完成，共 {out.shape[0]} 波段"}

    raise ValueError(f"不支持的内置算法: {name}")


# ---------------------------------------------------------------------------
# Public API 2: sample_raster_accuracy
# ---------------------------------------------------------------------------

def sample_raster_accuracy(raster_path: pathlib.Path, ref_path: pathlib.Path, field: str = "") -> dict[str, Any]:
    r_path = pathlib.Path(raster_path)
    v_path = pathlib.Path(ref_path)
    hdr_labels = _parse_envi_hdr_classes(r_path)

    with rasterio.open(r_path) as ds:
        gdf, use_field, xml_labels, fields = _load_vector_data(v_path, ds.crs, field)
        if not use_field or use_field not in gdf.columns:
            raise ValueError("参考矢量文件缺少可用的类别属性列")

        nd = ds.nodata
        nd_int = int(nd) if nd is not None and math.isfinite(float(nd)) and float(nd).is_integer() else None
        crs_warning = ""
        if ds.crs is not None and gdf.crs is None:
            crs_warning = "（注意：参考矢量缺少坐标系定义，已按同坐标系读取）"
        pairs: list[list[int]] = []
        ref_code_set: set[int] = set()
        raster_code_set: set[int] = set()
        skipped_invalid = 0
        rng = np.random.default_rng(42)

        for geom, raw_val in zip(gdf.geometry, gdf[use_field]):
            if len(pairs) >= MAX_TOTAL_SAMPLES:
                break
            if geom is None or geom.is_empty or pd.isna(raw_val) or isinstance(raw_val, bool):
                skipped_invalid += 1
                continue
            try:
                f_val = float(raw_val)
                if not math.isfinite(f_val) or not f_val.is_integer():
                    skipped_invalid += 1
                    continue
                actual_code = int(f_val)
            except (TypeError, ValueError):
                skipped_invalid += 1
                continue
            if actual_code <= 0:
                skipped_invalid += 1
                continue

            if geom.geom_type == "Point":
                if not (math.isfinite(geom.x) and math.isfinite(geom.y)):
                    skipped_invalid += 1
                    continue
                r, c = ds.index(geom.x, geom.y)
                if 0 <= r < ds.height and 0 <= c < ds.width:
                    val = int(ds.read(1, window=windows.Window(c, r, 1, 1))[0, 0])
                    if val > 0 and (nd_int is None or val != nd_int):
                        pairs.append([actual_code, val])
                        ref_code_set.add(actual_code)
                        raster_code_set.add(val)
            elif geom.geom_type in ("Polygon", "MultiPolygon"):
                minx, miny, maxx, maxy = geom.bounds
                if not all(math.isfinite(v) for v in (minx, miny, maxx, maxy)):
                    skipped_invalid += 1
                    continue
                try:
                    win = windows.from_bounds(minx, miny, maxx, maxy, ds.transform)
                    win = win.intersection(windows.Window(0, 0, ds.width, ds.height)).round_offsets().round_lengths()
                except Exception:
                    continue
                if win.width < 1 or win.height < 1:
                    continue
                win_h, win_w = int(win.height), int(win.width)
                if win_h * win_w > MAX_WINDOW_PIXELS:
                    scale = math.sqrt(MAX_WINDOW_PIXELS / float(win_h * win_w))
                    out_h = max(1, int(win_h * scale))
                    out_w = max(1, int(win_w * scale))
                    w_arr = ds.read(1, window=win, out_shape=(out_h, out_w), resampling=Resampling.nearest)
                    w_trans = ds.window_transform(win) * rasterio.Affine.scale(win_w / out_w, win_h / out_h)
                else:
                    out_h, out_w = win_h, win_w
                    w_arr = ds.read(1, window=win)
                    w_trans = ds.window_transform(win)
                poly_mask = features.rasterize(
                    [(geom, 1)],
                    out_shape=(out_h, out_w),
                    transform=w_trans,
                    fill=0,
                    dtype="uint8",
                )
                valid = (poly_mask == 1) & (w_arr > 0)
                if nd_int is not None:
                    valid &= w_arr != nd_int
                vals = w_arr[valid]
                if vals.size == 0:
                    continue
                cap = min(MAX_SAMPLES_PER_POLY, MAX_TOTAL_SAMPLES - len(pairs))
                if vals.size > cap:
                    idx = rng.choice(vals.size, size=cap, replace=False)
                    vals = vals[idx]
                for pv in vals:
                    pvi = int(pv)
                    pairs.append([actual_code, pvi])
                    ref_code_set.add(actual_code)
                    raster_code_set.add(pvi)

    labels = hdr_labels if hdr_labels else xml_labels
    skip_note = f"，跳过无效样本 {skipped_invalid} 条" if skipped_invalid else ""
    return {
        "pairs": pairs,
        "labels": [[int(c), str(n)] for c, n in labels],
        "fields": fields,
        "raster_codes": sorted(raster_code_set),
        "ref_codes": sorted(ref_code_set),
        "note": f"已抽样 {len(pairs)} 个有效像元对（跳过 NoData 与 0 类{skip_note}）{crs_warning}",
    }
