"""Read-only vector file inspection and 4326 preview reader for 06A intake."""

from __future__ import annotations

import json
import pathlib
import re
import struct
from typing import Any

from pyproj import CRS, Transformer
from shapely.geometry import MultiPolygon, Point, Polygon, mapping, shape
from shapely.geometry.polygon import orient
from shapely.ops import transform as shapely_transform

MAX_TOTAL_BYTES = 50 * 1024 * 1024
MAX_FEATURES = 10_000
MAX_TOTAL_VERTICES = 100_000

_GEOJSON_EXTS = {".geojson", ".json"}
_SHAPEFILE_ALLOWED_EXTS = {".shp", ".shx", ".dbf", ".prj", ".cpg", ".sbn", ".sbx", ".qix", ".xml"}
_SHAPEFILE_REQUIRED_EXTS = {".shp", ".shx", ".dbf"}

_CODE_FIELD_CANDIDATES = {
    "code",
    "class_code",
    "classcode",
    "class_id",
    "classid",
    "land_code",
    "landcode",
    "dlbm",
    "cc",
    "type_code",
    "orig_code",
    "original_code",
    "originalcode",
    "原码",
    "原始码",
    "原始编码",
    "地类编码",
    "地类码",
    "分类编码",
    "分类码",
    "编码",
    "类别编码",
    "类别码",
    "代码",
}

_NAME_FIELD_CANDIDATES = {
    "name",
    "class_name",
    "classname",
    "land_name",
    "dlmc",
    "type_name",
    "label",
    "类别名称",
    "地类名称",
    "地类",
    "名称",
    "类别",
}

_COLOR_FIELD_CANDIDATES = {
    "color",
    "colour",
    "hex",
    "fill",
    "rgb",
    "颜色",
    "色值",
    "填充色",
}

_HEX_6_RE = re.compile(r"^#?([0-9a-fA-F]{6})$")
_HEX_3_RE = re.compile(r"^#?([0-9a-fA-F]{3})$")


def _normalize_options(options: dict[str, Any] | None) -> tuple[dict[str, Any], str]:
    if options is None:
        opts: dict[str, Any] = {}
    elif isinstance(options, dict):
        opts = dict(options)
    else:
        raise ValueError("options 必须为字典")

    kind = opts.get("kind", "classification")
    if kind not in ("classification", "boundary"):
        raise ValueError("kind 仅支持 classification 或 boundary")
    return opts, kind


def _validate_files(files: list[pathlib.Path], max_total_bytes: int) -> tuple[str, dict[str, pathlib.Path]]:
    if not isinstance(files, (list, tuple)) or len(files) == 0:
        raise ValueError("未提供任何待识别文件")

    paths: list[pathlib.Path] = []
    for item in files:
        if not isinstance(item, (pathlib.Path, str)):
            raise ValueError("文件列表项必须为路径对象")
        p = pathlib.Path(item)
        if not p.exists() or not p.is_file():
            raise ValueError("存在不可读取的文件")
        paths.append(p)

    parents = {p.parent.resolve() for p in paths}
    if len(parents) > 1:
        raise ValueError("待识别文件必须位于同一暂存目录")

    total_bytes = sum(p.stat().st_size for p in paths)
    if total_bytes > max_total_bytes:
        raise ValueError("文件总大小超过限制")

    ext_map: dict[str, pathlib.Path] = {}
    for p in paths:
        ext = p.suffix.lower()
        if ext in ext_map:
            raise ValueError("存在重复类型的文件")
        ext_map[ext] = p

    exts = set(ext_map.keys())
    if exts & _GEOJSON_EXTS:
        if len(paths) != 1:
            raise ValueError("单一 GeoJSON 不应混入其他文件")
        return "geojson", ext_map

    if exts & _SHAPEFILE_ALLOWED_EXTS:
        unknown = exts - _SHAPEFILE_ALLOWED_EXTS
        if unknown:
            raise ValueError("Shapefile 文件组包含不支持的扩展名")
        missing = _SHAPEFILE_REQUIRED_EXTS - exts
        if missing:
            raise ValueError("Shapefile 缺少必要配套文件（需包含同名 .shp、.shx、.dbf）")
        stems = {p.stem for p in paths}
        if len(stems) != 1:
            raise ValueError("Shapefile 配套文件主文件名必须一致")
        return "shapefile", ext_map

    raise ValueError("不支持的矢量文件格式，仅支持 GeoJSON 或完整 Shapefile")


def _format_crs(crs_obj: CRS | None) -> str | None:
    if crs_obj is None:
        return None
    epsg = crs_obj.to_epsg()
    if epsg is not None:
        return f"EPSG:{epsg}"
    return crs_obj.name or crs_obj.to_wkt()


def _signed_ring_area(ring: list[tuple[float, float]]) -> float:
    area = 0.0
    for i in range(len(ring) - 1):
        x1, y1 = ring[i]
        x2, y2 = ring[i + 1]
        area += x1 * y2 - x2 * y1
    return area * 0.5


def _orient_geometry(geom: Polygon | MultiPolygon) -> Polygon | MultiPolygon:
    if isinstance(geom, Polygon):
        return orient(geom, sign=1.0)
    return MultiPolygon([orient(p, sign=1.0) for p in geom.geoms])


def _count_geojson_vertices(coords: Any) -> int:
    if not isinstance(coords, list) or len(coords) == 0:
        raise ValueError("GeoJSON 几何坐标结构无效")
    if isinstance(coords[0], (int, float)):
        return 1
    return sum(_count_geojson_vertices(c) for c in coords)


def _read_geojson(
    path: pathlib.Path,
    max_features: int,
    max_vertices: int,
) -> tuple[CRS | None, list[Polygon | MultiPolygon], list[dict[str, Any]], list[str], list[str]]:
    try:
        raw_text = path.read_text(encoding="utf-8")
        data = json.loads(raw_text)
    except (UnicodeDecodeError, json.JSONDecodeError) as exc:
        raise ValueError("GeoJSON 文件解析失败，编码或 JSON 格式无效") from exc

    if not isinstance(data, dict) or data.get("type") != "FeatureCollection":
        raise ValueError("GeoJSON 必须为 FeatureCollection")

    features = data.get("features")
    if not isinstance(features, list) or len(features) == 0:
        raise ValueError("GeoJSON 未包含任何有效要素")
    if len(features) > max_features:
        raise ValueError("矢量要素数量超过复杂度上限")

    warnings: list[str] = []
    crs_obj: CRS | None = None
    crs_info = data.get("crs")
    if crs_info is not None:
        if isinstance(crs_info, dict):
            props = crs_info.get("properties")
            crs_name = props.get("name") if isinstance(props, dict) else None
            if isinstance(crs_name, str) and crs_name.strip():
                try:
                    crs_obj = CRS.from_user_input(crs_name.strip())
                except Exception as exc:
                    raise ValueError("GeoJSON 坐标系定义无法识别") from exc
        if crs_obj is None:
            raise ValueError("GeoJSON 坐标系定义格式无效")
    else:
        crs_obj = CRS.from_epsg(4326)

    geometries: list[Polygon | MultiPolygon] = []
    props_list: list[dict[str, Any]] = []
    fields: list[str] = []
    seen_fields: set[str] = set()
    total_vertices = 0

    for feat in features:
        if not isinstance(feat, dict) or feat.get("type") != "Feature":
            raise ValueError("GeoJSON 包含无效 Feature 对象")
        geom_dict = feat.get("geometry")
        if not isinstance(geom_dict, dict):
            raise ValueError("存在空几何或无效几何对象")
        gtype = geom_dict.get("type")
        if gtype not in ("Polygon", "MultiPolygon"):
            raise ValueError("仅支持 Polygon 或 MultiPolygon 类型的矢量数据")

        total_vertices += _count_geojson_vertices(geom_dict.get("coordinates"))
        if total_vertices > max_vertices:
            raise ValueError("矢量要素顶点数超过复杂度上限")

        try:
            geom = shape(geom_dict)
        except Exception as exc:
            raise ValueError("存在无法构建的多边形几何") from exc

        if not isinstance(geom, (Polygon, MultiPolygon)) or geom.is_empty or not geom.is_valid or geom.area <= 0:
            raise ValueError("存在自相交或无效的多边形几何")

        if crs_info is None:
            minx, miny, maxx, maxy = geom.bounds
            if minx < -180.0 - 1e-6 or maxx > 180.0 + 1e-6 or miny < -90.0 - 1e-6 or maxy > 90.0 + 1e-6:
                raise ValueError("GeoJSON 缺少坐标系定义且坐标超出经纬度范围")

        geometries.append(geom)
        raw_props = feat.get("properties")
        props = dict(raw_props) if isinstance(raw_props, dict) else {}
        props_list.append(props)
        for k in props.keys():
            if k not in seen_fields:
                seen_fields.add(k)
                fields.append(k)

    return crs_obj, geometries, props_list, fields, warnings


def _decode_dbf_bytes(raw: bytes, encodings: list[str]) -> str:
    for enc in encodings:
        try:
            return raw.decode(enc)
        except UnicodeDecodeError:
            continue
    return raw.decode("latin-1", errors="replace")


def _read_dbf(dbf_path: pathlib.Path, cpg_path: pathlib.Path | None) -> tuple[list[str], list[dict[str, Any]]]:
    data = dbf_path.read_bytes()
    if len(data) < 33:
        raise ValueError("DBF 属性表文件头损坏")

    num_records, header_len, rec_len = struct.unpack("<IHH", data[4:12])
    ldid = data[29]

    encodings: list[str] = []
    if cpg_path is not None:
        cpg_text = cpg_path.read_text(encoding="utf-8", errors="ignore").strip()
        if cpg_text:
            encodings.append(cpg_text)
    if ldid == 0x4D:
        encodings.extend(["gbk", "utf-8"])
    else:
        encodings.extend(["utf-8", "gbk"])

    fields_meta: list[tuple[str, str, int]] = []
    pos = 32
    while pos + 32 <= header_len and data[pos] != 0x0D:
        raw_name = data[pos : pos + 11].split(b"\x00", 1)[0]
        fname = _decode_dbf_bytes(raw_name, encodings).strip()
        ftype = chr(data[pos + 11])
        flen = data[pos + 16]
        fields_meta.append((fname, ftype, flen))
        pos += 32

    records: list[dict[str, Any]] = []
    cursor = header_len
    for _ in range(num_records):
        if cursor + rec_len > len(data):
            raise ValueError("DBF 属性表记录长度异常")
        flag = data[cursor]
        rec_bytes = data[cursor + 1 : cursor + rec_len]
        cursor += rec_len
        if flag == 0x2A:
            continue

        row: dict[str, Any] = {}
        fpos = 0
        for fname, ftype, flen in fields_meta:
            raw_val = rec_bytes[fpos : fpos + flen]
            fpos += flen
            text = _decode_dbf_bytes(raw_val, encodings).strip()
            if ftype in ("N", "F"):
                if text == "":
                    row[fname] = None
                else:
                    try:
                        row[fname] = float(text) if "." in text else int(text)
                    except ValueError:
                        row[fname] = text
            elif ftype == "L":
                if text.upper() in ("T", "Y"):
                    row[fname] = True
                elif text.upper() in ("F", "N"):
                    row[fname] = False
                else:
                    row[fname] = None
            else:
                row[fname] = text if text != "" else None
        records.append(row)

    return [f[0] for f in fields_meta], records


def _rings_to_polygon_geometry(rings: list[list[tuple[float, float]]]) -> Polygon | MultiPolygon:
    shells: list[list[tuple[float, float]]] = []
    holes: list[list[tuple[float, float]]] = []

    for ring in rings:
        if len(ring) < 4 or ring[0] != ring[-1]:
            raise ValueError("Shapefile 存在未闭合或顶点数不足的多边形环")
        area = _signed_ring_area(ring)
        if area < 0:
            shells.append(ring)
        elif area > 0:
            holes.append(ring)
        else:
            raise ValueError("Shapefile 存在零面积退化多边形环")

    if not shells and len(rings) == 1:
        shells.append(rings[0])
        holes.clear()

    if not shells:
        raise ValueError("Shapefile 存在无效多边形外环结构")

    shell_polys = [Polygon(s) for s in shells]
    for sp in shell_polys:
        if sp.is_empty or not sp.is_valid or sp.area <= 0:
            raise ValueError("Shapefile 存在自相交或无效多边形外环")

    assigned_holes: list[list[list[tuple[float, float]]]] = [[] for _ in shells]
    for hole in holes:
        hole_poly = Polygon(hole)
        if hole_poly.is_empty or not hole_poly.is_valid or hole_poly.area <= 0:
            raise ValueError("Shapefile 存在无效多边形孔洞")
        candidates: list[tuple[float, int]] = []
        pt = Point(hole[0])
        for idx, sp in enumerate(shell_polys):
            if sp.contains(pt) or sp.covers(hole_poly):
                candidates.append((sp.area, idx))
        if not candidates:
            raise ValueError("Shapefile 存在未包含于外环内的孔洞")
        candidates.sort(key=lambda item: item[0])
        assigned_holes[candidates[0][1]].append(hole)

    polys = [Polygon(shells[i], assigned_holes[i]) for i in range(len(shells))]
    geom: Polygon | MultiPolygon = polys[0] if len(polys) == 1 else MultiPolygon(polys)
    if geom.is_empty or not geom.is_valid or geom.area <= 0:
        raise ValueError("Shapefile 存在无效或自相交的多边形几何")
    return geom


def _read_shapefile(
    ext_map: dict[str, pathlib.Path],
    max_features: int,
    max_vertices: int,
) -> tuple[CRS | None, list[Polygon | MultiPolygon], list[dict[str, Any]], list[str], list[str]]:
    shp_bytes = ext_map[".shp"].read_bytes()
    if len(shp_bytes) < 100:
        raise ValueError("Shapefile 主文件头损坏")
    file_code = struct.unpack(">i", shp_bytes[:4])[0]
    if file_code != 9994:
        raise ValueError("Shapefile 文件魔数无效")

    shape_type = struct.unpack("<i", shp_bytes[32:36])[0]
    if shape_type not in (5, 15, 25):
        raise ValueError("仅支持 Polygon 或 MultiPolygon 类型的矢量数据")

    geometries: list[Polygon | MultiPolygon] = []
    pos = 100
    total_vertices = 0

    while pos + 8 <= len(shp_bytes):
        _, content_words = struct.unpack(">2i", shp_bytes[pos : pos + 8])
        pos += 8
        content_len = content_words * 2
        if pos + content_len > len(shp_bytes) or content_len < 44:
            raise ValueError("Shapefile 几何记录损坏")
        content = shp_bytes[pos : pos + content_len]
        pos += content_len

        rec_type = struct.unpack("<i", content[:4])[0]
        if rec_type not in (5, 15, 25):
            raise ValueError("Shapefile 包含非多边形或空几何记录")

        if len(geometries) >= max_features:
            raise ValueError("矢量要素数量超过复杂度上限")

        num_parts, num_points = struct.unpack("<2i", content[36:44])
        if num_parts <= 0 or num_points < 4:
            raise ValueError("Shapefile 包含无效多边形记录")

        total_vertices += num_points
        if total_vertices > max_vertices:
            raise ValueError("矢量要素顶点数超过复杂度上限")

        parts_end = 44 + 4 * num_parts
        pts_end = parts_end + 16 * num_points
        if pts_end > len(content):
            raise ValueError("Shapefile 几何坐标长度异常")

        parts = list(struct.unpack(f"<{num_parts}i", content[44:parts_end]))
        pts_raw = struct.unpack(f"<{num_points * 2}d", content[parts_end:pts_end])
        pts = [(pts_raw[i * 2], pts_raw[i * 2 + 1]) for i in range(num_points)]

        rings: list[list[tuple[float, float]]] = []
        for idx, start in enumerate(parts):
            end = parts[idx + 1] if idx + 1 < num_parts else num_points
            rings.append(pts[start:end])

        geometries.append(_rings_to_polygon_geometry(rings))

    if not geometries:
        raise ValueError("Shapefile 未包含任何有效要素")

    fields, records = _read_dbf(ext_map[".dbf"], ext_map.get(".cpg"))
    if len(records) != len(geometries):
        raise ValueError("Shapefile 几何记录数与属性表记录数不一致")

    warnings: list[str] = []
    crs_obj: CRS | None = None
    prj_path = ext_map.get(".prj")
    if prj_path is not None:
        prj_text = prj_path.read_text(encoding="utf-8", errors="ignore").strip()
        if prj_text:
            try:
                crs_obj = CRS.from_user_input(prj_text)
            except Exception as exc:
                raise ValueError("Shapefile .prj 坐标系定义无法识别") from exc
    if crs_obj is None:
        warnings.append("缺少 .prj 坐标系文件，无法确定坐标系及转换至 EPSG:4326")

    return crs_obj, geometries, records, fields, warnings


def _resolve_field(
    fields: list[str],
    explicit: Any,
    candidates: set[str],
    label: str,
) -> tuple[str | None, bool, str | None]:
    if explicit is not None:
        if not isinstance(explicit, str) or explicit not in fields:
            raise ValueError(f"指定的{label}字段不存在")
        return explicit, False, None

    matched = [f for f in fields if f.strip().lower() in candidates]
    if len(matched) == 1:
        return matched[0], False, None
    if len(matched) > 1:
        return None, True, f"存在多个候选{label}字段，请手动确认"
    return None, True, None


def _normalize_hex_color(val: Any) -> tuple[str | None, bool]:
    if val is None:
        return None, False
    if not isinstance(val, str):
        return None, True
    text = val.strip()
    if text == "":
        return None, False
    m6 = _HEX_6_RE.match(text)
    if m6:
        return f"#{m6.group(1).upper()}", False
    m3 = _HEX_3_RE.match(text)
    if m3:
        expanded = "".join(ch * 2 for ch in m3.group(1).upper())
        return f"#{expanded}", False
    return None, True


def _is_missing_code(val: Any) -> bool:
    if val is None or isinstance(val, bool):
        return True
    if isinstance(val, str) and val.strip() == "":
        return True
    return False


def _transform_to_4326(
    geometries: list[Polygon | MultiPolygon],
    crs_obj: CRS | None,
) -> list[Polygon | MultiPolygon] | None:
    if crs_obj is None:
        return None
    epsg = crs_obj.to_epsg()
    if epsg == 4326:
        return [_orient_geometry(g) for g in geometries]

    transformer = Transformer.from_crs(crs_obj, "EPSG:4326", always_xy=True)
    transformed: list[Polygon | MultiPolygon] = []
    for g in geometries:
        tg = shapely_transform(transformer.transform, g)
        if not isinstance(tg, (Polygon, MultiPolygon)) or tg.is_empty or not tg.is_valid:
            raise ValueError("坐标转换后出现无效多边形几何")
        transformed.append(_orient_geometry(tg))
    return transformed


def _has_holes(geometries: list[Polygon | MultiPolygon]) -> bool:
    for g in geometries:
        if isinstance(g, Polygon) and len(g.interiors) > 0:
            return True
        if isinstance(g, MultiPolygon) and any(len(p.interiors) > 0 for p in g.geoms):
            return True
    return False


def _load_vector(
    files: list[pathlib.Path],
    options: dict[str, Any] | None,
) -> tuple[
    str,
    str,
    CRS | None,
    list[Polygon | MultiPolygon],
    list[dict[str, Any]],
    list[str],
    list[str],
    dict[str, Any],
]:
    opts, kind = _normalize_options(options)
    max_total_bytes = int(opts.get("maxTotalBytes", MAX_TOTAL_BYTES))
    max_features = int(opts.get("maxFeatures", MAX_FEATURES))
    max_vertices = int(opts.get("maxVertices", MAX_TOTAL_VERTICES))

    fmt, ext_map = _validate_files(files, max_total_bytes)
    if fmt == "geojson":
        crs_obj, geoms, props_list, fields, warnings = _read_geojson(
            ext_map[".geojson" if ".geojson" in ext_map else ".json"],
            max_features,
            max_vertices,
        )
    else:
        crs_obj, geoms, props_list, fields, warnings = _read_shapefile(
            ext_map,
            max_features,
            max_vertices,
        )

    return fmt, kind, crs_obj, geoms, props_list, fields, warnings, opts


def inspect_vector(files: list[pathlib.Path], options: dict[str, Any] | None = None) -> dict[str, Any]:
    """Inspect a GeoJSON FeatureCollection or Shapefile set and return JSON-serializable metadata."""
    fmt, kind, crs_obj, geoms, props_list, fields, warnings, opts = _load_vector(files, options)

    transformed = _transform_to_4326(geoms, crs_obj)
    bounds: list[float] | None = None
    if transformed is not None:
        xs = [b for g in transformed for b in (g.bounds[0], g.bounds[2])]
        ys = [b for g in transformed for b in (g.bounds[1], g.bounds[3])]
        bounds = [round(min(xs), 7), round(min(ys), 7), round(max(xs), 7), round(max(ys), 7)]

    geom_types = sorted({g.geom_type for g in geoms})
    has_holes = _has_holes(geoms)

    code_field: str | None = None
    name_field: str | None = None
    color_field: str | None = None
    needs_code_field = False
    classes: list[dict[str, Any]] = []

    if kind == "classification":
        code_field, code_uncertain, code_warn = _resolve_field(
            fields, opts.get("codeField"), _CODE_FIELD_CANDIDATES, "编码"
        )
        name_field, _, _ = _resolve_field(
            fields, opts.get("nameField"), _NAME_FIELD_CANDIDATES, "名称"
        )
        color_field, _, _ = _resolve_field(
            fields, opts.get("colorField"), _COLOR_FIELD_CANDIDATES, "颜色"
        )

        if code_uncertain or code_field is None:
            needs_code_field = True
            warnings.append(code_warn or "未自动识别到地类编码字段，请在字段列表中选择")
        else:
            class_map: dict[tuple[str, Any], dict[str, Any]] = {}
            str_type_seen: dict[str, set[str]] = {}
            warned_missing_code = False
            warned_bad_color = False
            name_conflict_codes: set[tuple[str, Any]] = set()
            color_conflict_codes: set[tuple[str, Any]] = set()

            for props in props_list:
                raw_code = props.get(code_field)
                if _is_missing_code(raw_code):
                    if not warned_missing_code:
                        warnings.append("存在缺少地类编码的要素，已跳过该要素类别统计")
                        warned_missing_code = True
                    continue

                if isinstance(raw_code, str):
                    code_val: str | int | float = raw_code.strip()
                elif isinstance(raw_code, (int, float)):
                    code_val = raw_code
                else:
                    code_val = str(raw_code)

                key = (type(code_val).__name__, code_val)
                str_type_seen.setdefault(str(code_val), set()).add(type(code_val).__name__)

                raw_name = props.get(name_field) if name_field else None
                name_val = str(raw_name).strip() if raw_name is not None and str(raw_name).strip() != "" else None

                raw_color = props.get(color_field) if color_field else None
                color_val, bad_color = _normalize_hex_color(raw_color)
                if bad_color and not warned_bad_color:
                    warnings.append("存在无效颜色值，已忽略无效颜色（不以颜色推断地类）")
                    warned_bad_color = True

                if key not in class_map:
                    class_map[key] = {
                        "code": code_val,
                        "name": name_val,
                        "color": color_val,
                        "count": 1,
                        "status": "ok",
                    }
                else:
                    entry = class_map[key]
                    entry["count"] += 1
                    if name_val is not None:
                        if entry["name"] is None:
                            entry["name"] = name_val
                        elif entry["name"] != name_val:
                            entry["status"] = "pending"
                            if key not in name_conflict_codes:
                                name_conflict_codes.add(key)
                                warnings.append(f"编码 {code_val!r} 对应多个不同名称，存在命名冲突")
                    if color_val is not None:
                        if entry["color"] is None:
                            entry["color"] = color_val
                        elif entry["color"] != color_val:
                            entry["status"] = "pending"
                            if key not in color_conflict_codes:
                                color_conflict_codes.add(key)
                                warnings.append(f"编码 {code_val!r} 对应多个不同颜色，存在色值冲突")

            for code_str, types in str_type_seen.items():
                if len(types) > 1:
                    warnings.append(f"编码 {code_str!r} 同时存在数值与文本类型，存在类型冲突")

            classes = list(class_map.values())
    else:
        if opts.get("nameField") is not None:
            name_field, _, _ = _resolve_field(
                fields, opts.get("nameField"), _NAME_FIELD_CANDIDATES, "名称"
            )

    return {
        "format": fmt,
        "kind": kind,
        "crs": _format_crs(crs_obj),
        "bounds": bounds,
        "classes": classes,
        "fields": fields,
        "needsCodeField": needs_code_field,
        "codeField": code_field,
        "nameField": name_field,
        "colorField": color_field,
        "featureCount": len(geoms),
        "geometryTypes": geom_types,
        "hasHoles": has_holes,
        "warnings": warnings,
    }


def read_features(files: list[pathlib.Path], options: dict[str, Any] | None = None) -> dict[str, Any]:
    """Read vector features as an EPSG:4326 GeoJSON FeatureCollection with safe properties only."""
    _, kind, crs_obj, geoms, props_list, fields, _, opts = _load_vector(files, options)
    transformed = _transform_to_4326(geoms, crs_obj)
    if transformed is None:
        raise ValueError("缺少坐标系定义，无法转换为 EPSG:4326")

    code_field: str | None = None
    name_field: str | None = None
    color_field: str | None = None

    if kind == "classification":
        code_field, code_uncertain, _ = _resolve_field(
            fields, opts.get("codeField"), _CODE_FIELD_CANDIDATES, "编码"
        )
        if code_uncertain or code_field is None:
            raise ValueError("未能确定地类编码字段，请指定 codeField")
        name_field, _, _ = _resolve_field(
            fields, opts.get("nameField"), _NAME_FIELD_CANDIDATES, "名称"
        )
        color_field, _, _ = _resolve_field(
            fields, opts.get("colorField"), _COLOR_FIELD_CANDIDATES, "颜色"
        )
    else:
        name_field, _, _ = _resolve_field(
            fields, opts.get("nameField"), _NAME_FIELD_CANDIDATES, "名称"
        )

    out_features: list[dict[str, Any]] = []
    for idx, (geom, props) in enumerate(zip(transformed, props_list)):
        code_val: Any = None
        if code_field is not None:
            raw_code = props.get(code_field)
            if not _is_missing_code(raw_code):
                if isinstance(raw_code, str):
                    code_val = raw_code.strip()
                elif isinstance(raw_code, (int, float)):
                    code_val = raw_code
                else:
                    code_val = str(raw_code)

        raw_name = props.get(name_field) if name_field else None
        name_val = str(raw_name).strip() if raw_name is not None and str(raw_name).strip() != "" else None

        raw_color = props.get(color_field) if color_field else None
        color_val, _ = _normalize_hex_color(raw_color)

        out_features.append(
            {
                "type": "Feature",
                "geometry": mapping(geom),
                "properties": {
                    "id": idx,
                    "code": code_val,
                    "name": name_val,
                    "color": color_val,
                },
            }
        )

    return {
        "type": "FeatureCollection",
        "features": out_features,
    }
