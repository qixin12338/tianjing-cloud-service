"""ENVI 5.6 full toolbox tree & bilingual parameter catalog (Module 1).

Read-only parser for D:\\Harris\\ENVI56:
- resource/templates/envi_toolbox_config.json (folder tree & actions)
- extensions/langcat/envi563_chn/*.cat (fallback 562/561/56_chn) & envi563_eng/*.cat & resource/langcat/*.cat
- extensions/langcat/taskconfig.json (GB18030 JSON task & parameter translations)
- resource/templates/tasks/*.task (240) + custom_code/**/*.task (26)

Exports:
- BUILTIN_TOOLS: 18 built-in offline algorithms (enabled=True, local=True, mode="builtin")
- build_catalog() -> {"tasks": [...], "tree": [...], "summary": {...}}
"""

from __future__ import annotations

import json
import os
from pathlib import Path
import re
from typing import Any

BASE = Path(os.environ.get("TJ_ENVI_HOME") or r"D:\Harris\ENVI56")
TEMPLATES = BASE / "resource/templates/tasks"
CUSTOM_CODE = BASE / "custom_code"
ENGINE = BASE / "IDL88/bin/bin.x86_64/taskengine.exe"
TOOLBOX_CONFIG = BASE / "resource/templates/envi_toolbox_config.json"
LANGCAT_EXT = BASE / "extensions/langcat"
LANGCAT_RES = BASE / "resource/langcat"
TASKCONFIG = LANGCAT_EXT / "taskconfig.json"

CATEGORIES = dict(
    zip(
        (
            "Classification",
            "Raster Operations",
            "ROIs and Vectors",
            "Spectral Tools",
            "Georeferencing and Grids",
            "Convolution Filters",
            "Masking",
            "Subsets",
            "Image Registration",
            "Adaptive Filters",
            "Preprocessing",
            "Raster Series",
            "Transforms",
            "Stretches",
            "Miscellaneous",
            "Change Detection",
            "Atmospheric Corrections",
            "Terrain",
            "Point Clouds",
            "Task Processing",
            "Color Slices",
            "Texture Metrics",
            "Morphological Filters",
            "Mosaics",
            "Feature Extraction",
            "Radar",
        ),
        "分类 栅格操作 ROI与矢量 光谱工具 地理参考与网格 卷积滤波 掩膜 裁剪 配准 自适应滤波 预处理 栅格序列 变换 拉伸 其他 变化检测 大气校正 地形 点云 任务处理 密度分割 纹理 形态学 镶嵌 特征提取 雷达".split(),
    )
)

# Parameter types constructible by the local headless task runner.
PRIMARY_RASTER_NAMES = {
    "INPUT_RASTER",
    "IN_RASTER",
    "RASTER",
}
VECTOR_PARAM_TYPES = {
    "envivector",
    "envivectorarray",
    "enviroiarray",
    "enviroi",
    "envigeojson",
}
RASTER_PARAM_TYPES = {"enviraster"}
RASTER_ARRAY_TYPES = {"envirasterarray", "envirasterseries"}
SCALAR_INT_TYPES = {"uint", "int", "long", "ulong", "long64", "byte"}
SCALAR_FLOAT_TYPES = {"double", "float"}
BOOL_TYPES = {"boolean", "bool"}
TEXT_TYPES = {"string", "envicoordsys", "envispectralindex", "envispectralindexarray", "enviuri", "envivirtualizableuri"}
NUM_LIST_TYPES = {"doublearray", "floatarray", "uintarray", "intarray", "longarray", "ulongarray", "bytearray"}
STR_LIST_TYPES = {"stringarray", "enviuriarray"}

CONSTRUCTIBLE_TYPES = (
    RASTER_PARAM_TYPES
    | VECTOR_PARAM_TYPES
    | SCALAR_INT_TYPES
    | SCALAR_FLOAT_TYPES
    | BOOL_TYPES
    | TEXT_TYPES
    | NUM_LIST_TYPES
    | STR_LIST_TYPES
)

UNSUPPORTED_REQUIRED_TYPES = {
    "envipointcloud",
    "envipointcloudbase",
    "envitiepointset",
    "envimetataskdag",
    "enviexamples",
    "enviclassifier",
    "envitrainer",
    "envispectrallibrary",
    "envitask",
    "envigriddefinition",
    "envistandardrasterspatialref",
    "envistretchparameters",
}

SPECTRAL_INDICES = [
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
]

FILTER_TYPES = [
    "mean",
    "median",
    "gaussian_low",
    "gaussian_high",
    "laplacian",
    "sobel",
    "roberts",
    "directional",
    "erode",
    "dilate",
    "open",
    "close",
]


def _field(
    name: str,
    label: str,
    ftype: str,
    default: Any = None,
    *,
    required: bool = False,
    options: list[str] | None = None,
    description: str = "",
) -> dict[str, Any]:
    item: dict[str, Any] = {
        "name": name,
        "label": label,
        "type": ftype,
        "required": required,
        "default": default,
    }
    if options is not None:
        item["options"] = list(options)
    if description:
        item["description"] = description
    return item


def _make_builtin(
    name: str,
    display: str,
    en: str,
    category: str,
    description: str,
    schema: list[dict[str, Any]],
    *,
    needs_secondary_raster: bool = False,
    needs_vector: bool = False,
) -> dict[str, Any]:
    params_compat: dict[str, Any] = {}
    for f in schema:
        if f["type"] == "select" and f.get("options"):
            params_compat[f["name"]] = list(f["options"])
    return {
        "name": name,
        "display": display,
        "en": en,
        "category": category,
        "folder_path": ["常用内置算法", category],
        "description": description,
        "mode": "builtin",
        "local": True,
        "enabled": True,
        "needs_secondary_raster": needs_secondary_raster,
        "needs_vector": needs_vector,
        "schema": schema,
        "params": params_compat,
    }


BUILTIN_TOOLS: list[dict[str, Any]] = [
    _make_builtin(
        "subset",
        "裁剪与波段组合",
        "Subset & Band Stack",
        "裁剪",
        "按波段索引与像素窗口裁剪当前影像并输出新 GeoTIFF。",
        [
            _field("bands", "波段列表", "band_list", ""),
            _field("window", "裁剪窗口 [x0,y0,w,h]", "text", ""),
        ],
    ),
    _make_builtin(
        "ndvi",
        "归一化植被指数",
        "Normalized Difference Vegetation Index",
        "光谱工具",
        "基于近红外与红光波段计算 NDVI 植被指数。",
        [
            _field("bands", "波段列表（近红外,红）", "band_list", ""),
        ],
    ),
    _make_builtin(
        "gain",
        "增益和偏移",
        "Gain and Offset",
        "预处理",
        "对全波段执行线性增益与偏移变换（y = gain * x + offset）。",
        [
            _field("gain", "增益系数", "number", 1.0),
            _field("offset", "偏移量", "number", 0.0),
        ],
    ),
    _make_builtin(
        "band_math",
        "波段运算",
        "Band Math",
        "光谱工具",
        "使用自定义代数表达式（如 b1..bN）对影像波段进行像元级运算。",
        [
            _field("expression", "运算表达式", "text", "(b4-b3)/(b4+b3)", required=True),
            _field("output_dtype", "输出数据类型", "select", "float32", options=["float32", "uint16", "uint8"]),
        ],
    ),
    _make_builtin(
        "spectral_index",
        "多光谱指数",
        "Spectral Indices",
        "光谱工具",
        "内置 18 种常用植被、水体、建筑、裸土与红边光谱指数计算。",
        [
            _field("index", "指数类型", "select", "NDVI", options=SPECTRAL_INDICES),
            _field("nir_band", "近红外波段号", "integer", 4),
            _field("red_band", "红光波段号", "integer", 3),
            _field("green_band", "绿光波段号", "integer", 2),
            _field("blue_band", "蓝光波段号", "integer", 1),
            _field("swir1_band", "短波红外1波段号", "integer", 5),
            _field("swir2_band", "短波红外2波段号", "integer", 6),
            _field("rededge_band", "红边波段号（NDRE）", "integer", 4),
        ],
    ),
    _make_builtin(
        "radiometric_builtin",
        "多波段辐射定标与表观反射率",
        "Radiometric Calibration & TOA Reflectance",
        "预处理",
        "按增益/偏移与太阳高度角执行辐亮度定标或表观反射率（TOA）转换。",
        [
            _field("mode", "定标模式", "select", "radiance", options=["radiance", "toa_refl"]),
            _field("gains", "波段增益（逗号分隔）", "text", "1"),
            _field("offsets", "波段偏移（逗号分隔）", "text", "0"),
            _field("solar_elevation", "太阳高度角（度）", "number", 45.0),
        ],
    ),
    _make_builtin(
        "dos_atmospheric",
        "暗像元大气校正 DOS",
        "Dark Object Subtraction (DOS)",
        "大气校正",
        "基于分位数暗像元估算程辐射并执行离线快速大气校正。",
        [
            _field("percentile", "暗像元分位数（%）", "number", 1.0),
            _field("scale_out", "输出缩放", "select", "float_0_1", options=["float_0_1", "uint16_10000"]),
        ],
    ),
    _make_builtin(
        "pca",
        "主成分分析 PCA",
        "Principal Component Analysis",
        "变换",
        "对多波段影像执行协方差主成分变换并输出前 N 个主成分。",
        [
            _field("n_components", "保留主成分数", "integer", 3),
        ],
    ),
    _make_builtin(
        "stretch",
        "辐射拉伸增强",
        "Radiometric Stretch Enhancement",
        "拉伸",
        "支持 2%-98% 线性拉伸、极值拉伸、直方图均衡化与高斯拉伸。",
        [
            _field("method", "拉伸方式", "select", "percent_2_98", options=["percent_2_98", "minmax", "equalize", "gaussian"]),
            _field("output_dtype", "输出数据类型", "select", "uint8", options=["uint8", "uint16", "float32"]),
        ],
    ),
    _make_builtin(
        "filter_builtin",
        "卷积与形态学滤波",
        "Convolution & Morphological Filter",
        "卷积滤波",
        "提供均值、中值、高斯高低通、边缘检测及开闭腐蚀膨胀等空间滤波。",
        [
            _field("mode", "滤波算子", "select", "mean", options=FILTER_TYPES),
            _field("kernel_size", "窗口大小", "select", "3", options=["3", "5", "7", "9"]),
        ],
    ),
    _make_builtin(
        "unsupervised_classify",
        "非监督分类",
        "Unsupervised Classification",
        "分类",
        "支持 K-Means 与 ISODATA 离线聚类分类。",
        [
            _field("method", "聚类算法", "select", "kmeans", options=["kmeans", "isodata"]),
            _field("n_classes", "类别数量", "integer", 4),
        ],
    ),
    _make_builtin(
        "supervised_classify",
        "监督分类",
        "Supervised Classification",
        "分类",
        "基于本地矢量训练样本执行最小距离、随机森林、最大似然或光谱角分类。",
        [
            _field("method", "分类器", "select", "min_distance", options=["min_distance", "random_forest", "max_likelihood", "sam"]),
            _field("training_vector", "训练样本矢量", "vector_file", "", required=True),
            _field("field", "类别字段名（留空自动识别）", "text", ""),
            _field("n_trees", "决策树数量（随机森林）", "integer", 7),
            _field("max_depth", "最大树深（随机森林）", "integer", 6),
        ],
        needs_vector=True,
    ),
    _make_builtin(
        "classification_post",
        "分类后处理平滑与去碎斑",
        "Classification Smoothing & Sieve",
        "分类",
        "对分类结果执行多数滤波平滑与最小图斑面积过滤。",
        [
            _field("kernel_size", "平滑窗口大小", "select", "3", options=["3", "5", "7"]),
            _field("min_patch_size", "最小图斑像元数", "integer", 4),
        ],
    ),
    _make_builtin(
        "threshold_mask",
        "波段阈值分割与掩膜",
        "Band Threshold Mask",
        "掩膜",
        "按单波段阈值范围生成二值掩膜或屏蔽范围外像元。",
        [
            _field("band", "目标波段号", "integer", 1),
            _field("min_val", "最小值", "number", -1e30),
            _field("max_val", "最大值", "number", 1e30),
            _field("mode", "输出模式", "select", "binary", options=["binary", "mask_outside"]),
        ],
    ),
    _make_builtin(
        "reproject_resample",
        "重投影与重采样",
        "Reproject & Resample",
        "地理参考与网格",
        "将当前影像转换至指定 EPSG 坐标系或目标像元分辨率。",
        [
            _field("target_epsg", "目标 EPSG 代码", "text", ""),
            _field("pixel_size", "目标像元大小（0为保持）", "number", 0),
            _field("resampling", "重采样方法", "select", "bilinear", options=["bilinear", "nearest", "cubic"]),
        ],
    ),
    _make_builtin(
        "pansharpen_builtin",
        "全色锐化融合",
        "Pan Sharpening",
        "预处理",
        "使用 Brovey、Gram-Schmidt 或 IHS 算法融合多光谱与高分全色影像。",
        [
            _field("pan_raster", "全色影像", "secondary_raster", "", required=True),
            _field("method", "融合算法", "select", "brovey", options=["brovey", "gram_schmidt", "ihs"]),
        ],
        needs_secondary_raster=True,
    ),
    _make_builtin(
        "change_builtin",
        "双时相变化检测",
        "Two-Date Change Detection",
        "变化检测",
        "对比主影像与第二期影像，支持差值、比值与专题类别变化检测。",
        [
            _field("second_raster", "第二期影像", "secondary_raster", "", required=True),
            _field("mode", "检测方法", "select", "difference", options=["difference", "ratio", "thematic"]),
        ],
        needs_secondary_raster=True,
    ),
    _make_builtin(
        "layer_stack_builtin",
        "波段叠加与影像镶嵌",
        "Layer Stack & Mosaic",
        "镶嵌",
        "将主影像与第二影像执行波段堆叠或空间镶嵌。",
        [
            _field("second_raster", "第二幅影像", "secondary_raster", "", required=True),
            _field("mode", "操作类型", "select", "band_stack", options=["band_stack", "mosaic"]),
        ],
        needs_secondary_raster=True,
    ),
]


def _decode_bytes(raw: bytes) -> str:
    for enc in ("utf-8-sig", "gb18030", "latin-1"):
        try:
            return raw.decode(enc)
        except UnicodeDecodeError:
            continue
    return raw.decode("utf-8", errors="replace")


def _parse_cat_file(path: Path) -> dict[str, str]:
    text = _decode_bytes(path.read_bytes())
    entries: dict[str, str] = {}
    for match in re.finditer(r"<KEY\s+NAME=['\"]([^'\"]+)['\"][^>]*>\s*(.*?)\s*</KEY>", text, re.S | re.I):
        key = match.group(1).strip()
        val = re.sub(r"\s+", " ", match.group(2)).strip()
        if key and val:
            entries[key] = val
    return entries


def _load_langcats() -> tuple[dict[str, str], dict[str, str]]:
    """Return (chn_map, eng_map) with envi563 -> 562 -> 561 -> 56 -> resource fallback."""
    chn: dict[str, str] = {}
    eng: dict[str, str] = {}

    chn_dirs = [
        LANGCAT_RES,
        LANGCAT_EXT / "envi56_chn",
        LANGCAT_EXT / "envi561_chn",
        LANGCAT_EXT / "envi562_chn",
        LANGCAT_EXT / "envi563_chn",
    ]
    eng_dirs = [
        LANGCAT_RES,
        LANGCAT_EXT / "envi56_eng",
        LANGCAT_EXT / "envi561_eng",
        LANGCAT_EXT / "envi562_eng",
        LANGCAT_EXT / "envi563_eng",
    ]

    for d in chn_dirs:
        if d.is_dir():
            for cat in sorted(d.glob("*.cat")):
                chn.update(_parse_cat_file(cat))
    for d in eng_dirs:
        if d.is_dir():
            for cat in sorted(d.glob("*.cat")):
                eng.update(_parse_cat_file(cat))

    return chn, eng


def _load_taskconfig() -> dict[str, dict[str, str]]:
    if not TASKCONFIG.is_file():
        return {}
    try:
        raw = TASKCONFIG.read_bytes()
        data = json.loads(raw.decode("gb18030", errors="replace"))
        if isinstance(data, dict):
            return {k: v for k, v in data.items() if isinstance(v, dict)}
    except (OSError, ValueError):
        pass
    return {}


def _load_task_json(path: Path) -> dict[str, Any] | None:
    try:
        raw = path.read_bytes()
        try:
            meta = json.loads(raw.decode("utf-8-sig"))
        except UnicodeDecodeError:
            meta = json.loads(raw.decode("gb18030"))
        if isinstance(meta, dict) and isinstance(meta.get("name"), str):
            return meta
    except (OSError, ValueError):
        return None
    return None


def _is_primary_raster_param(param: dict[str, Any], seen_primary: bool) -> bool:
    if seen_primary:
        return False
    pname = str(param.get("name", "")).upper()
    ptype = str(param.get("type", "")).lower()
    if pname == "INPUT_RASTER":
        return True
    if ptype in RASTER_PARAM_TYPES and (pname in PRIMARY_RASTER_NAMES or pname.startswith("INPUT_RASTER")):
        return True
    if ptype in RASTER_PARAM_TYPES:
        return True
    return False


def _map_param_type(param: dict[str, Any]) -> tuple[str, list[str] | None]:
    pname = str(param.get("name", "")).upper()
    ptype = str(param.get("type", "")).lower()
    choices = param.get("choice_list")
    if isinstance(choices, list) and len(choices) > 0:
        return "select", [str(c) for c in choices]
    if ptype in RASTER_PARAM_TYPES:
        return "secondary_raster", None
    if ptype in VECTOR_PARAM_TYPES:
        return "vector_file", None
    if "SUBRECT" in pname or ptype == "subrect":
        return "subrect", None
    if ptype in BOOL_TYPES:
        return "boolean", None
    if ptype in SCALAR_INT_TYPES:
        return "integer", None
    if ptype in SCALAR_FLOAT_TYPES:
        return "number", None
    if ptype in NUM_LIST_TYPES:
        return "number_list", None
    if ptype in STR_LIST_TYPES:
        return "string_list", None
    return "text", None


def _can_run_envi_task(meta: dict[str, Any], engine_exists: bool) -> tuple[bool, str]:
    if not engine_exists:
        return False, "本机未找到 ENVI 5.6 taskengine.exe"
    name = str(meta.get("name", ""))
    if "flaash" in name.lower():
        return False, "FLAASH 需原版 ENVI MODTRAN 模块，请在桌面版运行或改用 DOS/QUAC"

    params = meta.get("parameters") or []
    for p in params:
        if not isinstance(p, dict):
            continue
        direction = str(p.get("direction", "input")).lower()
        if direction == "output":
            continue
        required = bool(p.get("required", False))
        if not required:
            continue
        ptype = str(p.get("type", "")).lower()
        if ptype in UNSUPPORTED_REQUIRED_TYPES:
            return False, f"必填参数 {p.get('name')} 依赖 {p.get('type')} 桌面对象"
        if ptype in RASTER_ARRAY_TYPES:
            return False, f"必填参数 {p.get('name')} 为多栅格序列/数组，当前仅支持单/双栅格"
        if ptype and ptype not in CONSTRUCTIBLE_TYPES:
            return False, f"必填参数 {p.get('name')} 类型 {p.get('type')} 暂不支持无界面构造"
    return True, ""


def _build_envi_schema(
    meta: dict[str, Any],
    tc_entry: dict[str, str],
) -> tuple[list[dict[str, Any]], bool, bool, dict[str, list[str]]]:
    schema: list[dict[str, Any]] = []
    params_compat: dict[str, list[str]] = {}
    seen_primary = False
    needs_secondary = False
    needs_vector = False

    for p in meta.get("parameters") or []:
        if not isinstance(p, dict):
            continue
        direction = str(p.get("direction", "input")).lower()
        if direction == "output":
            continue
        pname = str(p.get("name", ""))
        if not pname:
            continue
        if _is_primary_raster_param(p, seen_primary):
            seen_primary = True
            continue

        ui_type, options = _map_param_type(p)
        if ui_type == "secondary_raster":
            needs_secondary = True
        elif ui_type == "vector_file":
            needs_vector = True

        en_label = str(p.get("display_name") or pname)
        zh_label = tc_entry.get(en_label) or tc_entry.get(pname) or en_label
        default_val = p.get("default")
        if ui_type == "select" and options:
            first = str(default_val) if default_val is not None else options[0]
            ordered = sorted(options, key=lambda v: v != first)
            params_compat[pname] = ordered
            default_val = ordered[0]
            options = ordered

        schema.append(
            _field(
                pname,
                zh_label,
                ui_type,
                default_val,
                required=bool(p.get("required", False)),
                options=options,
                description=str(p.get("description", "")),
            )
        )

    return schema, needs_secondary, needs_vector, params_compat


def _match_classic_link(action_id: str, name_key: str, label_en: str, label_zh: str) -> str | None:
    text = f"{action_id} {name_key} {label_en} {label_zh}".lower()
    if "flaash" in text:
        return None
    rules = [
        (("bandmath", "band math", "波段运算"), "band_math"),
        (("bandratio", "band ratio", "波段比值"), "spectral_index"),
        (("spectralindices", "spectral indices", "光谱指数"), "spectral_index"),
        (("forwardpca", "pcacompute", "principal component", "主成分"), "pca"),
        (("pansharpen", "gram_schmidt", "gram-schmidt", "brovey", "全色锐化", "融合"), "pansharpen_builtin"),
        (("kmeans", "isodata", "k-means", "非监督"), "unsupervised_classify"),
        (("randomforest", "maximumlikelihood", "minimumdistance", "spectralanglemapper", "监督分类"), "supervised_classify"),
        (("smooth", "majority", "sieve", "aggregation", "分类后处理"), "classification_post"),
        (("differencemap", "changedetectiondifference", "变化检测差值", "image difference"), "change_builtin"),
        (("layerstack", "layer stacking", "波段叠加", "镶嵌"), "layer_stack_builtin"),
        (("radiometric", "辐射定标"), "radiometric_builtin"),
        (("darkobject", "dark subtract", "暗像元"), "dos_atmospheric"),
        (("buildmask", "mask", "掩膜"), "threshold_mask"),
        (("reproject", "resample", "重投影", "重采样"), "reproject_resample"),
        (("stretch", "拉伸"), "stretch"),
    ]
    for keywords, target in rules:
        if any(kw in text for kw in keywords):
            return target
    return None


def _parse_toolbox_tree(
    chn: dict[str, str],
    eng: dict[str, str],
    task_index: dict[str, dict[str, Any]],
) -> tuple[list[dict[str, Any]], dict[str, list[str]], int, int]:
    """Return (tree, task_folder_paths, folder_count, action_count)."""
    if not TOOLBOX_CONFIG.is_file():
        return [], {}, 0, 0
    try:
        raw = json.loads(TOOLBOX_CONFIG.read_text(encoding="utf-8-sig", errors="replace"))
        root_objects = raw["system"]["tool"]["objects"][0]["objects"][0]["objects"]
    except (OSError, KeyError, IndexError, ValueError):
        return [], {}, 0, 0

    task_folder_paths: dict[str, list[str]] = {}
    folder_count = 0
    action_count = 0

    def prop_map(node: dict[str, Any]) -> dict[str, str]:
        return {str(p.get("name", "")): str(p.get("value", "")) for p in node.get("properties", []) if isinstance(p, dict)}

    def param_map(node: dict[str, Any]) -> dict[str, str]:
        return {str(p.get("name", "")): str(p.get("value", "")) for p in node.get("parameters", []) if isinstance(p, dict)}

    def walk(nodes: list[dict[str, Any]], path_zh: list[str]) -> list[dict[str, Any]]:
        nonlocal folder_count, action_count
        result: list[dict[str, Any]] = []
        for node in nodes:
            if not isinstance(node, dict):
                continue
            cls = node.get("class", "")
            nid = str(node.get("id", ""))
            props = prop_map(node)
            name_key = props.get("NAME", "")
            label_en = eng.get(name_key) or nid
            label_zh = chn.get(name_key) or label_en

            if cls == "IDLcfUIContainer":
                folder_count += 1
                next_path = path_zh + [label_zh]
                children = walk(node.get("objects", []), next_path)
                result.append(
                    {
                        "type": "folder",
                        "id": nid,
                        "label": label_zh,
                        "en": label_en,
                        "children": children,
                    }
                )
            elif cls == "IDLcfUIAdaptorAction":
                action_count += 1
                params = param_map(node)
                op = props.get("OPERATION", "")
                task_name = params.get("TASK_NAME")
                is_flaash = "flaash" in f"{nid} {name_key} {label_en} {label_zh}".lower()

                linked_tool: str | None = None
                if task_name and task_name in task_index:
                    linked_tool = task_name
                    task_folder_paths.setdefault(task_name, list(path_zh))
                else:
                    linked_tool = _match_classic_link(nid, name_key, label_en, label_zh)

                tool_info = task_index.get(linked_tool) if linked_tool else None
                enabled = bool(tool_info and tool_info.get("enabled")) and not is_flaash
                note = ""
                if is_flaash:
                    note = "需原版 ENVI MODTRAN 模块，离线工作台仅保留条目（可改用 DOS 暗像元大气校正或 QUAC）。"
                elif tool_info and not tool_info.get("enabled"):
                    note = str(tool_info.get("description", ""))

                result.append(
                    {
                        "type": "action",
                        "id": nid,
                        "label": label_zh,
                        "en": label_en,
                        "operation": op,
                        "task_name": linked_tool,
                        "mode": "desktop" if is_flaash or not tool_info else tool_info["mode"],
                        "enabled": enabled,
                        "note": note,
                    }
                )
        return result

    tree = walk(root_objects, [])
    return tree, task_folder_paths, folder_count, action_count


def build_catalog() -> dict[str, Any]:
    """Build full bilingual ENVI 5.6 + built-in tool catalog and toolbox tree."""
    chn, eng = _load_langcats()
    taskconfig = _load_taskconfig()
    engine_exists = ENGINE.is_file()

    # Collect all 266 .task files (240 templates + 26 custom_code)
    template_files = sorted(TEMPLATES.glob("*.task")) if TEMPLATES.is_dir() else []
    custom_files = sorted(CUSTOM_CODE.rglob("*.task")) if CUSTOM_CODE.is_dir() else []

    tasks: list[dict[str, Any]] = [dict(t) for t in BUILTIN_TOOLS]
    task_index: dict[str, dict[str, Any]] = {t["name"]: t for t in tasks}

    envi_entries: list[tuple[Path, dict[str, Any], bool]] = []
    for f in template_files:
        meta = _load_task_json(f)
        if meta and meta["name"] not in task_index:
            envi_entries.append((f, meta, False))
    for f in custom_files:
        meta = _load_task_json(f)
        if meta and meta["name"] not in task_index:
            envi_entries.append((f, meta, True))

    for f, meta, is_custom in envi_entries:
        name = meta["name"]
        tc_entry = taskconfig.get(name, {})
        en_title = str(meta.get("display_name") or name)
        zh_title = tc_entry.get("Task Title") or en_title
        raw_cat = next((t for t in meta.get("tags", []) if t != "ENVI"), "Miscellaneous")
        if is_custom and raw_cat == "Miscellaneous":
            category = "扩展工具"
        else:
            category = CATEGORIES.get(raw_cat, raw_cat)

        enabled, disabled_reason = _can_run_envi_task(meta, engine_exists)
        mode = "envi_task" if enabled else "desktop"
        schema, needs_secondary, needs_vector, params_compat = _build_envi_schema(meta, tc_entry)
        desc = str(meta.get("description", "")).strip()
        if not enabled and disabled_reason:
            desc = f"{desc}（{disabled_reason}）" if desc else disabled_reason

        item = {
            "name": name,
            "display": zh_title,
            "en": en_title,
            "category": category,
            "folder_path": [category],
            "description": desc,
            "mode": mode,
            "local": False,
            "enabled": enabled,
            "needs_secondary_raster": needs_secondary,
            "needs_vector": needs_vector,
            "schema": schema,
            "params": params_compat if enabled else {},
        }
        tasks.append(item)
        task_index[name] = item

    envi_tree, folder_paths, folder_count, action_count = _parse_toolbox_tree(chn, eng, task_index)
    for t in tasks:
        if t["mode"] != "builtin" and t["name"] in folder_paths:
            t["folder_path"] = folder_paths[t["name"]]

    builtin_tree_folder = {
        "type": "folder",
        "id": "TianjingBuiltin",
        "label": "常用内置算法",
        "en": "Built-in Algorithms",
        "children": [
            {
                "type": "action",
                "id": f"builtin_{t['name']}",
                "label": t["display"],
                "en": t["en"],
                "operation": "Builtin",
                "task_name": t["name"],
                "mode": "builtin",
                "enabled": True,
                "note": "",
            }
            for t in BUILTIN_TOOLS
        ],
    }

    tree = [builtin_tree_folder] + envi_tree

    builtin_count = sum(1 for t in tasks if t["mode"] == "builtin")
    envi_task_count = sum(1 for t in tasks if t["mode"] == "envi_task")
    desktop_count = sum(1 for t in tasks if t["mode"] == "desktop")
    enabled_count = sum(1 for t in tasks if t["enabled"])

    summary = {
        "total": len(tasks),
        "builtin": builtin_count,
        "envi_task": envi_task_count,
        "desktop": desktop_count,
        "enabled": enabled_count,
        "disabled": len(tasks) - enabled_count,
        "template_tasks": len(template_files),
        "custom_tasks": len(custom_files),
        "tree_folders": folder_count + 1,
        "tree_actions": action_count + len(BUILTIN_TOOLS),
        "langcat_chn_keys": len(chn),
        "langcat_eng_keys": len(eng),
        "taskconfig_tasks": len(taskconfig),
    }

    return {"tasks": tasks, "tree": tree, "summary": summary}


if __name__ == "__main__":
    cat = build_catalog()
    print(json.dumps(cat["summary"], ensure_ascii=False, indent=2))
