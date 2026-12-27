#!/usr/bin/env python3
"""
Local flat-directory raster & ENVI classification inspector (06A).

Constraints:
- Strictly read-only; returns JSON-serializable dict.
- Chinese ValueError messages never leak local filesystem paths.
- Never defaults code 0 to invalid; never infers land-use category from color.
"""

from __future__ import annotations

import pathlib
import re
from typing import Any

import numpy as np
import rasterio
from rasterio.warp import transform_bounds
from rasterio.windows import Window

MAX_FILE_BYTES = 3 * 1024 * 1024 * 1024  # 3 GiB
MAX_HDR_BYTES = 1 * 1024 * 1024  # 1 MiB
MAX_IMAGERY_DIM = 50_000
MAX_IMAGERY_PIXELS = 500_000_000  # Supports RPC.tif 16114x16578 (~267M) metadata-only
MAX_DIM = 40_000
MAX_PIXELS = 250_000_000
MAX_UNIQUE_CLASSES = 64
CHUNK_ROWS = 1024

TIFF_MAGICS = (b"II*\x00", b"MM\x00*", b"II+\x00", b"MM\x00+")
INT_DTYPES = {"uint8", "int8", "uint16", "int16", "uint32", "int32"}
PENDING_NAME_MARKERS = ("unclassified", "new class", "未分类", "mask", "掩膜", "nodata", "无效", "待确认")


def _is_tiff_magic(path: pathlib.Path) -> bool:
    with path.open("rb") as f:
        head = f.read(4)
    return head in TIFF_MAGICS


def _safe_bounds_4326(ds: rasterio.DatasetReader) -> list[float] | None:
    if ds.crs is None:
        return None
    try:
        w, s, e, n = transform_bounds(ds.crs, "EPSG:4326", *ds.bounds, densify_pts=21)
        vals = [float(w), float(s), float(e), float(n)]
        if all(np.isfinite(vals)):
            return vals
    except Exception:
        return None
    return None


def _decode_text(path: pathlib.Path) -> str:
    raw = path.read_bytes()
    for enc in ("utf-8", "gb18030", "latin-1"):
        try:
            return raw.decode(enc)
        except UnicodeDecodeError:
            continue
    raise ValueError(f"头文件 {path.name} 编码无法识别")


def _parse_envi_hdr(hdr_path: pathlib.Path) -> dict[str, Any]:
    if hdr_path.stat().st_size > MAX_HDR_BYTES:
        raise ValueError(f"头文件 {hdr_path.name} 超过 1 MiB 大小上限")
    text = _decode_text(hdr_path)
    if not text.lstrip().upper().startswith("ENVI"):
        raise ValueError(f"头文件 {hdr_path.name} 不是有效的 ENVI 头文件")

    # Join brace-delimited multi-line values
    fields: dict[str, str] = {}
    lines = text.splitlines()
    i = 0
    while i < len(lines):
        line = lines[i].strip()
        if not line or line.startswith(";"):
            i += 1
            continue
        if "=" in line:
            k, v = line.split("=", 1)
            key = k.strip().lower()
            val = v.strip()
            while val.startswith("{") and "}" not in val and i + 1 < len(lines):
                i += 1
                val += " " + lines[i].strip()
            fields[key] = val
        i += 1

    def parse_brace_list_preserve_empty(raw_val: str | None) -> list[str]:
        if not raw_val:
            return []
        inner = raw_val.strip()
        if inner.startswith("{") and inner.endswith("}"):
            inner = inner[1:-1]
        if inner == "":
            return []
        return [item.strip() for item in inner.split(",")]

    raw_names = parse_brace_list_preserve_empty(fields.get("class names"))
    class_names: dict[int, str | None] = {
        idx: (name if name != "" else None) for idx, name in enumerate(raw_names)
    }

    lookup_tokens = [x for x in parse_brace_list_preserve_empty(fields.get("class lookup")) if x != ""]
    colors: dict[int, str | None] = {}
    for idx in range(len(lookup_tokens) // 3):
        t0, t1, t2 = lookup_tokens[idx * 3 : idx * 3 + 3]
        if all(re.fullmatch(r"-?\d+", t) for t in (t0, t1, t2)):
            r, g, b = int(t0), int(t1), int(t2)
            if 0 <= r <= 255 and 0 <= g <= 255 and 0 <= b <= 255:
                colors[idx] = f"#{r:02X}{g:02X}{b:02X}"
                continue
        colors[idx] = None

    data_ignore: int | float | None = None
    if "data ignore value" in fields:
        try:
            raw_ig = float(fields["data ignore value"])
            if np.isfinite(raw_ig):
                data_ignore = int(raw_ig) if raw_ig.is_integer() else raw_ig
        except ValueError:
            pass

    return {
        "bands": fields.get("bands", "?"),
        "class_names": class_names,
        "class_colors": colors,
        "data_ignore": data_ignore,
        "declared_classes_count": int(fields["classes"]) if fields.get("classes", "").isdigit() else len(raw_names),
    }


def _validate_staged_files(files: list[pathlib.Path]) -> list[pathlib.Path]:
    if not isinstance(files, list) or len(files) == 0:
        raise ValueError("未提供任何本地文件")
    resolved: list[pathlib.Path] = []
    parents: set[pathlib.Path] = set()
    names: set[str] = set()
    for item in files:
        if not isinstance(item, pathlib.Path):
            item = pathlib.Path(item)
        if not item.name or ".." in item.parts:
            raise ValueError("存在非法文件名")
        if not item.exists() or not item.is_file():
            raise ValueError(f"文件 {item.name} 不存在或不是常规文件")
        if item.stat().st_size > MAX_FILE_BYTES:
            raise ValueError(f"文件 {item.name} 超过 3 GiB 大小上限")
        parents.add(item.parent.resolve())
        if item.name in names:
            raise ValueError(f"存在重复文件名：{item.name}")
        names.add(item.name)
        resolved.append(item)
    if len(parents) != 1:
        raise ValueError("所有文件必须位于同一扁平目录下")
    return resolved


def _is_pending_name(name: str | None) -> bool:
    if name is None or not name.strip():
        return True
    lower = name.strip().lower()
    return any(m in lower for m in PENDING_NAME_MARKERS)


def _envi_base(path):
    # Decimal coordinates in an extensionless scene ID are part of its name.
    return re.sub(r"\.(dat|img|bsq|bil|bip)$", "", path.name, flags=re.I)


def _xml_metadata(path, warnings):
    # Some GF XML files have invalid characters in unrelated element names.
    # Read only bounded literal text fields, without XML entities or external references.
    if not path:
        return {}
    if path.stat().st_size > 2**20:
        warnings.append("XML 超过 1 MiB，跳过元数据提取")
        return {}
    text = _decode_text(path)
    result = {}
    for field, aliases in {
        "platform": ("卫星编号", "SatelliteID", "Satellite"),
        "sensor": ("传感器编号", "SensorID", "Sensor"),
        "time": ("中心成像时间", "CenterTime", "AcquisitionTime", "开始成像时间", "StartTime"),
        "level": ("产品级别", "ProductLevel"),
        "cloud": ("云量百分比", "CloudPercent", "CloudCover"),
    }.items():
        for alias in aliases:
            match = re.search(fr"<{alias}>\s*([^<>&/\\]{{1,100}})</{alias}>", text, re.I)
            if match and match[1].strip():
                result[field] = match[1].strip()
                break
    return result


def satellite_metadata(ds, options, warnings, xml=None):
    meta = _xml_metadata(xml, warnings)
    from datetime import date
    tags = {}
    for domain in (None, "ENVI", "IMAGERY", "IMAGE_STRUCTURE"):
        for key, raw in ds.tags(ns=domain).items():
            value = str(raw).strip(" {}").strip()
            if len(value) <= 120 and not re.search(r"[\\/]|://", value) and value.lower() not in ("unknown", "none", "n/a"):
                tags[re.sub("[^a-z0-9]", "", key.lower())] = value

    def field(*keys):
        return next((tags[k] for k in keys if tags.get(k)), None)

    name = pathlib.Path(options.get("originalName") or ds.name).name.upper()
    def _clean_meta_val(v: Any) -> str | None:
        if v is None:
            return None
        s = str(v).strip()
        if not s or s.lower() in ("unknown", "none", "n/a", "null", "-", "--"):
            return None
        return s

    platform = field("satelliteid", "satellite", "spacecraftid", "platform") or _clean_meta_val(meta.get("platform"))
    sensor = field("sensortype", "sensorid", "sensor", "instrument") or _clean_meta_val(meta.get("sensor"))
    code = re.match(r"^(GF[0-9]+[A-Z]?|ZY[0-9]+|S2[ABC]|LC0[89])[_-]([A-Z0-9]+)", name)
    if code and not platform:
        platform = code[1] + "（文件名推测）"
    if code and not sensor and re.match(r"^(WFV|PMS|MUX|MSS|MSI)", code[2]):
        sensor = code[2] + "（文件名推测）"
    captured = field("acquisitiontime", "acquisitiondatetime", "acquisitiondate", "dateacquired",
                     "imagingdate", "sensingtime", "scenecentertime", "datetimeoriginal")
    detected = source = None
    for raw, basis in ((captured, "影像元数据"), (meta.get("time"), "配套 XML"), (name if code else "", "文件名推测")):
        match = re.search(r"(?<![0-9])((?:19|20)[0-9]{2})[-:/]?([01][0-9])[-:/]?([0-3][0-9])(?![0-9])", raw or "")
        if match:
            try:
                detected = date(*map(int, match.groups())).isoformat()
                source = basis
                captured = raw
                break
            except ValueError:
                continue
    scene = re.match(r"^GF\d+[A-Z]?_[A-Z0-9]+_([EW])(\d{1,3}(?:\.\d+)?)_([NS])(\d{1,2}(?:\.\d+)?)_\d{8}_(L\d[A-Z])([0-9]+)(?=$|[._-])", name)
    extra = {}
    if scene and float(scene[2]) <= 180 and float(scene[4]) <= 90:
        extra = {"sceneLocation": f"{scene[1]}{scene[2]}，{scene[3]}{scene[4]}",
                 "productLevel": scene[5], "productNumber": scene[6]}
        if not sensor:
            sensor = code[2] + "（文件名推测）"
    manual = options.get("acquisitionDate")
    opt_year = options.get("year")
    if detected and ((manual and manual != detected) or (opt_year not in (None, "") and str(opt_year) != detected[:4])):
        warnings.append(f"识别的成像日期 {detected} 与填写信息不一致，请核对监测年份和采集日期。")
    cloud = field("cloudcover", "cloudcoverpercentage", "cloudamount") or meta.get("cloud")
    if cloud and re.fullmatch(r"[0-9]+(?:[.][0-9]+)?%?", cloud) and float(cloud.rstrip("%")) <= 100:
        cloud = cloud.rstrip("%") + "%"
    else:
        cloud = None
    return {**extra, "platform": platform, "sensor": sensor, "imagingDate": detected, "dateSource": source,
            "acquisitionDate": manual or detected, "cloudCover": cloud,
            "processingVersion": field("processingversion","processinglevel","productlevel") or meta.get("level"),
            "captureTime": captured if source in ("影像元数据", "配套 XML") and captured != detected else None}


def inspect_raster(files: list[pathlib.Path], options: dict[str, Any]) -> dict[str, Any]:
    staged = _validate_staged_files(files)
    if not isinstance(options, dict):
        raise ValueError("options 必须为字典对象")
    kind = options.get("kind")
    if kind not in ("imagery", "classification"):
        raise ValueError("不支持的栅格检查类型，仅支持 imagery 或 classification")

    raw_max = int(options.get("max_unique_classes", MAX_UNIQUE_CLASSES))
    max_unique = min(MAX_UNIQUE_CLASSES, max(1, raw_max))
    explicit_masks = set(options.get("mask_values") or [])
    warnings: list[str] = []

    xml = None
    if kind == "imagery":
        images = [p for p in staged if p.suffix.lower() in (".tiff", ".tif", ".jp2")]
        if len(images) > 1:
            raise ValueError("检测到多景影像，请选择本次要导入的一景")
        if images:
            image = images[0]
            allowed = {image.stem.lower() + ext for ext in (".xml", ".rpb", ".hdr", ".jpg", "_thumb.jpg", ".xml.bak")}
            allowed.add(image.name.lower() + ".enp")
            if any(p != image and p.name.lower() not in allowed for p in staged):
                raise ValueError("所选文件包含其他影像或不同名配套文件")
            xml = next((p for p in staged if p.suffix.lower() == ".xml"), None)
            staged = [image]
    headers = [p for p in staged if p.suffix.lower() == ".hdr"]
    if len(staged) == 1 and headers:
        meta = _parse_envi_hdr(headers[0])
        raise ValueError(f"仅选择了 {meta['bands']} 波段 ENVI 头文件，缺少像元。请同时选择同名 .dat、.img 或无扩展名数据文件。多波段请选择遥感影像；只读类别名称请选择类别字典。")

    if kind == "imagery":
        if len(staged) == 1 and staged[0].suffix.lower() in (".tif", ".tiff"):
            tif_path = staged[0]
            driver = "GTiff"
            if not _is_tiff_magic(tif_path):
                raise ValueError(f"文件 {tif_path.name} 不是有效的 GeoTIFF（文件头校验失败）")
        elif len(staged) == 1 and staged[0].suffix.lower() in (".jp2", ".img"):
            tif_path = staged[0]
            driver = "HFA" if tif_path.suffix.lower() == ".img" else "JP2OpenJPEG"
        elif len(headers) == 1 and len(staged) in (2, 3):
            non_hdr = [p for p in staged if p != headers[0]]
            xml_cands = [p for p in non_hdr if p.suffix.lower() == ".xml"]
            data_cands = [p for p in non_hdr if p.suffix.lower() != ".xml"]
            if len(data_cands) != 1 or len(xml_cands) > 1:
                raise ValueError("请选择单个 GeoTIFF 或 ENVI 影像与同名 .hdr")
            tif_path = data_cands[0]
            if _envi_base(tif_path) != headers[0].stem and headers[0].name.lower() != tif_path.name.lower() + ".hdr":
                raise ValueError("ENVI 影像需同名数据文件与 .hdr")
            if xml_cands:
                x = xml_cands[0]
                if x.stem.lower() not in (_envi_base(tif_path).lower(), tif_path.name.lower()):
                    raise ValueError("所选文件包含其他影像或不同名配套文件")
                xml = x
            _parse_envi_hdr(headers[0])
            driver = "ENVI"
        else:
            raise ValueError("请选择单个 GeoTIFF 或 ENVI 影像与同名 .hdr")
        try:
            with rasterio.open(tif_path, driver=driver) as ds:
                index = options.get("indexType", "")
                if index not in ("", "NDVI", "NDWI", "MNDWI", "EVI", "SAVI", "MSAVI", "MSAVI2", "NDBI", "OTHER"):
                    raise ValueError("未知指数类型")
                if index and (ds.count != 1 or ds.dtypes[0].startswith("complex")):
                    raise ValueError("指数图需要单波段实数栅格，多波段请选普通影像")
                if index and options.get("divisor", 1) not in (1, 100, 1000, 10000):
                    raise ValueError("指数缩放除数无效")
                if ds.width <= 0 or ds.height <= 0 or ds.width > MAX_IMAGERY_DIM or ds.height > MAX_IMAGERY_DIM:
                    raise ValueError(f"影像尺寸超出允许上限（最大 {MAX_IMAGERY_DIM}）")
                if ds.width * ds.height > MAX_IMAGERY_PIXELS:
                    raise ValueError("影像总像元数超出上限")
                crs_str = str(ds.crs) if ds.crs else None
                bounds = _safe_bounds_4326(ds)
                if crs_str is None or ds.transform.is_identity:
                    bounds = None
                    if ds.rpcs is not None:
                        from rasterio.vrt import WarpedVRT
                        with WarpedVRT(ds, src_crs="EPSG:4326", crs="EPSG:3857", rpcs=ds.rpcs) as vrt:
                            bounds = _safe_bounds_4326(vrt)
                        crs_str = "RPC → EPSG:4326"
                        warnings.append("已使用 RPC 定位，未做地形精校，仅供预览。")
                    else:
                        warnings.append("缺少定位信息，仅显示元数据。请用本机自动配套或选择含同名 .rpb 的目录。")
                nodata_val: int | float | None = None
                if ds.nodata is not None:
                    f_nd = float(ds.nodata)
                    if np.isfinite(f_nd):
                        nodata_val = int(f_nd) if f_nd.is_integer() else f_nd
                    else:
                        warnings.append("影像 NoData 为非有限值（NaN/Inf），已置为 null。")
                return {
                    **satellite_metadata(ds, options, warnings, xml),
                    "format": "GeoTIFF" if driver == "GTiff" else driver,
                    "indexType": index, "divisor": options.get("divisor", 1) if index else 1,
                    "crs": crs_str,
                    "bounds": bounds,
                    "width": int(ds.width),
                    "height": int(ds.height),
                    "bandCount": int(ds.count),
                    "dtype": str(ds.dtypes[0]),
                    "nodata": nodata_val,
                    "classes": [],
                    "warnings": warnings,
                }
        except ValueError:
            raise
        except Exception as exc:
            raise ValueError(f"无法读取影像 {tif_path.name}") from exc

    # kind == "classification"
    tifs = [p for p in staged if p.suffix.lower() in (".tif", ".tiff")]
    hdrs = [p for p in staged if p.suffix.lower() == ".hdr"]

    fmt = ""
    data_path: pathlib.Path
    envi_meta: dict[str, Any] | None = None

    if tifs and not hdrs and len(staged) == 1:
        data_path = tifs[0]
        if not _is_tiff_magic(data_path):
            raise ValueError(f"文件 {data_path.name} 不是有效的 GeoTIFF（文件头校验失败）")
        fmt = "GeoTIFF"
    else:
        data_candidates = [
            p for p in staged if p not in hdrs and any(_envi_base(p) == h.stem or h.name.lower() == p.name.lower() + ".hdr" for h in hdrs)
        ]
        if len(data_candidates) != 1:
            raise ValueError("分类文件仅支持单波段 GeoTIFF 或单一 ENVI 数据文件配同名 .hdr")
        data_path = data_candidates[0]
        if _is_tiff_magic(data_path):
            raise ValueError(f"文件 {data_path.name} 实为 TIFF 格式，与 ENVI 扩展名不匹配")
        expected_hdr = next((h for h in hdrs if h.stem == _envi_base(data_path) or h.name.lower() == data_path.name.lower() + ".hdr"), None)
        if expected_hdr is None:
            raise ValueError(f"ENVI 栅格 {data_path.name} 缺少同名 .hdr 头文件")
        envi_meta = _parse_envi_hdr(expected_hdr)
        fmt = "ENVI"

    try:
        with rasterio.open(data_path) as ds:
            expected_driver = "GTiff" if fmt == "GeoTIFF" else "ENVI"
            if ds.driver != expected_driver:
                raise ValueError(f"文件 {data_path.name} 驱动类型（{ds.driver}）与预期（{expected_driver}）不符")
            if ds.count != 1:
                raise ValueError(f"分类栅格必须为单波段，当前为 {ds.count} 波段，请改选遥感影像")
            dtype_str = str(ds.dtypes[0])
            if dtype_str not in INT_DTYPES:
                raise ValueError(f"分类栅格必须为整数类型，当前为 {dtype_str}")
            if ds.width <= 0 or ds.height <= 0 or ds.width > MAX_DIM or ds.height > MAX_DIM:
                raise ValueError(f"分类栅格尺寸超出允许上限（最大 {MAX_DIM}）")
            if ds.width * ds.height > MAX_PIXELS:
                raise ValueError("分类栅格总像元数超出上限")

            crs_str = str(ds.crs) if ds.crs else None
            if crs_str is None or ds.transform.is_identity:
                warnings.append("分类栅格缺少有效空间参考或地理仿射变换，暂不定位地理范围。")
            bounds = _safe_bounds_4326(ds)

            raw_nodata = ds.nodata
            if raw_nodata is None and envi_meta is not None:
                raw_nodata = envi_meta.get("data_ignore")
            nodata_val: int | float | None = None
            if raw_nodata is not None:
                f_nd = float(raw_nodata)
                if np.isfinite(f_nd):
                    nodata_val = int(f_nd) if f_nd.is_integer() else f_nd
                else:
                    warnings.append("分类栅格 NoData 为非有限值（NaN/Inf），已置为 null。")

            palette_colors: dict[int, str | None] = {}
            if fmt == "GeoTIFF":
                try:
                    cmap = ds.colormap(1)
                    if cmap:
                        for code_k, rgba in cmap.items():
                            r, g, b = int(rgba[0]), int(rgba[1]), int(rgba[2])
                            palette_colors[int(code_k)] = f"#{r:02X}{g:02X}{b:02X}"
                except ValueError:
                    pass
            elif envi_meta is not None:
                palette_colors = dict(envi_meta.get("class_colors") or {})

            declared_names: dict[int, str | None] = {}
            if envi_meta is not None:
                declared_names = dict(envi_meta.get("class_names") or {})
            elif ds.driver == "GTiff":
                # Only use explicit code dictionaries or zero-indexed JSON lists.
                import json
                for tags in (ds.tags(), ds.tags(1)):
                    for key, value in tags.items():
                        if key.lower() not in ("category_names", "class_names", "classes") or len(value)>65536:
                            continue
                        try:
                            labels = json.loads(value)
                        except ValueError:
                            continue
                        if isinstance(labels, list):
                            labels = dict(enumerate(labels))
                        if isinstance(labels, dict) and len(labels) <= max_unique:
                            for code, name in labels.items():
                                if re.fullmatch(r"-?[0-9]{1,12}", str(code)) and isinstance(name,str) and name.strip():
                                    declared_names[int(code)] = name.strip()
            if isinstance(options.get("declared_classes"), dict):
                for k, v in options["declared_classes"].items():
                    declared_names[int(k)] = str(v) if v is not None else None

            counts: dict[int, int] = {}
            nodata_count = 0
            mask_count = 0

            for row_off in range(0, ds.height, CHUNK_ROWS):
                win_h = min(CHUNK_ROWS, ds.height - row_off)
                win = Window(0, row_off, ds.width, win_h)
                block = ds.read(1, window=win)
                mask_block = ds.read_masks(1, window=win)

                if nodata_val is not None:
                    is_nd = block == nodata_val
                    nd_here = int(np.count_nonzero(is_nd))
                    nodata_count += nd_here
                else:
                    is_nd = np.zeros(block.shape, dtype=bool)

                is_masked = (~is_nd) & (mask_block == 0)
                if explicit_masks:
                    is_masked = is_masked | ((~is_nd) & np.isin(block, list(explicit_masks)))
                mask_count += int(np.count_nonzero(is_masked))

                valid_vals = block[(~is_nd) & (~is_masked)]
                if valid_vals.size > 0:
                    uniq, cnts = np.unique(valid_vals, return_counts=True)
                    for u_val, c_val in zip(uniq.tolist(), cnts.tolist()):
                        code_int = int(u_val)
                        counts[code_int] = counts.get(code_int, 0) + int(c_val)
                        if len(counts) > max_unique:
                            raise ValueError(f"栅格唯一值数量超过上限 {max_unique}，疑似连续值或非分类成果")

            all_codes = sorted(set(counts.keys()) | set(declared_names.keys()))
            classes: list[dict[str, Any]] = []
            has_pending = False
            has_unnamed = False

            for code_int in all_codes:
                if nodata_val is not None and code_int == nodata_val:
                    continue
                if code_int in explicit_masks:
                    continue
                name = declared_names.get(code_int)
                color = palette_colors.get(code_int)
                cnt = counts.get(code_int, 0)
                pending = _is_pending_name(name)
                if name is None:
                    has_unnamed = True
                if pending:
                    has_pending = True
                classes.append(
                    {
                        "code": code_int,
                        "name": name,
                        "color": color,
                        "count": cnt,
                        "status": "pending" if pending else "ok",
                    }
                )

            if has_unnamed:
                warnings.append("存在未命名的像元编码（name=None），待人工映射确认，不按颜色推断地类。")
            elif has_pending:
                warnings.append("存在未分类或掩膜类别，已标记为待确认。")

            return {
                **satellite_metadata(ds, options, warnings),
                "format": fmt,
                "crs": crs_str,
                "bounds": bounds,
                "width": int(ds.width),
                "height": int(ds.height),
                "bandCount": int(ds.count),
                "dtype": dtype_str,
                "nodata": nodata_val,
                "nodataCount": nodata_count,
                "maskCount": mask_count,
                "classes": classes,
                "warnings": warnings,
            }
    except ValueError:
        raise
    except Exception as exc:
        raise ValueError(f"无法解析分类栅格 {data_path.name}") from exc

def inspect_header_dictionary(path: pathlib.Path) -> dict[str, Any]:
    meta = _parse_envi_hdr(path)
    names = meta["class_names"]
    n = max(len(names), meta["declared_classes_count"])
    if not n or not any(names.values()):
        raise ValueError("此 HDR 没有 class names 类别表。波段名不是地类，请手工添加类别或导入 CSV/XLSX。")
    if n > MAX_UNIQUE_CLASSES:
        raise ValueError(f"类别数量超过 {MAX_UNIQUE_CLASSES} 项上限")
    return {"format": "ENVI HDR", "warnings": ["仅提取声明的类别，未读取像元，不能推断面积或作物是否存在。"],
            "classes": [{"code": i, "name": names.get(i), "color": meta["class_colors"].get(i),
                         "count": None, "status": "pending" if _is_pending_name(names.get(i)) or i == meta["data_ignore"] else "ok"}
                        for i in range(n)]}
