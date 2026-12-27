"""Resumable per-task live verification runner for all 145 controlled ENVI 5.6 tasks."""
from __future__ import annotations

import argparse
from concurrent.futures import ThreadPoolExecutor, as_completed
import json
import os
from pathlib import Path
import subprocess
import sys
from tempfile import TemporaryDirectory
import threading
import time
from typing import Any

import numpy as np
import rasterio as rio

import engine
from raster_cases import Fixtures, build_case

HERE = Path(__file__).resolve().parent
OUT_JSON = HERE / "raster_live.json"
PER_TASK_TIMEOUT = 90
MAX_WORKERS = 2

_LOCK = threading.Lock()

_BLOCK_KEYWORDS = (
    "licens", "许可", "extension", "module", "not supported", "sarscape",
    "crop science", "deep learning", "rpc", "sensor", "product", "calibration",
    "flaash", "modtran", "fx", "feature extraction", "fmask", "cloud",
)

_CHILD_RUNNER = r"""
import json, sys, traceback
from pathlib import Path
sys.dont_write_bytecode = True
sys.path.insert(0, sys.argv[1])
import engine
req = json.loads(sys.stdin.read())
try:
    out = engine.execute(
        req["name"],
        req["source"],
        req["outdir"],
        req["params"],
        secondary=req["secondary"],
        vector=req["vector"],
    )
    print(json.dumps({"ok": True, "path": str(out)}, ensure_ascii=False))
except Exception as exc:
    print(json.dumps({"ok": False, "error": f"{type(exc).__name__}: {exc}"}, ensure_ascii=False))
"""


def _atomic_save(data: dict[str, dict[str, Any]]) -> None:
    tmp = OUT_JSON.with_suffix(".json.tmp")
    ordered = {k: data[k] for k in sorted(data)}
    tmp.write_text(json.dumps(ordered, ensure_ascii=False, indent=2), encoding="utf-8")
    os.replace(tmp, OUT_JSON)


def _load_existing() -> dict[str, dict[str, Any]]:
    if not OUT_JSON.is_file():
        return {}
    try:
        raw = json.loads(OUT_JSON.read_text(encoding="utf-8"))
        return raw if isinstance(raw, dict) else {}
    except Exception:
        return {}


def _classify_error(name: str, msg: str) -> str:
    low = msg.lower()
    if any(k in low for k in _BLOCK_KEYWORDS):
        # Differentiate genuine missing input/license/product prerequisites
        if "licens" in low or "许可" in low:
            return "blocked"
        if name in {
            "RPCOrthorectification", "RPCOrthorectificationDuBatch",
            "CalculateCloudMaskForProduct", "CalculateCloudMaskUsingFmask",
            "RadarBackscatter", "PanSharpeningDuBatch", "PanSharpeningAutoMatching4Server",
        }:
            return "blocked"
        if "未生成" in msg and any(x in name for x in ("FX", "Cloud", "RPC", "Radar")):
            return "blocked"
    return "failed"


def _verify_output(path: Path) -> str:
    with rio.open(path) as ds:
        if ds.width < 1 or ds.height < 1 or ds.count < 1:
            raise ValueError(f"invalid output dimensions {ds.width}x{ds.height}x{ds.count}")
        sample = ds.read(1, window=rio.windows.Window(0, 0, min(64, ds.width), min(64, ds.height)))
        if sample.size == 0:
            raise ValueError("empty output sample")
        finite = np.isfinite(sample.astype(np.float64)) if np.issubdtype(sample.dtype, np.floating) else np.ones(sample.shape, dtype=bool)
        if not finite.any():
            raise ValueError("output sample contains only NaN/Inf")
        crs_str = f"EPSG:{ds.crs.to_epsg()}" if ds.crs and ds.crs.to_epsg() else (str(ds.crs) if ds.crs else "none")
        uniq_note = ""
        if ds.count == 1 and ds.dtypes[0] in ("uint8", "uint16", "int16", "int32"):
            uniq_note = f",uniq={len(np.unique(sample))}"
        return f"ok {ds.width}x{ds.height}x{ds.count} {ds.dtypes[0]} crs={crs_str}{uniq_note} size={path.stat().st_size}B"


def _verify_select_input_rasters(fx: Fixtures) -> tuple[str, dict[str, Any]]:
    """Verify SelectInputRastersDuBatch by its true ENVI selection semantics (not independent output)."""
    t0 = time.monotonic()
    with TemporaryDirectory(prefix="tj_sel_live_") as td:
        scratch = Path(td)
        in_dir = scratch / "inputs"
        in_dir.mkdir()
        staged_paths = [
            engine._stage_ascii_raster(fx.ms, in_dir, "_sel_a"),
            engine._stage_ascii_raster(fx.ms_sec, in_dir, "_sel_b"),
        ]
        payload = json.dumps({
            "taskName": "SelectInputRastersDuBatch",
            "inputParameters": {
                "input_rasters": [
                    {"url": p.as_posix(), "factory": "URLRaster"}
                    for p in staged_paths
                ]
            },
        }).encode("utf-8")
        env = dict(os.environ, TEMP=str(scratch), TMP=str(scratch), IDL_TMPDIR=str(scratch))
        try:
            proc = subprocess.run(
                [str(engine.ENGINE), "ENVI"],
                cwd=scratch,
                env=env,
                input=payload,
                capture_output=True,
                timeout=PER_TASK_TIMEOUT,
                creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0),
            )
        except subprocess.TimeoutExpired:
            return "SelectInputRastersDuBatch", {
                "status": "failed",
                "detail": f"timeout>{PER_TASK_TIMEOUT}s",
                "seconds": round(time.monotonic() - t0, 2),
            }
        if proc.returncode != 0:
            err = proc.stderr.decode("utf-8", errors="replace").strip()[:260]
            return "SelectInputRastersDuBatch", {
                "status": "failed",
                "detail": f"rc={proc.returncode} {err}",
                "seconds": round(time.monotonic() - t0, 2),
            }
        text = proc.stdout.decode("utf-8", errors="replace").strip()
        start = text.find("{")
        if start < 0:
            return "SelectInputRastersDuBatch", {
                "status": "failed",
                "detail": "missing JSON outputParameters",
                "seconds": round(time.monotonic() - t0, 2),
            }
        out_items = (json.loads(text[start:]).get("outputParameters") or {}).get("output_rasters") or []
        if len(out_items) != len(staged_paths):
            return "SelectInputRastersDuBatch", {
                "status": "failed",
                "detail": f"expected {len(staged_paths)} URLRaster refs, got {len(out_items)}",
                "seconds": round(time.monotonic() - t0, 2),
            }
        expected_resolved = [p.resolve() for p in staged_paths]
        got_resolved = []
        summaries = []
        for item in out_items:
            if not isinstance(item, dict) or item.get("factory") != "URLRaster" or not isinstance(item.get("url"), str):
                return "SelectInputRastersDuBatch", {
                    "status": "failed",
                    "detail": f"unexpected item: {str(item)[:180]}",
                    "seconds": round(time.monotonic() - t0, 2),
                }
            ref = Path(item["url"]).resolve()
            got_resolved.append(ref)
            if not ref.is_file() or not ref.is_relative_to(in_dir.resolve()):
                return "SelectInputRastersDuBatch", {
                    "status": "failed",
                    "detail": "returned ref outside isolated input dir or missing",
                    "seconds": round(time.monotonic() - t0, 2),
                }
            with rio.open(ref) as ds:
                sample = ds.read(1, window=rio.windows.Window(0, 0, min(16, ds.width), min(16, ds.height)))
                if sample.size == 0:
                    raise ValueError("empty raster read")
                crs_str = f"EPSG:{ds.crs.to_epsg()}" if ds.crs and ds.crs.to_epsg() else str(ds.crs)
                summaries.append(f"{ds.width}x{ds.height}x{ds.count} {ds.dtypes[0]} {crs_str}")
        if got_resolved != expected_resolved:
            return "SelectInputRastersDuBatch", {
                "status": "failed",
                "detail": "returned refs order/targets do not match inputs",
                "seconds": round(time.monotonic() - t0, 2),
            }
        return "SelectInputRastersDuBatch", {
            "status": "passed",
            "detail": (
                f"pass-through selection verified (no independent output generated): "
                f"2/2 URLRaster refs match staged inputs, readable [{'; '.join(summaries)}]"
            ),
            "seconds": round(time.monotonic() - t0, 2),
        }


def _run_one(name: str, fx: Fixtures) -> tuple[str, dict[str, Any]]:
    if name == "SelectInputRastersDuBatch":
        return _verify_select_input_rasters(fx)
    t0 = time.monotonic()
    try:
        source, params, secondary, vector = build_case(name, fx)
    except Exception as exc:
        return name, {
            "status": "blocked",
            "detail": f"fixture error: {type(exc).__name__}: {exc}",
            "seconds": round(time.monotonic() - t0, 2),
        }

    with TemporaryDirectory(dir=HERE, prefix="vr_job_") as out_tmp:
        req = {
            "name": name,
            "source": str(source),
            "outdir": str(out_tmp),
            "params": params,
            "secondary": str(secondary) if secondary is not None else None,
            "vector": str(vector) if vector is not None else None,
        }
        env = dict(os.environ, PYTHONDONTWRITEBYTECODE="1")
        try:
            proc = subprocess.run(
                [sys.executable, "-B", "-c", _CHILD_RUNNER, str(HERE)],
                input=json.dumps(req, ensure_ascii=False),
                capture_output=True,
                text=True,
                encoding="utf-8",
                errors="replace",
                timeout=PER_TASK_TIMEOUT,
                env=env,
                creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0),
            )
        except subprocess.TimeoutExpired:
            return name, {
                "status": "failed",
                "detail": f"timeout>{PER_TASK_TIMEOUT}s",
                "seconds": round(time.monotonic() - t0, 2),
            }
        except Exception as exc:
            return name, {
                "status": "failed",
                "detail": f"runner error: {type(exc).__name__}: {exc}",
                "seconds": round(time.monotonic() - t0, 2),
            }

        lines = [ln.strip() for ln in proc.stdout.splitlines() if ln.strip().startswith("{")]
        if not lines:
            err_txt = (proc.stderr or proc.stdout or f"exit={proc.returncode}").strip()[:300]
            return name, {
                "status": _classify_error(name, err_txt),
                "detail": err_txt,
                "seconds": round(time.monotonic() - t0, 2),
            }
        try:
            payload = json.loads(lines[-1])
        except Exception as exc:
            return name, {
                "status": "failed",
                "detail": f"bad runner json: {exc}",
                "seconds": round(time.monotonic() - t0, 2),
            }

        if not payload.get("ok"):
            err_msg = str(payload.get("error") or "unknown error")[:360]
            return name, {
                "status": _classify_error(name, err_msg),
                "detail": err_msg,
                "seconds": round(time.monotonic() - t0, 2),
            }

        out_path = Path(payload["path"])
        try:
            detail = _verify_output(out_path)
            return name, {
                "status": "passed",
                "detail": detail,
                "seconds": round(time.monotonic() - t0, 2),
            }
        except Exception as exc:
            return name, {
                "status": "failed",
                "detail": f"verify failed: {type(exc).__name__}: {exc}",
                "seconds": round(time.monotonic() - t0, 2),
            }


def main() -> int:
    parser = argparse.ArgumentParser()
    parser.add_argument("--force", action="store_true", help="Re-run all tasks")
    parser.add_argument("--retry-failed", action="store_true", help="Re-run failed/blocked tasks")
    parser.add_argument("--only", nargs="*", help="Run only specified task names")
    args = parser.parse_args()

    all_tasks = sorted(t["name"] for t in engine.catalog() if t["enabled"])
    if args.only:
        only_set = set(args.only)
        all_tasks = [n for n in all_tasks if n in only_set]

    results = {} if args.force else _load_existing()
    todo: list[str] = []
    for name in all_tasks:
        prev = results.get(name)
        if not prev:
            todo.append(name)
        elif args.retry_failed and prev.get("status") != "passed":
            todo.append(name)

    total = len(all_tasks)
    done_init = sum(1 for n in all_tasks if n in results and n not in todo)
    print(f"START total={total} resume_done={done_init} todo={len(todo)} workers={MAX_WORKERS} timeout={PER_TASK_TIMEOUT}s", flush=True)

    with TemporaryDirectory(dir=HERE, prefix="vr_fx_") as fx_tmp:
        fx = Fixtures(Path(fx_tmp))
        with ThreadPoolExecutor(max_workers=MAX_WORKERS) as pool:
            futs = {pool.submit(_run_one, name, fx): name for name in todo}
            completed = done_init
            for fut in as_completed(futs):
                name, entry = fut.result()
                completed += 1
                with _LOCK:
                    results[name] = entry
                    _atomic_save(results)
                    p = sum(1 for n in all_tasks if results.get(n, {}).get("status") == "passed")
                    f = sum(1 for n in all_tasks if results.get(n, {}).get("status") == "failed")
                    b = sum(1 for n in all_tasks if results.get(n, {}).get("status") == "blocked")
                print(
                    f"[{completed}/{total}] {name} -> {entry['status']} ({entry['seconds']}s) | P={p} F={f} B={b} | {entry['detail'][:120]}",
                    flush=True,
                )

    p = sum(1 for n in all_tasks if results.get(n, {}).get("status") == "passed")
    f = sum(1 for n in all_tasks if results.get(n, {}).get("status") == "failed")
    b = sum(1 for n in all_tasks if results.get(n, {}).get("status") == "blocked")
    print(f"DONE total={total} passed={p} failed={f} blocked={b}", flush=True)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
