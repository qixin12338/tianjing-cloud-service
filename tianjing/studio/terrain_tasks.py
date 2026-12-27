"""Terrain shading, GLT reprojection, and RPC/DEM orthorectification ENVI tasks."""
import json
import os
import shutil
import subprocess
import tempfile
from pathlib import Path
import numpy as np
import rasterio as rio
import engine

SHADING_TASKS = (
    "TopographicShadingUsingHLS",
    "TopographicShadingUsingHSV",
    "TopographicShadingUsingRGB",
)
ORTHO_TIE_GEN_TASKS = (
    "GenerateTiePointsByCrossCorrelationWithOrthorectification",
    "GenerateTiePointsByMutualInformationWithOrthorectification",
)
ORTHO_TASKS = (
    *ORTHO_TIE_GEN_TASKS,
    "FilterTiePointsByGlobalTransformWithOrthorectification",
    "GenerateGCPsFromReferenceImage",
    "GenerateGCPsFromTiePoints",
    "RPCOrthorectificationUsingReferenceImage",
)
ALLOWED = set(SHADING_TASKS) | {"ReprojectGLT"} | set(ORTHO_TASKS)
OUTPUTS = {".dat", ".hdr", ".tif", ".tiff", ".pts", ".gcp", ".json", ".xml"}


def _default_stretch() -> dict:
    return {"factory": "StretchParameters", "minimum": 0.0, "maximum": 100.0}


def _default_color_table() -> list[list[int]]:
    # ENVI/IDL JSON is column-major: 3 rows x 256 cols maps to IDL [256, 3]
    ramp = list(range(256))
    return [ramp, ramp, ramp]


def catalog() -> list[dict]:
    tasks: list[dict] = []
    for name in sorted(ALLOWED & engine._SPECS.keys()):
        spec = engine._SPECS[name]
        schema: list[dict] = []
        if name == "ReprojectGLT":
            schema.append(dict(name="SECOND", type="secondary_raster", label="纬度栅格（Latitude）", required=True))
            schema.append(dict(name="DEM", type="vector_file", label="经度栅格（Longitude）", required=True))
        elif name in ORTHO_TASKS:
            schema.append(dict(name="SECOND", type="secondary_raster", label="第二景/参考影像", required=True))
            schema.append(dict(name="DEM", type="vector_file", label="DEM 高程栅格", required=True))

        for p in spec["params"]:
            if p["direction"] != "input" or p["hidden"] or p["type_norm"] not in engine._USER_VALUE_TYPES:
                continue
            item = engine._ui_schema_entry(p)
            k = p["name"]
            if k == "KERNEL_SIZE":
                item["default"] = 3
            elif k == "AZIMUTH":
                item["default"] = 45.0
            elif k == "ELEVATION":
                item["default"] = 45.0
            elif k == "BLEND_PERCENT":
                item["default"] = 50.0
            elif k == "TOPOGRAPHIC_PRODUCT":
                item["default"] = "Shaded Relief"
            elif k == "REQUESTED_NUMBER_OF_TIEPOINTS" or k == "REQUESTED_NUMBER_OF_GCPS":
                item["default"] = 25
            schema.append(item)

        description = spec["meta"].get("description", "")
        if name in ORTHO_TASKS and name not in ("GenerateTiePointsByCrossCorrelationWithOrthorectification",):
            description = "需要带 RPC/DEM 定位信息的输入数据。" + description
        tasks.append(
            dict(
                name=name,
                display=spec["meta"].get("display_name", name),
                schema=schema,
                category="地形与几何",
                mode="envi_report",
                enabled=True,
                description=description,
            )
        )
    return tasks


def invoke(root: Path, name: str, params: dict) -> dict:
    if name not in ALLOWED:
        raise ValueError("不支持的地形/几何任务")
    env = dict(os.environ, TEMP=str(root), TMP=str(root), IDL_TMPDIR=str(root))
    proc = subprocess.run(
        [str(engine.ENGINE), "ENVI"],
        input=json.dumps(dict(taskName=name, inputParameters=params), allow_nan=False).encode("utf-8"),
        env=env,
        capture_output=True,
        cwd=root,
        timeout=120,
        creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0),
    )
    raw = proc.stdout.decode("utf-8", "replace").strip()
    if proc.returncode:
        detail = proc.stderr.decode("utf-8", "replace").strip() or raw
        raise ValueError(f"{name}: {detail[:450]}")
    payload = json.loads(raw)
    result = payload.get("outputParameters", {})
    if not isinstance(result, dict):
        raise ValueError(f"{name} 返回格式异常")
    return result


def _stage(src: Path, root: Path, stem: str) -> Path:
    directory = root / stem
    directory.mkdir(parents=True, exist_ok=True)
    return engine._stage_ascii_raster(Path(src), directory, stem)


def _clean_params(name: str, params: dict) -> dict:
    specs = {p["name"]: p for p in engine._SPECS[name]["params"]}
    opts: dict = {}
    for k, v in (params or {}).items():
        if k in ("SECOND", "DEM"):
            continue
        if k not in specs:
            continue
        p = specs[k]
        typ = p["type_norm"]
        if typ in engine._ARRAY_TYPES:
            opts[k] = engine._coerce_array(v, p)
        elif typ in engine._INT_TYPES:
            opts[k] = engine._coerce_int(v, p)
        elif typ in engine._FLOAT_TYPES:
            opts[k] = engine._coerce_float(v, p)
        elif typ in engine._BOOL_TYPES:
            opts[k] = engine._coerce_bool(v)
        else:
            opts[k] = engine._coerce_str(v, p)
    return opts


def execute(
    name: str,
    source: Path,
    outdir: Path,
    params: dict | None = None,
    secondary: Path | None = None,
    vector: Path | None = None,
) -> dict:
    if name not in ALLOWED:
        raise ValueError(f"不支持的地形/几何任务: {name}")
    outdir = Path(outdir)
    outdir.mkdir(parents=True, exist_ok=True)
    with tempfile.TemporaryDirectory(prefix="tj_terrain_") as tmp:
        root = Path(tmp)
        primary_path = _stage(Path(source), root, "primary")
        first = {"factory": "URLRaster", "url": primary_path.as_posix()}
        second = {"factory": "URLRaster", "url": _stage(Path(secondary), root, "second").as_posix()} if secondary else None
        dem = {"factory": "URLRaster", "url": _stage(Path(vector), root, "dem").as_posix()} if vector else None

        opts = _clean_params(name, params or {})

        if name in SHADING_TASKS:
            opts.update(
                INPUT_RASTER=first,
                DEM_STRETCH=_default_stretch(),
                DEM_COLOR_TABLE=_default_color_table(),
                TOPOGRAPHIC_STRETCH=_default_stretch(),
                OUTPUT_RASTER_URI=(root / f"{name}.dat").as_posix(),
            )
            opts.setdefault("TOPOGRAPHIC_PRODUCT", "Shaded Relief")
            opts.setdefault("KERNEL_SIZE", 3)
            opts.setdefault("AZIMUTH", 45.0)
            opts.setdefault("ELEVATION", 45.0)
        elif name == "ReprojectGLT":
            if not second or not dem:
                raise ValueError("ReprojectGLT 需要第二栅格（纬度）和第三栅格（经度，通过 DEM/vector 传入）")
            opts.update(
                INPUT_RASTER=first,
                LATITUDE_RASTER=second,
                LONGITUDE_RASTER=dem,
                OUTPUT_RASTER_URI=(root / "ReprojectGLT.dat").as_posix(),
            )
        elif name in ORTHO_TIE_GEN_TASKS:
            if not second or not dem:
                raise ValueError(f"{name} 需要第二景影像和 DEM 高程栅格")
            opts.update(
                INPUT_RASTER1=first,
                INPUT_RASTER2=second,
                INPUT_DEM_RASTER=dem,
            )
        elif name == "FilterTiePointsByGlobalTransformWithOrthorectification":
            if not second or not dem:
                raise ValueError(f"{name} 需要第二景影像和 DEM 高程栅格")
            seed = invoke(
                root,
                "GenerateTiePointsByCrossCorrelationWithOrthorectification",
                dict(INPUT_RASTER1=first, INPUT_RASTER2=second, INPUT_DEM_RASTER=dem),
            )
            opts.update(
                INPUT_TIEPOINTS=seed["OUTPUT_TIEPOINTS"],
                INPUT_ORTHORECTIFIED_TIEPOINTS=seed["OUTPUT_ORTHORECTIFIED_TIEPOINTS"],
            )
        elif name == "GenerateGCPsFromReferenceImage":
            if not second or not dem:
                raise ValueError(f"{name} 需要参考影像和 DEM 高程栅格")
            opts.update(
                INPUT_RASTER=first,
                INPUT_REFERENCE_RASTER=second,
                INPUT_DEM_RASTER=dem,
            )
        elif name == "GenerateGCPsFromTiePoints":
            if not second or not dem:
                raise ValueError(f"{name} 需要第二景影像和 DEM 高程栅格")
            seed = invoke(
                root,
                "GenerateTiePointsByCrossCorrelationWithOrthorectification",
                dict(INPUT_RASTER1=first, INPUT_RASTER2=second, INPUT_DEM_RASTER=dem),
            )
            opts.update(
                INPUT_TIEPOINTS=seed["OUTPUT_TIEPOINTS"],
                INPUT_DEM_RASTER=dem,
            )
        elif name == "RPCOrthorectificationUsingReferenceImage":
            if not second or not dem:
                raise ValueError(f"{name} 需要参考影像和 DEM 高程栅格")
            opts.update(
                INPUT_RASTER=first,
                INPUT_REFERENCE_RASTER=second,
                INPUT_DEM_RASTER=dem,
                OUTPUT_RASTER_URI=(root / "RPCOrtho.dat").as_posix(),
            )

        result = invoke(root, name, opts)
        files: set[Path] = set()

        def simplify(value):
            if isinstance(value, list):
                return [simplify(v) for v in value]
            if isinstance(value, dict):
                return {k: simplify(v) for k, v in value.items() if k != "auxiliary_url"}
            if isinstance(value, str) and (":" in value or "/" in value or "\\" in value):
                file = Path(value)
                if file.is_absolute():
                    if file.parent == root and file.is_file() and file.suffix.lower() in OUTPUTS:
                        files.update(f for f in root.glob(file.stem + ".*") if f.suffix.lower() in OUTPUTS)
                    return file.name
            return value

        report = simplify(result)
        output: list[Path] = []
        for f in sorted(files):
            if f.is_symlink() or not f.resolve().is_relative_to(root.resolve()) or not f.stat().st_size:
                continue
            dest = outdir / f.name
            shutil.copyfile(f, dest)
            output.append(dest)

        return dict(
            task=name,
            summary=f"{name} 完成，生成 {len(output)} 个文件",
            outputs=report,
            files=output,
        )
