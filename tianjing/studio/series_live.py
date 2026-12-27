#!/usr/bin/env python3
"""Sequential live verification (concurrency=1) for ENVI 5.6 series & spectral tasks.

Writes results to series_live.json keyed by task name:
  { "<task>": { "status": "passed"|"failed"|"blocked", "detail": "...", "seconds": float } }
"""
from __future__ import annotations

import json
from pathlib import Path
import re
import shutil
import struct
import sys
from tempfile import TemporaryDirectory
import time
from typing import Any
import zipfile

import numpy as np
import rasterio
from rasterio.transform import from_origin

HERE = Path(__file__).resolve().parent
if str(HERE) not in sys.path:
    sys.path.insert(0, str(HERE))

import series_tasks  # noqa: E402

SPECLIB_DIR = Path(r"D:\Harris\ENVI56\resource\speclib")
DATA_DIR = Path(r"D:\Harris\ENVI56\data")
OUT_JSON = HERE / "series_live.json"


def _make_scene_tif(path: Path, val_offset: float, origin_x: float, acq_time: str) -> None:
    arr = np.full((3, 16, 16), 0.1 + val_offset, dtype=np.float32)
    arr[0] = 0.2 + val_offset
    arr[1] = 0.35 + val_offset
    arr[2] = 0.55 + val_offset
    # Add small spatial gradient
    grad = np.linspace(0.0, 0.05, 16, dtype=np.float32)
    arr += grad[np.newaxis, np.newaxis, :]
    transform = from_origin(origin_x, 39.01, 0.001, 0.001)
    with rasterio.open(
        path,
        "w",
        driver="GTiff",
        width=16,
        height=16,
        count=3,
        dtype="float32",
        crs="EPSG:4326",
        transform=transform,
    ) as dst:
        dst.write(arr)
        dst.set_band_description(1, "Blue (0.48 um)")
        dst.set_band_description(2, "Green (0.56 um)")
        dst.set_band_description(3, "Red (0.65 um)")
        dst.update_tags(
            acquisition_time=acq_time,
            wavelength="0.48, 0.56, 0.65",
            wavelength_units="Micrometers",
        )
        dst.update_tags(
            ns="ENVI",
            acquisition_time=acq_time,
            wavelength="{0.48, 0.56, 0.65}",
            wavelength_units="Micrometers",
        )


def _make_scene_envi(path: Path, val_offset: float, origin_x: float, acq_time: str = "2024-06-01T02:30:00Z") -> None:
    arr = np.full((3, 16, 16), 0.1 + val_offset, dtype=np.float32)
    arr[0] = 0.2 + val_offset
    arr[1] = 0.35 + val_offset
    arr[2] = 0.55 + val_offset
    transform = from_origin(origin_x, 39.01, 0.001, 0.001)
    with rasterio.open(
        path,
        "w",
        driver="ENVI",
        width=16,
        height=16,
        count=3,
        dtype="float32",
        crs="EPSG:4326",
        transform=transform,
    ) as dst:
        dst.write(arr)
    hdr = path.with_suffix(".hdr")
    hdr_txt = hdr.read_text(encoding="utf-8-sig", errors="replace")
    hdr_txt = (
        hdr_txt.rstrip()
        + f"\nwavelength units = Micrometers\nwavelength = {{0.48, 0.56, 0.65}}\nacquisition time = {acq_time}\n"
    )
    hdr.write_text(hdr_txt, encoding="utf-8")


def _find_builtin_speclib() -> Path | None:
    if not SPECLIB_DIR.is_dir():
        return None
    for sli in sorted(SPECLIB_DIR.rglob("*.sli")):
        if sli.with_suffix(".hdr").is_file() and sli.stat().st_size < 500_000:
            return sli
    return None


def _find_sample_video() -> Path | None:
    if not DATA_DIR.is_dir():
        return None
    for ext in ("*.mp4", "*.avi", "*.mov", "*.mpeg", "*.mpg"):
        hits = sorted(DATA_DIR.rglob(ext))
        if hits:
            return hits[0]
    return None


def _make_test_avi(path: Path, width: int = 32, height: int = 32, n_frames: int = 4, fps: int = 4) -> Path:
    """Generate a valid silent multi-frame uncompressed 24-bit RGB AVI using stdlib struct."""
    row_stride = (width * 3 + 3) & ~3
    frame_size = row_stride * height
    frames: list[bytes] = []
    for fi in range(n_frames):
        buf = bytearray(frame_size)
        for y in range(height):
            row_off = y * row_stride
            for x in range(width):
                r = (x * 7 + fi * 50) & 0xFF
                g = (y * 7 + fi * 30) & 0xFF
                b = ((x + y) * 4 + fi * 40) & 0xFF
                px = row_off + x * 3
                buf[px] = b
                buf[px + 1] = g
                buf[px + 2] = r
        frames.append(bytes(buf))

    def chunk(fourcc: bytes, payload: bytes) -> bytes:
        pad = b"\x00" if (len(payload) & 1) else b""
        return fourcc + struct.pack("<I", len(payload)) + payload + pad

    def list_chunk(list_type: bytes, body: bytes) -> bytes:
        return chunk(b"LIST", list_type + body)

    usec_per_frame = int(1_000_000 / max(1, fps))
    avih = struct.pack(
        "<14I",
        usec_per_frame,
        frame_size * fps,
        0,
        0x10,  # AVIF_HASINDEX
        n_frames,
        0,
        1,
        frame_size,
        width,
        height,
        0,
        0,
        0,
        0,
    )
    strh = struct.pack(
        "<4s4sIHHIIIIIIII4h",
        b"vids",
        b"DIB ",
        0,
        0,
        0,
        0,
        1,
        fps,
        0,
        n_frames,
        frame_size,
        0xFFFFFFFF,
        0,
        0,
        0,
        width,
        height,
    )
    strf = struct.pack(
        "<IiiHHIIiiII",
        40,
        width,
        height,
        1,
        24,
        0,  # BI_RGB
        frame_size,
        0,
        0,
        0,
        0,
    )
    strl = list_chunk(b"strl", chunk(b"strh", strh) + chunk(b"strf", strf))
    hdrl = list_chunk(b"hdrl", chunk(b"avih", avih) + strl)

    movi_body = bytearray()
    idx_entries = bytearray()
    offset = 4  # relative to 'movi'
    for fdata in frames:
        c = chunk(b"00dc", fdata)
        movi_body.extend(c)
        idx_entries.extend(struct.pack("<4sIII", b"00dc", 0x10, offset, len(fdata)))
        offset += len(c)

    movi = list_chunk(b"movi", bytes(movi_body))
    idx1 = chunk(b"idx1", bytes(idx_entries))
    riff_body = b"AVI " + hdrl + movi + idx1
    path.write_bytes(b"RIFF" + struct.pack("<I", len(riff_body)) + riff_body)
    return path


def _verify_series_zip(files: list[Path], out_dir: Path) -> str:
    zips = [Path(f) for f in files if Path(f).suffix.lower() == ".zip"]
    if not zips:
        raise AssertionError("包含 .series 输出但未生成完整依赖 ZIP 包")
    zpath = zips[0]
    with TemporaryDirectory(prefix="tj_zip_check_") as ext_tmp:
        ext_dir = Path(ext_tmp)
        with zipfile.ZipFile(zpath, "r") as zf:
            names = zf.namelist()
            if not names:
                raise AssertionError(f"{zpath.name} 为空")
            zf.extractall(ext_dir)
        series_list = list(ext_dir.glob("*.series"))
        if not series_list:
            raise AssertionError(f"{zpath.name} 解压后缺少 .series 文件")
        for sf in series_list:
            txt = sf.read_text(encoding="utf-8-sig", errors="replace")
            if re.search(r"tj_ser_|[A-Za-z]:[/\\]", txt):
                raise AssertionError(f"{sf.name} 仍含绝对路径或临时目录引用")
            # Verify referenced filenames inside JSON/XML series file exist in extracted dir
            refs = set(re.findall(r'[\w.-]+\.(?:tif|tiff|dat|img|bsq|bil|bip)', txt, flags=re.IGNORECASE))
            if not refs:
                raise AssertionError(f"{sf.name} 未检测到任何栅格文件引用")
            missing = [r for r in sorted(refs) if not (ext_dir / r).is_file() or (ext_dir / r).stat().st_size <= 0]
            if missing:
                raise AssertionError(f"{zpath.name} 解压后缺少引用文件: {missing}")
        return f"ZIP={zpath.name}（{len(names)} 个文件，解压验证相对引用完整）"


def _verify_outputs(res: dict[str, Any], out_dir: Path) -> str:
    files = res.get("files") or []
    if not files:
        raise AssertionError("未返回任何输出文件")
    has_series = False
    for f in files:
        p = Path(f)
        if not p.is_file():
            raise AssertionError(f"输出文件不存在或已随临时目录删除: {p.name}")
        if not p.resolve().is_relative_to(out_dir.resolve()):
            raise AssertionError(f"输出文件不在 outdir 下: {p.name}")
        if p.stat().st_size <= 0:
            raise AssertionError(f"输出文件为空: {p.name}")
        if p.suffix.lower() == ".series":
            has_series = True
            txt = p.read_text(encoding="utf-8-sig", errors="replace")
            if re.search(r"tj_ser_|[A-Za-z]:[/\\]", txt):
                raise AssertionError(f"{p.name} 仍引用绝对路径或临时目录")
    extra = f" | {_verify_series_zip(files, out_dir)}" if has_series else ""
    return f"输出 {len(files)} 个文件: " + ", ".join(Path(f).name for f in files[:6]) + extra


def main() -> int:
    only_video = "--only-video" in sys.argv[1:]
    if only_video and OUT_JSON.is_file():
        results: dict[str, dict[str, Any]] = json.loads(OUT_JSON.read_text(encoding="utf-8"))
    else:
        results = {}
    speclib_orig = _find_builtin_speclib()

    with TemporaryDirectory(prefix="tj_series_live_") as tmp:
        root = Path(tmp)
        s1 = root / "scene1.tif"
        s2 = root / "scene2.tif"
        s_envi1 = root / "scene_wl1.dat"
        s_envi2 = root / "scene_wl2.dat"
        if not only_video:
            _make_scene_tif(s1, 0.00, 115.800, "2024-06-01T02:30:00Z")
            _make_scene_tif(s2, 0.05, 115.802, "2025-06-01T02:30:00Z")
            _make_scene_envi(s_envi1, 0.00, 115.800, "2024-06-01T02:30:00Z")
            _make_scene_envi(s_envi2, 0.05, 115.802, "2025-06-01T02:30:00Z")

        sli_copy: Path | None = None
        if not only_video and speclib_orig is not None:
            sli_copy = root / speclib_orig.name
            shutil.copy2(speclib_orig, sli_copy)
            shutil.copy2(speclib_orig.with_suffix(".hdr"), sli_copy.with_suffix(".hdr"))

        first_spectrum_name: str | None = None

        def run_one(name: str, fn) -> None:
            t0 = time.perf_counter()
            out_dir = root / f"out_{name}"
            try:
                res = fn(out_dir)
                detail = _verify_outputs(res, out_dir)
                results[name] = {
                    "status": "passed",
                    "detail": detail,
                    "seconds": round(time.perf_counter() - t0, 3),
                }
            except RuntimeError as exc:
                results[name] = {
                    "status": "blocked",
                    "detail": str(exc)[:300],
                    "seconds": round(time.perf_counter() - t0, 3),
                }
            except Exception as exc:
                results[name] = {
                    "status": "failed",
                    "detail": str(exc)[:300],
                    "seconds": round(time.perf_counter() - t0, 3),
                }
            print(f"[{results[name]['status']}] {name} ({results[name]['seconds']}s): {results[name]['detail']}")

        if not only_video:
            # 1. Raster & Time Series tasks (2 scenes)
            for name in (
                "BuildRasterSeries",
                "BuildTimeSeries",
                "ExtractRastersFromRasterSeries",
                "RegridRasterSeries",
                "RegridRasterSeriesByIndex",
                "RegridRasterSeriesByIntersection",
                "RegridRasterSeriesByUnion",
            ):
                extra = {"RASTER_INDEX": 0} if name == "RegridRasterSeriesByIndex" else {}
                in1, in2 = (s_envi1, s_envi2) if name == "BuildTimeSeries" else (s1, s2)
                run_one(
                    name,
                    lambda od, n=name, p=extra, a=in1, b=in2: series_tasks.execute(n, a, od, p, secondary=b),
                )

            # 2. Spectral library tasks
            def _query_lib(od: Path) -> dict[str, Any]:
                nonlocal first_spectrum_name
                if sli_copy is None:
                    raise RuntimeError("未找到本机 ENVI 自带光谱库 .sli 文件")
                res = series_tasks.execute("QuerySpectralLibrary", None, od, {}, vector=sli_copy)
                names = (res.get("outputs") or {}).get("SPECTRA_NAMES") or []
                if names and isinstance(names, list):
                    first_spectrum_name = str(names[0])
                return res

            run_one("QuerySpectralLibrary", _query_lib)

            def _get_spec(od: Path) -> dict[str, Any]:
                if sli_copy is None or not first_spectrum_name:
                    raise RuntimeError("缺少前置 QuerySpectralLibrary 获得的波谱名称")
                return series_tasks.execute(
                    "GetSpectrumFromLibrary",
                    None,
                    od,
                    {"SPECTRUM_NAME": first_spectrum_name},
                    vector=sli_copy,
                )

            run_one("GetSpectrumFromLibrary", _get_spec)

            run_one(
                "ResampleSpectrum",
                lambda od: series_tasks.execute(
                    "ResampleSpectrum",
                    None,
                    od,
                    {
                        "INPUT_SPECTRUM": [0.10, 0.25, 0.45, 0.35],
                        "INPUT_WAVELENGTHS": [0.45, 0.55, 0.65, 0.85],
                        "INPUT_WAVELENGTH_UNITS": "Micrometers",
                        "RESAMPLE_WAVELENGTHS": [0.50, 0.60, 0.75],
                        "RESAMPLE_WAVELENGTH_UNITS": "Micrometers",
                    },
                ),
            )

            def _dim_expand(od: Path) -> dict[str, Any]:
                if sli_copy is None:
                    raise RuntimeError("未找到本机 ENVI 自带光谱库 .sli 文件")
                return series_tasks.execute(
                    "DimensionalityExpansionSpectralLibrary",
                    s_envi1,
                    od,
                    {},
                    secondary=s_envi1,
                    vector=sli_copy,
                )

            run_one("DimensionalityExpansionSpectralLibrary", _dim_expand)

        # 3. VideoToRasterSeries using stdlib-generated silent multi-frame RGB AVI
        def _video(od: Path) -> dict[str, Any]:
            avi_path = _make_test_avi(root / "synthetic_test.avi", width=32, height=32, n_frames=4, fps=4)
            return series_tasks.execute("VideoToRasterSeries", None, od, {"TOTAL_FRAMES": 2}, vector=avi_path)

        run_one("VideoToRasterSeries", _video)

    OUT_JSON.write_text(json.dumps(results, ensure_ascii=False, indent=2), encoding="utf-8")
    passed = sum(1 for v in results.values() if v["status"] == "passed")
    failed = sum(1 for v in results.values() if v["status"] == "failed")
    blocked = sum(1 for v in results.values() if v["status"] == "blocked")
    print(f"DONE: passed={passed} failed={failed} blocked={blocked} -> {OUT_JSON.name}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
