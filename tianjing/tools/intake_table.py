import csv
import io
import pathlib
import re
import xml.etree.ElementTree as ET
import zipfile

MAX_FILE_BYTES = 10 * 1024 * 1024
MAX_ZIP_UNCOMPRESSED_BYTES = 50 * 1024 * 1024
MAX_ZIP_ENTRIES = 500
MAX_PREVIEW_ROWS = 10
MAX_COLS = 256

SUPPORTED_KINDS = {"dictionary", "accuracy", "statistics", "metrics", "report"}
COLOR_RE = re.compile(r"^#[0-9A-Fa-f]{6}$")
YEAR_RE = re.compile(r"^\d{4}$")
CELL_REF_RE = re.compile(r"^([A-Za-z]+)\d+$")
ZERO_PAD_FMT_RE = re.compile(r"^0+$")

HEADER_ALIASES = {
    "code": {"原码", "code", "类别代码", "地类代码", "原始编码"},
    "name": {"类别名", "类别名称", "name", "地类名称", "原类别名"},
    "color": {"颜色", "color", "图例颜色"},
    "year": {"年份", "year"},
    "parent": {"父类", "parent"},
    "status": {"状态", "status"},
}

DICTIONARY_TEMPLATE = {
    "requiredHeaders": ["原码(code)", "类别名(name)"],
    "optionalHeaders": ["颜色(color, #RRGGBB)", "年份(year, 4位数字)", "父类(parent)", "状态(status)"],
    "notes": "原码按文本保留前导零与0值，允许同码不同年，禁止同年重复或名称/颜色冲突。",
}


def _validate_files(files: list[pathlib.Path]) -> pathlib.Path:
    if not isinstance(files, list) or len(files) != 1:
        raise ValueError("请提供单个已暂存的本地表格或报告文件")
    target = files[0]
    if not isinstance(target, pathlib.Path):
        raise ValueError("文件参数必须为 pathlib.Path 对象")
    if not target.exists() or not target.is_file():
        raise ValueError("目标文件不存在或不可读取")
    if target.stat().st_size <= 0:
        raise ValueError("目标文件为空")
    if target.stat().st_size > MAX_FILE_BYTES:
        raise ValueError("目标文件超过 10 MiB 大小上限")
    return target


def _check_zip_safety(path: pathlib.Path, expected_prefix: str) -> zipfile.ZipFile:
    with path.open("rb") as f:
        magic = f.read(4)
    if magic != b"PK\x03\x04":
        raise ValueError("文件格式与扩展名不匹配，疑似伪装格式")

    try:
        zf = zipfile.ZipFile(path, "r")
    except zipfile.BadZipFile as exc:
        raise ValueError("压缩包结构损坏，无法解析") from exc

    infos = zf.infolist()
    if len(infos) > MAX_ZIP_ENTRIES:
        zf.close()
        raise ValueError("压缩包条目数量超过安全上限")

    total_size = sum(info.file_size for info in infos)
    if total_size > MAX_ZIP_UNCOMPRESSED_BYTES:
        zf.close()
        raise ValueError("解压后体积超过 50 MiB 安全上限")

    names = [info.filename for info in infos]
    if "[Content_Types].xml" not in names or not any(n.startswith(expected_prefix) for n in names):
        zf.close()
        raise ValueError("缺少必要的办公文档结构，疑似伪装格式")

    for name in names:
        lower = name.lower()
        if "vbaproject.bin" in lower or lower.endswith(".bin"):
            zf.close()
            raise ValueError("检测到宏定义文件，出于安全策略已拒绝")
        if "externallinks" in lower:
            zf.close()
            raise ValueError("检测到外部链接，出于安全策略已拒绝")
        if lower.endswith(".rels"):
            rel_data = zf.read(name).decode("utf-8", errors="replace")
            if 'TargetMode="External"' in rel_data:
                zf.close()
                raise ValueError("检测到外部关系链接，出于安全策略已拒绝")

    return zf


def _read_csv_rows(path: pathlib.Path) -> list[list[str]]:
    raw = path.read_bytes()
    if b"\x00" in raw:
        raise ValueError("CSV 文件包含非法二进制空字节，疑似伪装格式")
    text = None
    for enc in ("utf-8-sig", "gb18030"):
        try:
            text = raw.decode(enc)
            break
        except UnicodeDecodeError:
            continue
    if text is None:
        raise ValueError("CSV 文件编码无效，仅支持 UTF-8 或 GB18030")

    reader = csv.reader(io.StringIO(text))
    rows = [row for row in reader if any(cell.strip() != "" for cell in row)]
    if not rows:
        raise ValueError("CSV 文件内容为空")
    return rows


def _col_index_from_ref(ref: str) -> int | None:
    m = CELL_REF_RE.match(ref.strip())
    if not m:
        return None
    idx = 0
    for ch in m.group(1).upper():
        idx = idx * 26 + (ord(ch) - ord("A") + 1)
    return idx - 1


def _load_zero_pad_styles(zf: zipfile.ZipFile) -> dict[int, int]:
    if "xl/styles.xml" not in zf.namelist():
        return {}
    styles_root = ET.fromstring(zf.read("xl/styles.xml"))
    num_fmts: dict[str, str] = {}
    for el in styles_root.iter():
        if el.tag.endswith("}numFmt") or el.tag == "numFmt":
            fmt_id = el.attrib.get("numFmtId")
            fmt_code = el.attrib.get("formatCode", "")
            if fmt_id is not None:
                num_fmts[fmt_id] = fmt_code

    xf_pad: dict[int, int] = {}
    for el in styles_root.iter():
        if el.tag.endswith("}cellXfs") or el.tag == "cellXfs":
            for xf_idx, xf in enumerate(el):
                fmt_id = xf.attrib.get("numFmtId")
                if fmt_id and fmt_id in num_fmts and ZERO_PAD_FMT_RE.match(num_fmts[fmt_id]):
                    xf_pad[xf_idx] = len(num_fmts[fmt_id])
            break
    return xf_pad


def _read_xlsx_rows(path: pathlib.Path) -> tuple[list[list[str]], list[str]]:
    zf = _check_zip_safety(path, "xl/")
    try:
        shared_strings: list[str] = []
        if "xl/sharedStrings.xml" in zf.namelist():
            sst_root = ET.fromstring(zf.read("xl/sharedStrings.xml"))
            for si in sst_root:
                parts = [t.text or "" for t in si.iter() if t.tag.endswith("}t") or t.tag == "t"]
                shared_strings.append("".join(parts))

        xf_pad = _load_zero_pad_styles(zf)

        sheet_names = sorted(
            n for n in zf.namelist() if n.startswith("xl/worksheets/sheet") and n.endswith(".xml")
        )
        if not sheet_names:
            raise ValueError("XLSX 文件缺少工作表")

        warnings: list[str] = []
        if len(sheet_names) > 1:
            warnings.append(f"检测到 {len(sheet_names)} 个工作表，当前仅读取首个工作表")

        ws_root = ET.fromstring(zf.read(sheet_names[0]))
        rows: list[list[str]] = []
        for row_el in ws_root.iter():
            if not (row_el.tag.endswith("}row") or row_el.tag == "row"):
                continue
            row_vals: list[str] = []
            for cell in row_el:
                if not (cell.tag.endswith("}c") or cell.tag == "c"):
                    continue
                for child in cell:
                    if child.tag.endswith("}f") or child.tag == "f":
                        raise ValueError("检测到工作表公式，出于安全策略已拒绝")
                ref = cell.attrib.get("r", "")
                col_idx = _col_index_from_ref(ref) if ref else len(row_vals)
                if col_idx is None:
                    col_idx = len(row_vals)
                if col_idx >= MAX_COLS:
                    raise ValueError("表格列数超过安全上限")
                while len(row_vals) <= col_idx:
                    row_vals.append("")

                ctype = cell.attrib.get("t", "")
                s_attr = cell.attrib.get("s", "")
                val_text = ""
                for child in cell:
                    if child.tag.endswith("}v") or child.tag == "v":
                        val_text = child.text or ""
                    elif child.tag.endswith("}is") or child.tag == "is":
                        val_text = "".join(
                            t.text or "" for t in child.iter() if t.tag.endswith("}t") or t.tag == "t"
                        )
                if ctype == "s" and val_text != "":
                    idx = int(val_text)
                    row_vals[col_idx] = shared_strings[idx] if 0 <= idx < len(shared_strings) else ""
                else:
                    if ctype in ("", "n") and s_attr.isdigit() and int(s_attr) in xf_pad and val_text.isdigit():
                        val_text = val_text.zfill(xf_pad[int(s_attr)])
                    row_vals[col_idx] = val_text
            if any(v.strip() != "" for v in row_vals):
                rows.append(row_vals)
        if not rows:
            raise ValueError("XLSX 工作表内容为空")
        return rows, warnings
    except ET.ParseError as exc:
        raise ValueError("XLSX XML 结构损坏，无法解析") from exc
    finally:
        zf.close()


def _normalize_header(header: str) -> str | None:
    cleaned = header.strip().lower()
    for canonical, aliases in HEADER_ALIASES.items():
        if cleaned in {a.lower() for a in aliases}:
            return canonical
    return None


def _parse_dictionary(rows: list[list[str]]) -> tuple[list[dict], list[str]]:
    if len(rows) < 2:
        raise ValueError("类别对照表缺少数据行")

    headers = rows[0]
    col_map: dict[str, int] = {}
    for idx, h in enumerate(headers):
        canonical = _normalize_header(h)
        if canonical:
            if canonical in col_map:
                raise ValueError("检测到重复或同义表头")
            col_map[canonical] = idx

    if "code" not in col_map or "name" not in col_map:
        raise ValueError("类别对照表缺少必需表头：原码(code) 或 类别名(name)")

    classes: list[dict] = []
    seen: dict[tuple[str, int | None], tuple[str, str | None]] = {}
    warnings: list[str] = []
    has_missing_year = False

    for r_idx, row in enumerate(rows[1:], start=2):
        def get_col(key: str) -> str | None:
            if key not in col_map:
                return None
            pos = col_map[key]
            return row[pos].strip() if pos < len(row) else ""

        code = get_col("code")
        name = get_col("name")
        if code is None or code == "":
            raise ValueError(f"第 {r_idx} 行原码不能为空")
        if name is None or name == "":
            raise ValueError(f"第 {r_idx} 行类别名不能为空")

        color_raw = get_col("color")
        color: str | None = None
        if color_raw:
            if not COLOR_RE.match(color_raw):
                raise ValueError(f"第 {r_idx} 行颜色格式无效，须为 #RRGGBB")
            color = color_raw.upper()

        year_raw = get_col("year")
        year: int | None = None
        if year_raw:
            if not YEAR_RE.match(year_raw):
                raise ValueError(f"第 {r_idx} 行年份格式无效，须为四位数字")
            year = int(year_raw)
            if year < 1000 or year > 9999:
                raise ValueError(f"第 {r_idx} 行年份超出有效范围（1000-9999）")
        else:
            has_missing_year = True

        parent = get_col("parent") or None
        status = get_col("status") or None

        key = (code, year)
        if key in seen:
            prev_name, prev_color = seen[key]
            if prev_name != name or prev_color != color:
                raise ValueError(f"第 {r_idx} 行存在同码同年名称或颜色冲突")
            raise ValueError(f"第 {r_idx} 行存在同码同年重复定义")
        seen[key] = (name, color)

        classes.append(
            {
                "code": code,
                "name": name,
                "color": color,
                "count": None,
                "year": year,
                "parent": parent,
                "status": status,
            }
        )

    if has_missing_year:
        warnings.append("部分或全部类别未指定年份，当前仅作待指定年份处理，不假定适用所有年份")

    return classes, warnings


def _inspect_report(path: pathlib.Path, ext: str) -> dict:
    size_bytes = path.stat().st_size
    if ext == ".pdf":
        with path.open("rb") as f:
            header = f.read(5)
        if header != b"%PDF-":
            raise ValueError("PDF 文件头无效，疑似伪装格式")
        return {
            "format": "pdf",
            "crs": None,
            "bounds": None,
            "classes": [],
            "warnings": [],
            "meta": {
                "fileName": path.name,
                "sizeBytes": size_bytes,
            },
        }

    if ext == ".docx":
        zf = _check_zip_safety(path, "word/")
        try:
            para_count = 0
            if "word/document.xml" in zf.namelist():
                doc_root = ET.fromstring(zf.read("word/document.xml"))
                para_count = sum(1 for el in doc_root.iter() if el.tag.endswith("}p") or el.tag == "p")
            return {
                "format": "docx",
                "crs": None,
                "bounds": None,
                "classes": [],
                "warnings": [],
                "meta": {
                    "fileName": path.name,
                    "sizeBytes": size_bytes,
                    "paragraphCount": para_count,
                },
            }
        except ET.ParseError as exc:
            raise ValueError("DOCX 文档结构损坏，无法解析") from exc
        finally:
            zf.close()

    raise ValueError("报告仅支持 PDF 或 DOCX 格式")


def inspect_table(files: list[pathlib.Path], options: dict) -> dict:
    if not isinstance(options, dict):
        raise ValueError("options 参数必须为字典")
    kind = options.get("kind")
    if kind not in SUPPORTED_KINDS:
        raise ValueError("不支持的识别类型 kind")

    target = _validate_files(files)
    ext = target.suffix.lower()

    if kind == "report":
        return _inspect_report(target, ext)

    extra_warnings: list[str] = []
    if ext == ".csv":
        fmt = "csv"
        rows = _read_csv_rows(target)
    elif ext == ".xlsx":
        fmt = "xlsx"
        rows, extra_warnings = _read_xlsx_rows(target)
    else:
        raise ValueError("表格识别仅支持 CSV 或 XLSX 格式")

    if kind == "dictionary":
        classes, warnings = _parse_dictionary(rows)
        return {
            "format": fmt,
            "crs": None,
            "bounds": None,
            "classes": classes,
            "warnings": extra_warnings + warnings,
            "template": DICTIONARY_TEMPLATE,
        }

    headers = rows[0]
    data_rows = rows[1:]
    return {
        "format": fmt,
        "crs": None,
        "bounds": None,
        "classes": [],
        "warnings": extra_warnings,
        "headers": headers,
        "previewRows": data_rows[:MAX_PREVIEW_ROWS],
        "rowCount": len(data_rows),
    }
