import datetime
import hashlib
import importlib
import json
import math
import pathlib
from typing import Any, Sequence

from shapely.geometry import box, shape
from shapely.ops import unary_union

MAX_TOTAL_BYTES = 3 * 1024 * 1024 * 1024  # 3 GiB
HASH_CHUNK_BYTES = 65536

RASTER_EXTS = frozenset({".tif", ".tiff", ".img", ".dat", ".hdr", ".bsq", ".bil", ".bip"})
VECTOR_EXTS = frozenset({".geojson", ".json", ".shp"})
VALID_KINDS = frozenset(
    {
        "imagery",
        "classification",
        "boundary",
        "dictionary",
        "accuracy",
        "statistics",
        "metrics",
        "report",
    }
)
YEAR_REQUIRED_KINDS = frozenset({"classification", "imagery"})
SPATIAL_KINDS = frozenset({"imagery", "classification", "boundary"})
TABLE_KINDS = frozenset({"dictionary", "accuracy", "statistics", "metrics", "report"})


def _validate_options(options: dict[str, Any]) -> tuple[str, int | None]:
    if not isinstance(options, dict):
        raise ValueError("options 必须为字典对象")
    if options.get("authorized") is not True:
        raise ValueError("未确认本地数据授权，禁止读取或预检")

    kind = options.get("kind")
    if not isinstance(kind, str) or kind not in VALID_KINDS:
        raise ValueError("不支持的资源类型 kind")

    raw_year = options.get("year")
    year: int | None = None
    if raw_year is not None:
        if isinstance(raw_year, bool) or not isinstance(raw_year, int) or not (1000 <= raw_year <= 9999):
            raise ValueError("year 必须为 1000 至 9999 之间的整数")
        year = raw_year
    elif kind in YEAR_REQUIRED_KINDS:
        raise ValueError(f"{kind} 类型资源必须提供有效四位年份 year")

    acq_date = options.get("acquisitionDate")
    if acq_date is not None:
        if not isinstance(acq_date, str):
            raise ValueError("acquisitionDate 必须为 YYYY-MM-DD 格式字符串")
        try:
            parsed = datetime.date.fromisoformat(acq_date.strip())
        except ValueError as exc:
            raise ValueError("acquisitionDate 不是合法的日历日期") from exc
        if year is not None and parsed.year != year:
            raise ValueError("acquisitionDate 年份与声明 year 不一致")

    return kind, year


def _validate_files_and_digest(files: Sequence[pathlib.Path]) -> tuple[list[pathlib.Path], str, pathlib.Path]:
    if not isinstance(files, Sequence) or isinstance(files, (str, bytes)) or len(files) == 0:
        raise ValueError("未提供待预检的本地文件列表")

    normalized: list[pathlib.Path] = []
    seen_names: set[str] = set()
    parent_dirs: set[pathlib.Path] = set()
    total_bytes = 0

    for item in files:
        p = item if isinstance(item, pathlib.Path) else pathlib.Path(str(item))
        name = p.name
        if not name or "/" in name or "\\" in name or ".." in name:
            raise ValueError("存在不安全的文件名")
        if name in seen_names:
            raise ValueError(f"存在重复文件名：{name}")
        seen_names.add(name)

        if not p.exists() or not p.is_file():
            raise ValueError(f"文件不存在或不可读取：{name}")
        parent_dirs.add(p.parent.resolve())
        if len(parent_dirs) > 1:
            raise ValueError("所有文件必须位于同一扁平目录")

        size = p.stat().st_size
        total_bytes += size
        if total_bytes > MAX_TOTAL_BYTES:
            raise ValueError("所选文件总大小超过 3 GiB 上限")

        normalized.append(p)

    # Check Shapefile companion completeness when .shp is provided
    shp_files = [p for p in normalized if p.suffix.lower() == ".shp"]
    for shp in shp_files:
        stem = shp.stem.lower()
        has_dbf = any(q.stem.lower() == stem and q.suffix.lower() == ".dbf" for q in normalized)
        has_shx = any(q.stem.lower() == stem and q.suffix.lower() == ".shx" for q in normalized)
        if not (has_dbf and has_shx):
            raise ValueError(f"Shapefile 缺少配套文件（.dbf / .shx）：{shp.name}")

    hasher = hashlib.sha256()
    for p in sorted(normalized, key=lambda x: x.name):
        hasher.update(p.name.encode("utf-8"))
        hasher.update(b"\x00")
        with p.open("rb") as fh:
            while True:
                chunk = fh.read(HASH_CHUNK_BYTES)
                if not chunk:
                    break
                hasher.update(chunk)

    return normalized, f"sha256:{hasher.hexdigest()}", next(iter(parent_dirs))


def _load_reader(module_name: str) -> Any:
    try:
        return importlib.import_module(module_name)
    except ImportError as exc:
        raise ValueError(f"读取模块 {module_name} 尚未就绪") from exc


def _resolve_reader_kind(kind: str, files: Sequence[pathlib.Path]) -> str:
    if kind in TABLE_KINDS:
        return "table"
    if kind == "imagery":
        return "raster"
    if kind == "boundary":
        return "vector"
    if kind == "classification":
        exts = {p.suffix.lower() for p in files}
        if exts & RASTER_EXTS:
            return "raster"
        if exts & VECTOR_EXTS:
            return "vector"
        raise ValueError("无法识别分类文件的空间格式（需栅格或矢量）")
    raise ValueError("不支持的资源类型")


def _sanitize_error_message(msg: str, parent_dir: pathlib.Path) -> str:
    cleaned = msg.replace(str(parent_dir), "<local-dir>")
    cleaned = cleaned.replace(str(parent_dir).replace("\\", "/"), "<local-dir>")
    return cleaned


def _load_county_geometry(county_path: pathlib.Path) -> Any:
    try:
        raw = json.loads(county_path.read_text(encoding="utf-8"))
    except Exception as exc:
        raise ValueError("本地县界文件读取或解析失败") from exc

    geoms: list[Any] = []
    if isinstance(raw, dict):
        if raw.get("type") == "Feature" and raw.get("geometry"):
            geoms.append(shape(raw["geometry"]))
        elif raw.get("type") == "FeatureCollection" and isinstance(raw.get("features"), list):
            for feat in raw["features"]:
                if isinstance(feat, dict) and feat.get("geometry"):
                    geoms.append(shape(feat["geometry"]))
        elif raw.get("type") in {"Polygon", "MultiPolygon"}:
            geoms.append(shape(raw))

    if not geoms:
        raise ValueError("本地县界文件缺少有效面几何")
    merged = unary_union(geoms)
    if not merged.is_valid:
        merged = merged.buffer(0)
    return merged


def _normalize_bounds(raw_bounds: Any) -> list[float] | None:
    if raw_bounds is None:
        return None
    if not isinstance(raw_bounds, (list, tuple)) or len(raw_bounds) != 4:
        raise ValueError("bounds 必须为 4 元数值数组 [w, s, e, n]")
    nums = [float(x) for x in raw_bounds]
    if any(not math.isfinite(n) for n in nums) or nums[0] >= nums[2] or nums[1] >= nums[3]:
        raise ValueError("bounds 数值范围无效")
    return nums


def _normalize_classes(raw_classes: Any) -> list[dict[str, Any]]:
    if raw_classes is None:
        return []
    if not isinstance(raw_classes, list):
        raise ValueError("classes 必须为列表")
    out: list[dict[str, Any]] = []
    for item in raw_classes:
        if not isinstance(item, dict) or "code" not in item:
            raise ValueError("classes 条目缺少 code 字段")
        code = item["code"]
        if not isinstance(code, (str, int, float)) or isinstance(code, bool):
            raise ValueError("classes.code 必须为字符串或数值")
        name = item.get("name")
        color = item.get("color")
        count = item.get("count")
        entry: dict[str, Any] = {
            "code": code,
            "name": str(name) if name is not None else None,
            "color": str(color) if color is not None else None,
            "count": int(count) if count is not None else None,
        }
        if "year" in item:
            raw_yr = item["year"]
            if raw_yr is not None and (isinstance(raw_yr, bool) or not isinstance(raw_yr, int)):
                raise ValueError("classes.year 必须为整数或 None")
            entry["year"] = raw_yr
        if "parent" in item:
            raw_parent = item["parent"]
            entry["parent"] = str(raw_parent) if raw_parent is not None else None
        if "status" in item:
            raw_status = item["status"]
            entry["status"] = str(raw_status) if raw_status is not None else None
        out.append(entry)
    return out


def _disjoint(options: dict, basis: str, warnings: list[str]) -> dict:
    message = "空间范围与容城县界完全无交集"
    if options.get("previewDisjoint") is not True:
        raise ValueError(message + "，需要确认后才能关联")
    warnings.append(message + "，请核对坐标系及数据来源。")
    return {"status": "disjoint", "basis": basis, "ratio": 0.0, "note": "县界外数据，不能作为县内覆盖依据"}


def _evaluate_coverage(
    kind: str,
    reader_kind: str,
    reader_mod: Any,
    files: list[pathlib.Path],
    options: dict[str, Any],
    bounds: list[float] | None,
    county_path: pathlib.Path | None,
    warnings: list[str],
) -> dict[str, Any]:
    if kind not in SPATIAL_KINDS:
        return {"status": "not_applicable", "basis": "none"}

    if kind == "imagery" and options.get("areaId"):
        if __package__:
            from .regions import lookup
        else:
            from regions import lookup
        area, feature = lookup(options["areaId"])
        geom = shape(feature["geometry"])
        if not geom.is_valid:
            geom = geom.buffer(0)
        if geom.is_empty or geom.area <= 0:
            raise ValueError("分析区几何无效")
        result = {"area": area, "basis": "bounds", "status": "unchecked"}
        if not bounds:
            warnings.append("缺少经纬度范围，无法核对分析区覆盖")
            return result
        extent = box(*bounds)
        ratio = extent.intersection(geom).area / geom.area
        status = "full" if extent.covers(geom) else "partial" if ratio > 0 else "disjoint"
        if status == "disjoint":
            message = f"影像范围与所选分析区{area['name']}无交集"
            if options.get("previewDisjoint") is not True:
                raise ValueError(message)
            warnings.append(message)
        return {**result, "status": status, "ratio": min(1, ratio),
                "note": "按影像外包范围与分析区经纬度轮廓估算，非有效像元面积"}

    if county_path is None or not county_path.exists() or not county_path.is_file():
        warnings.append("缺少本地县界文件，不能核对空间覆盖范围")
        return {"status": "unchecked", "basis": "none", "reason": "缺少本地县界文件，不能核对空间覆盖"}

    county_geom = _load_county_geometry(county_path)

    # Prefer actual vector geometry intersection via read_features(files, options)
    if reader_kind == "vector" and hasattr(reader_mod, "read_features"):
        fc = reader_mod.read_features(files, options)
        if isinstance(fc, dict) and fc.get("type") == "FeatureCollection" and isinstance(fc.get("features"), list):
            geoms = [
                shape(feat["geometry"])
                for feat in fc["features"]
                if isinstance(feat, dict) and feat.get("geometry")
            ]
            if not geoms:
                raise ValueError("矢量要素集合不包含有效几何，无法核对县界")
            data_geom = unary_union(geoms)
            if not data_geom.is_valid:
                data_geom = data_geom.buffer(0)

            inter = data_geom.intersection(county_geom)
            if not data_geom.intersects(county_geom) or (
                county_geom.area > 0 and data_geom.area > 0 and inter.area <= 0
            ):
                return _disjoint(options, "vector_geometry", warnings)

            ratio = round(min(1.0, inter.area / county_geom.area), 4) if county_geom.area > 0 else 1.0
            if data_geom.covers(county_geom) or ratio >= 0.995:
                return {"status": "full", "basis": "vector_geometry", "ratio": ratio}

            warnings.append("空间范围仅局部覆盖容城县界，跨期或全县汇总须注意有效范围限制")
            return {"status": "partial", "basis": "vector_geometry", "ratio": ratio}

    # Fallback / raster: bounds-only check (explicitly declared as bounds basis)
    if bounds is None:
        warnings.append("缺少 4326 空间范围，不能核对县界覆盖")
        return {"status": "unchecked", "basis": "bounds", "reason": "缺少 4326 空间范围，不能核对县界覆盖"}

    bbox_geom = box(bounds[0], bounds[1], bounds[2], bounds[3])
    inter = bbox_geom.intersection(county_geom)
    if not bbox_geom.intersects(county_geom) or (county_geom.area > 0 and inter.area <= 0):
        return _disjoint(options, "bounds", warnings)

    ratio = round(min(1.0, inter.area / county_geom.area), 4) if county_geom.area > 0 else 1.0
    if bbox_geom.covers(county_geom) or ratio >= 0.995:
        return {
            "status": "full",
            "basis": "bounds",
            "ratio": ratio,
            "note": "仅按外包范围核对，非实际有效像元覆盖",
        }

    warnings.append("空间范围仅局部覆盖容城县界（仅按外包范围声明）")
    return {
        "status": "partial",
        "basis": "bounds",
        "ratio": ratio,
        "note": "仅按外包范围核对，局部覆盖县界",
    }


def preflight(
    files: Sequence[pathlib.Path],
    options: dict[str, Any],
    county_path: pathlib.Path | str | None = None,
) -> dict[str, Any]:
    """Local read-only technical preflight for staged files."""
    kind, year = _validate_options(options)
    normalized_files, digest, parent_dir = _validate_files_and_digest(files)
    county = (
        county_path
        if isinstance(county_path, pathlib.Path)
        else pathlib.Path(county_path)
        if county_path is not None
        else None
    )

    reader_kind = _resolve_reader_kind(kind, normalized_files)
    module_name = {
        "raster": "intake_raster",
        "vector": "intake_vector",
        "table": "intake_table",
    }[reader_kind]
    reader_mod = _load_reader(module_name)

    try:
        if kind == "dictionary" and len(normalized_files) == 1 and normalized_files[0].suffix.lower() == ".hdr":
            raw_info = _load_reader("intake_raster").inspect_header_dictionary(normalized_files[0])
        elif reader_kind == "raster":
            raw_info = reader_mod.inspect_raster(normalized_files, options)
        elif reader_kind == "vector":
            raw_info = reader_mod.inspect_vector(normalized_files, options)
        else:
            raw_info = reader_mod.inspect_table(normalized_files, options)
    except ValueError as exc:
        raise ValueError(_sanitize_error_message(str(exc), parent_dir)) from exc

    if not isinstance(raw_info, dict):
        raise ValueError("读取模块返回格式无效")

    bounds = _normalize_bounds(raw_info.get("bounds"))
    classes = _normalize_classes(raw_info.get("classes"))
    warnings = [str(w) for w in (raw_info.get("warnings") or [])]

    coverage = _evaluate_coverage(
        kind=kind,
        reader_kind=reader_kind,
        reader_mod=reader_mod,
        files=normalized_files,
        options=options,
        bounds=bounds,
        county_path=county,
        warnings=warnings,
    )

    merged: dict[str, Any] = {
        **raw_info,
        "format": str(raw_info.get("format") or "unknown"),
        "crs": str(raw_info["crs"]) if raw_info.get("crs") is not None else None,
        "bounds": bounds,
        "classes": classes,
        "warnings": warnings,
        "kind": kind,
        "year": year,
        "digest": digest,
        "coverage": coverage,
    }

    try:
        json.dumps(merged, allow_nan=False)
    except (TypeError, ValueError) as exc:
        raise ValueError("预检结果包含不可 JSON 序列化的数据") from exc

    return merged
