"""FilterTiePointsByPushbroomModel task with native ENVI first and labeled geometric fallback."""
import json
import os
import shutil
import subprocess
import tempfile
from pathlib import Path

import numpy as np
import engine

TASK_NAME = "FilterTiePointsByPushbroomModel"
ALLOWED = {TASK_NAME}
OUTPUTS = {".pts", ".json", ".txt"}


def catalog() -> list[dict]:
    spec = engine._SPECS[TASK_NAME]
    schema: list[dict] = [
        dict(
            name="SECOND",
            type="secondary_raster",
            label="第二景影像（用于生成种子连接点）",
            required=False,
        ),
        dict(
            name="TIEPOINTS",
            type="vector_file",
            label="已有连接点文件 (.pts，可选)",
            required=False,
        ),
    ]
    for p in spec["params"]:
        if p["name"] == "REPROJECTION_ERROR_THRESHOLD":
            item = engine._ui_schema_entry(p)
            item["default"] = 10.0
            schema.append(item)
    return [
        dict(
            name=TASK_NAME,
            display=spec["meta"].get("display_name", TASK_NAME),
            schema=schema,
            category="地形与几何",
            mode="envi_report",
            enabled=True,
            description=(
                "优先调用原版 ENVI 5.6 FilterTiePointsByPushbroomModel；"
                "当原版任务因推扫模型或输入条件无法运行时，自动回退为显式标注的 RANSAC 仿射重投影几何筛选。"
            ),
        )
    ]


def _sanitize_error(text: str) -> str:
    """Strip potential absolute local paths before surfacing messages."""
    import re
    cleaned = re.sub(r"[A-Za-z]:\\[^\s\"']+", "<path>", text or "")
    cleaned = re.sub(r"/[A-Za-z0-9_.\-/]{8,}", "<path>", cleaned)
    return " ".join(cleaned.split())[:360]


def invoke(root: Path, name: str, params: dict) -> dict:
    if name not in ALLOWED and name != "GenerateTiePointsByCrossCorrelation":
        raise ValueError("不支持的连接点任务")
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
        raise ValueError(_sanitize_error(f"{name}: {detail}"))
    payload = json.loads(raw)
    result = payload.get("outputParameters", {})
    if not isinstance(result, dict):
        raise ValueError(f"{name} 返回格式异常")
    return result


def _stage(src: Path, root: Path, stem: str) -> Path:
    directory = root / stem
    directory.mkdir(parents=True, exist_ok=True)
    return engine._stage_ascii_raster(Path(src), directory, stem)


def _extract_pairs_from_pts_obj(obj: dict) -> list[tuple[float, float, float, float, float]]:
    """Extract (x1, y1, x2, y2, score) from common ENVI tie-point JSON structures."""
    pairs: list[tuple[float, float, float, float, float]] = []
    if not isinstance(obj, dict):
        return pairs
    # ENVI serialized tiepoints format
    for key in ("tiepoints", "TIEPOINTS", "points"):
        items = obj.get(key)
        if isinstance(items, list) and items:
            for item in items:
                if isinstance(item, dict):
                    try:
                        x1 = float(item.get("x1", item.get("base_x", 0.0)))
                        y1 = float(item.get("y1", item.get("base_y", 0.0)))
                        x2 = float(item.get("x2", item.get("warp_x", 0.0)))
                        y2 = float(item.get("y2", item.get("warp_y", 0.0)))
                        score = float(item.get("score", item.get("weight", 1.0)))
                        pairs.append((x1, y1, x2, y2, score))
                    except (TypeError, ValueError):
                        continue
            if pairs:
                return pairs
    return pairs


def _parse_pts_file(path: Path) -> list[tuple[float, float, float, float, float]]:
    """Parse an ENVI .pts file (text or JSON) into (x1, y1, x2, y2, score) tuples."""
    if not path or not path.is_file():
        return []
    text = path.read_text(encoding="utf-8", errors="ignore").strip()
    if not text:
        return []
    # Try JSON first
    if text.startswith("{"):
        try:
            obj = json.loads(text)
            pairs = _extract_pairs_from_pts_obj(obj)
            if pairs:
                return pairs
        except json.JSONDecodeError:
            pass
    # Try ENVI classic text tie point format (4+ numeric columns per data line)
    pairs: list[tuple[float, float, float, float, float]] = []
    for line in text.splitlines():
        s = line.strip()
        if not s or s.startswith(";"):
            continue
        parts = s.replace(",", " ").split()
        if len(parts) >= 4:
            try:
                vals = [float(v) for v in parts[:5]]
                score = vals[4] if len(vals) >= 5 else 1.0
                pairs.append((vals[0], vals[1], vals[2], vals[3], score))
            except ValueError:
                continue
    return pairs


def _fit_affine(src_pts: np.ndarray, dst_pts: np.ndarray) -> tuple[np.ndarray, np.ndarray]:
    """Least-squares 2D affine transform: dst ~= src @ A + t."""
    n = src_pts.shape[0]
    design = np.hstack([src_pts, np.ones((n, 1), dtype=np.float64)])
    coeffs, _, _, _ = np.linalg.lstsq(design, dst_pts, rcond=None)
    return coeffs[:2, :], coeffs[2, :]


def _ransac_affine_filter(
    pairs: list[tuple[float, float, float, float, float]],
    threshold: float,
    max_iters: int = 200,
    seed: int = 42,
) -> tuple[list[dict], dict]:
    """Robust geometric outlier rejection via RANSAC 2D affine reprojection error."""
    if len(pairs) < 3:
        kept = [
            dict(x1=p[0], y1=p[1], x2=p[2], y2=p[3], score=p[4], error=0.0)
            for p in pairs
        ]
        return kept, dict(
            total_points=len(pairs),
            kept_points=len(kept),
            removed_points=0,
            threshold=threshold,
            rmse=0.0,
            method="ransac_affine_insufficient_points",
        )

    arr = np.array(pairs, dtype=np.float64)
    src = arr[:, :2]
    dst = arr[:, 2:4]
    rng = np.random.default_rng(seed)
    best_inliers = np.zeros(len(pairs), dtype=bool)

    for _ in range(min(max_iters, max(20, len(pairs) * 5))):
        idx = rng.choice(len(pairs), size=3, replace=False)
        try:
            a, t = _fit_affine(src[idx], dst[idx])
        except np.linalg.LinAlgError:
            continue
        pred = src @ a + t
        err = np.linalg.norm(pred - dst, axis=1)
        inliers = err <= threshold
        if int(inliers.sum()) > int(best_inliers.sum()):
            best_inliers = inliers

    if int(best_inliers.sum()) >= 3:
        a, t = _fit_affine(src[best_inliers], dst[best_inliers])
    else:
        a, t = _fit_affine(src, dst)
        best_inliers = np.linalg.norm((src @ a + t) - dst, axis=1) <= threshold

    pred = src @ a + t
    errors = np.linalg.norm(pred - dst, axis=1)
    kept: list[dict] = []
    for i, p in enumerate(pairs):
        if best_inliers[i]:
            kept.append(
                dict(
                    x1=float(p[0]),
                    y1=float(p[1]),
                    x2=float(p[2]),
                    y2=float(p[3]),
                    score=float(p[4]),
                    error=round(float(errors[i]), 6),
                )
            )
    rmse = float(np.sqrt(np.mean(errors[best_inliers] ** 2))) if kept else 0.0
    stats = dict(
        total_points=len(pairs),
        kept_points=len(kept),
        removed_points=len(pairs) - len(kept),
        threshold=float(threshold),
        rmse=round(rmse, 6),
        method="ransac_affine_reprojection_filter",
    )
    return kept, stats


def execute(
    name: str,
    source: Path,
    outdir: Path,
    params: dict | None = None,
    secondary: Path | None = None,
    vector: Path | None = None,
) -> dict:
    if name not in ALLOWED:
        raise ValueError(f"不支持的任务: {name}")
    params = params or {}
    threshold = float(params.get("REPROJECTION_ERROR_THRESHOLD", 10.0))
    if not np.isfinite(threshold) or threshold <= 0:
        raise ValueError("重投影误差阈值必须为正数")

    outdir = Path(outdir)
    outdir.mkdir(parents=True, exist_ok=True)

    with tempfile.TemporaryDirectory(prefix="tj_push_") as tmp:
        root = Path(tmp)
        seed_tiepoints_obj = None
        seed_pts_file: Path | None = None
        tiepoint_pairs: list[tuple[float, float, float, float, float]] = []

        if vector is not None and Path(vector).is_file():
            vec_path = Path(vector)
            staged_pts = root / "input_tiepoints.pts"
            shutil.copyfile(vec_path, staged_pts)
            seed_pts_file = staged_pts
            tiepoint_pairs = _parse_pts_file(staged_pts)
            # Do not forward client-defined ENVI factory objects or paths.
            if staged_pts.read_bytes().lstrip().startswith(b'{'):
                if not tiepoint_pairs:
                    raise ValueError("无法读取连接点坐标，请提供 ENVI PTS 数据或第二景影像")
            else:
                seed_tiepoints_obj = {"factory": "TiePointSet", "url": staged_pts.as_posix()}
        elif secondary is not None:
            first_path = _stage(Path(source), root, "primary")
            second_path = _stage(Path(secondary), root, "second")
            seed_out = invoke(
                root,
                "GenerateTiePointsByCrossCorrelation",
                dict(
                    INPUT_RASTER1={"factory": "URLRaster", "url": first_path.as_posix()},
                    INPUT_RASTER2={"factory": "URLRaster", "url": second_path.as_posix()},
                ),
            )
            seed_tiepoints_obj = seed_out.get("OUTPUT_TIEPOINTS")
            if isinstance(seed_tiepoints_obj, dict):
                raw_url = seed_tiepoints_obj.get("url")
                if isinstance(raw_url, str) and Path(raw_url).is_file():
                    seed_pts_file = Path(raw_url)
                    tiepoint_pairs = _parse_pts_file(seed_pts_file)
                if not tiepoint_pairs:
                    tiepoint_pairs = _extract_pairs_from_pts_obj(seed_tiepoints_obj)
        else:
            raise ValueError("请提供第二景影像（SECOND）或已有连接点文件（TIEPOINTS）")

        native_error = ""
        if seed_tiepoints_obj is not None:
            out_pts = root / "pushbroom_filtered.pts"
            opts = dict(
                INPUT_TIEPOINTS=seed_tiepoints_obj,
                REPROJECTION_ERROR_THRESHOLD=threshold,
                OUTPUT_TIEPOINTS_URI=out_pts.as_posix(),
            )
            try:
                result = invoke(root, TASK_NAME, opts)
                files: list[Path] = []
                if out_pts.is_file() and out_pts.stat().st_size > 0:
                    dest = outdir / out_pts.name
                    shutil.copyfile(out_pts, dest)
                    files.append(dest)
                # Also collect any .pts referenced in outputParameters
                tp_out = result.get("OUTPUT_TIEPOINTS")
                if isinstance(tp_out, dict):
                    u = tp_out.get("url")
                    if isinstance(u, str):
                        cand = Path(u)
                        if cand.is_file() and cand.stat().st_size > 0 and cand.resolve().is_relative_to(root.resolve()):
                            dest = outdir / cand.name
                            if dest not in files:
                                shutil.copyfile(cand, dest)
                                files.append(dest)
                if files:
                    return dict(
                        task=TASK_NAME,
                        mode_used="native_envi",
                        summary=f"原版 ENVI {TASK_NAME} 执行成功，阈值 {threshold}，生成 {len(files)} 个文件",
                        threshold=threshold,
                        files=files,
                    )
                native_error = "原版任务未生成有效输出连接点文件"
            except Exception as exc:
                native_error = _sanitize_error(str(exc))
        else:
            native_error = "未能构造原版 ENVITiePointSet 输入对象"

        # Explicit fallback: RANSAC 2D affine reprojection geometric filter
        if not tiepoint_pairs and seed_pts_file is not None:
            tiepoint_pairs = _parse_pts_file(seed_pts_file)
        if not tiepoint_pairs:
            raise ValueError(
                f"原版推扫筛选失败（{native_error}），且未提取到可用于备用几何筛选的连接点"
            )

        kept, stats = _ransac_affine_filter(tiepoint_pairs, threshold=threshold)
        out_json = outdir / "pushbroom_fallback_filtered.json"
        out_pts_txt = outdir / "pushbroom_fallback_filtered.pts"
        payload = dict(
            task=TASK_NAME,
            substituted_with="ransac_affine_reprojection_filter",
            note="替代实现：非原版推扫模型，使用 RANSAC 2D 仿射重投影误差进行几何筛选",
            stats=stats,
            points=kept,
        )
        out_json.write_text(json.dumps(payload, ensure_ascii=False, indent=2), encoding="utf-8")
        lines = ["; ENVI Tie Points (RANSAC affine fallback filter; non-pushbroom)"]
        for pt in kept:
            lines.append(f"{pt['x1']:.6f} {pt['y1']:.6f} {pt['x2']:.6f} {pt['y2']:.6f} {pt['score']:.6f}")
        out_pts_txt.write_text("\n".join(lines) + "\n", encoding="utf-8")

        return dict(
            task=TASK_NAME,
            mode_used="alternative",
            substituted_with="ransac_affine_reprojection_filter",
            original_task_error=native_error,
            summary=(
                f"替代实现（非原版推扫模型）：RANSAC 仿射重投影筛选完成，"
                f"输入 {stats['total_points']} 点，保留 {stats['kept_points']} 点，剔除 {stats['removed_points']} 点，"
                f"RMSE={stats['rmse']}"
            ),
            stats=stats,
            files=[out_pts_txt, out_json],
        )
