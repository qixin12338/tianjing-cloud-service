"""Trusted offline release staging, rollback planning, and safe extraction CLI.

Only reads from a pre-staged trusted releases directory and verifies SHA-256
against an independent ops-approved hashes file. Never executes package code
and never overwrites a running service online.
"""
from __future__ import annotations

import argparse
import hashlib
import json
import os
from pathlib import Path
import re
import tempfile
import time
from typing import Any
import zipfile

_MODULE_DIR = Path(__file__).resolve().parent
_SAFE_ID_RE = re.compile(r"^[A-Za-z0-9\u4e00-\u9fff._-]{1,128}$")
MAX_ARCHIVE_BYTES = 2 * 1024 * 1024 * 1024  # 2 GiB
MAX_EXTRACT_BYTES = 4 * 1024 * 1024 * 1024  # 4 GiB
MAX_ENTRIES = 10_000


def _default_data_dir() -> Path:
    raw = os.environ.get("TJ_DATA_DIR", "").strip()
    return Path(raw) if raw else (_MODULE_DIR / "var")


def _default_releases_dir() -> Path:
    raw = os.environ.get("TJ_RELEASES_DIR", "").strip()
    return Path(raw) if raw else (_default_data_dir() / "releases")


def _default_approved_hashes(releases_dir: Path) -> Path:
    raw = os.environ.get("TJ_APPROVED_HASHES", "").strip()
    return Path(raw) if raw else (releases_dir / "approved_hashes.json")


def _default_plan_path() -> Path:
    return _default_data_dir() / "maintenance" / "switch_plan.json"


def _validate_release_id(release_id: str) -> str:
    if not isinstance(release_id, str) or not _SAFE_ID_RE.fullmatch(release_id) or ".." in release_id:
        raise ValueError("发布包标识无效，禁止路径分隔符或特殊字符")
    return release_id


def _sha256_file(path: Path) -> str:
    h = hashlib.sha256()
    with path.open("rb") as f:
        for chunk in iter(lambda: f.read(65536), b""):
            h.update(chunk)
    return h.hexdigest().lower()


def _load_approved_hashes(path: Path) -> dict[str, str]:
    if not path.is_file() or path.is_symlink():
        return {}
    try:
        raw = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError):
        return {}
    if not isinstance(raw, dict):
        return {}
    out: dict[str, str] = {}
    for k, v in raw.items():
        if isinstance(k, str) and isinstance(v, str) and re.fullmatch(r"[0-9a-fA-F]{64}", v.strip()):
            out[k] = v.strip().lower()
    return out


def _read_plan(plan_path: Path) -> dict[str, Any]:
    if not plan_path.is_file() or plan_path.is_symlink():
        return {}
    try:
        data = json.loads(plan_path.read_text(encoding="utf-8"))
        return data if isinstance(data, dict) else {}
    except (OSError, json.JSONDecodeError):
        return {}


def _atomic_write_json(path: Path, payload: dict[str, Any]) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    fd, tmp_name = tempfile.mkstemp(dir=str(path.parent), prefix=".tj_plan_")
    tmp = Path(tmp_name)
    try:
        os.close(fd)
        tmp.write_text(json.dumps(payload, ensure_ascii=False, indent=2), encoding="utf-8")
        os.replace(tmp, path)
    except Exception:
        tmp.unlink(missing_ok=True)
        raise


def _inspect_archive_meta(archive_path: Path) -> tuple[str, str]:
    """Return (package_kind, version) without executing any code inside the zip."""
    version = archive_path.stem
    try:
        with zipfile.ZipFile(archive_path, "r") as zf:
            names = {n.replace("\\", "/") for n in zf.namelist()}
            if "PACKAGE_MANIFEST.json" in names:
                try:
                    meta = json.loads(zf.read("PACKAGE_MANIFEST.json").decode("utf-8"))
                    if isinstance(meta, dict):
                        v = meta.get("version") or meta.get("release")
                        if isinstance(v, str) and v.strip():
                            version = v.strip()
                except Exception:
                    return "invalid", version
                return "workspace", version

            has_prod_app = "tianjing-cloud/app.py" in names
            has_prod_meta = (
                "tianjing-cloud/SHA256SUMS" in names
                or "tianjing-cloud/release.json" in names
                or "release.json" in names
            )
            if has_prod_app and has_prod_meta:
                for rel_name in ("tianjing-cloud/release.json", "release.json"):
                    if rel_name in names:
                        try:
                            meta = json.loads(zf.read(rel_name).decode("utf-8"))
                            if isinstance(meta, dict):
                                v = meta.get("version") or meta.get("release")
                                if isinstance(v, str) and v.strip():
                                    version = v.strip()
                        except Exception:
                            return "invalid", version
                        break
                return "production", version

            return "invalid", version
    except zipfile.BadZipFile:
        return "invalid", version


def _safe_archive_path(releases_dir: Path, release_id: str) -> Path:
    rid = _validate_release_id(release_id)
    if not releases_dir.is_dir() or releases_dir.is_symlink():
        raise ValueError("可信发布目录不存在或为符号链接")
    candidate = releases_dir / rid
    if candidate.is_symlink():
        raise ValueError("禁止使用符号链接发布包")
    resolved = candidate.resolve()
    if not resolved.is_relative_to(releases_dir.resolve()) or not resolved.is_file():
        raise ValueError(f"未在可信发布目录找到发布包: {rid}")
    if resolved.suffix.lower() != ".zip":
        raise ValueError("发布包必须为 .zip 归档文件")
    if resolved.stat().st_size > MAX_ARCHIVE_BYTES:
        raise ValueError("发布包超过 2 GiB 安全上限")
    return resolved


def list_releases(
    releases_dir: Path | None = None,
    approved_hashes_path: Path | None = None,
    plan_path: Path | None = None,
) -> list[dict[str, Any]]:
    rdir = Path(releases_dir) if releases_dir is not None else _default_releases_dir()
    if not rdir.is_dir() or rdir.is_symlink():
        return []
    ah_path = Path(approved_hashes_path) if approved_hashes_path is not None else _default_approved_hashes(rdir)
    approved = _load_approved_hashes(ah_path)
    plan = _read_plan(Path(plan_path) if plan_path is not None else _default_plan_path())
    planned_id = plan.get("id")
    planned_action = plan.get("action")

    items: list[dict[str, Any]] = []
    for p in sorted(rdir.iterdir()):
        if p.suffix.lower() != ".zip" or p.is_symlink() or not p.is_file():
            continue
        rid = p.name
        if not _SAFE_ID_RE.fullmatch(rid) or ".." in rid:
            continue
        st = p.stat()
        digest = _sha256_file(p)
        verified = rid in approved and approved[rid] == digest
        _, version = _inspect_archive_meta(p)
        if not verified:
            status = "unverified"
        elif planned_id == rid and planned_action == "stage":
            status = "staged"
        elif planned_id == rid and planned_action == "rollback":
            status = "rollback_planned"
        else:
            status = "available"
        items.append({
            "id": rid,
            "version": version,
            "time": int(st.st_mtime),
            "verified": verified,
            "status": status,
        })
    return items


def _create_plan(
    action: str,
    release_id: str,
    releases_dir: Path | None = None,
    approved_hashes_path: Path | None = None,
    plan_path: Path | None = None,
) -> str:
    rdir = Path(releases_dir) if releases_dir is not None else _default_releases_dir()
    archive = _safe_archive_path(rdir, release_id)
    ah_path = Path(approved_hashes_path) if approved_hashes_path is not None else _default_approved_hashes(rdir)
    approved = _load_approved_hashes(ah_path)
    if release_id not in approved:
        raise ValueError(f"发布包 {release_id} 未在运维批准哈希清单中登记")
    actual_hash = _sha256_file(archive)
    if actual_hash != approved[release_id]:
        raise ValueError(f"发布包 {release_id} SHA-256 校验失败，已拒绝")

    pkg_kind, version = _inspect_archive_meta(archive)
    if pkg_kind == "invalid":
        raise ValueError("发布包结构不符合已知生产包或工作台包格式，或归档已损坏")

    ppath = Path(plan_path) if plan_path is not None else _default_plan_path()
    plan = {
        "action": action,
        "id": release_id,
        "version": version,
        "package_kind": pkg_kind,
        "sha256": actual_hash,
        "time": int(time.time()),
        "offline_only": True,
    }
    _atomic_write_json(ppath, plan)
    label = "更新暂存" if action == "stage" else "版本回退"
    return f"已生成离线{label}计划：{release_id}（版本 {version}，SHA-256 已校验），请使用运维 CLI 离线切换"


def stage(
    release_id: str,
    releases_dir: Path | None = None,
    approved_hashes_path: Path | None = None,
    plan_path: Path | None = None,
) -> str:
    return _create_plan("stage", release_id, releases_dir, approved_hashes_path, plan_path)


def rollback(
    release_id: str,
    releases_dir: Path | None = None,
    approved_hashes_path: Path | None = None,
    plan_path: Path | None = None,
) -> str:
    return _create_plan("rollback", release_id, releases_dir, approved_hashes_path, plan_path)


def apply_plan_offline(
    plan_path: Path,
    target_root: Path,
    releases_dir: Path | None = None,
    approved_hashes_path: Path | None = None,
) -> Path:
    """Verify and safely extract the planned archive into a new versioned directory."""
    plan = _read_plan(Path(plan_path))
    rid = plan.get("id")
    expected_sha = plan.get("sha256")
    if not rid or not expected_sha:
        raise ValueError("切换计划文件缺失或损坏")

    rdir = Path(releases_dir) if releases_dir is not None else _default_releases_dir()
    archive = _safe_archive_path(rdir, rid)
    ah_path = Path(approved_hashes_path) if approved_hashes_path is not None else _default_approved_hashes(rdir)
    approved = _load_approved_hashes(ah_path)
    actual_sha = _sha256_file(archive)
    if approved.get(rid) != actual_sha or actual_sha != expected_sha:
        raise ValueError("发布包 SHA-256 与批准清单或切换计划不一致")

    safe_ver = re.sub(r"[^A-Za-z0-9\u4e00-\u9fff._-]", "_", str(plan.get("version") or "release"))
    safe_stem = re.sub(r"[^A-Za-z0-9\u4e00-\u9fff._-]", "_", Path(rid).stem)
    dest_dir = Path(target_root).resolve() / f"{safe_ver}-{safe_stem}"
    if dest_dir.exists():
        raise ValueError("目标版本目录已存在，拒绝覆盖")
    dest_dir.mkdir(parents=True, exist_ok=False)

    with zipfile.ZipFile(archive, "r") as zf:
        infos = zf.infolist()
        if len(infos) > MAX_ENTRIES:
            raise ValueError("发布包条目数量超过安全上限")
        if sum(i.file_size for i in infos) > MAX_EXTRACT_BYTES:
            raise ValueError("发布包解压总大小超过安全上限")

        for info in infos:
            rel = info.filename.replace("\\", "/")
            if rel.startswith("/") or ".." in rel.split("/") or re.match(r"^[A-Za-z]:", rel):
                raise ValueError(f"检测到非法归档路径: {info.filename}")
            # Reject symlinks stored in zip unix mode
            if (info.external_attr >> 16) & 0o170000 == 0o120000:
                raise ValueError(f"禁止归档内包含符号链接: {info.filename}")
            target = (dest_dir / rel).resolve()
            if not target.is_relative_to(dest_dir):
                raise ValueError(f"归档路径越界: {info.filename}")
            if info.is_dir():
                target.mkdir(parents=True, exist_ok=True)
            else:
                target.parent.mkdir(parents=True, exist_ok=True)
                with zf.open(info, "r") as src, target.open("wb") as out:
                    while True:
                        chunk = src.read(65536)
                        if not chunk:
                            break
                        out.write(chunk)
    return dest_dir


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="田镜离线版本切换与校验工具")
    sub = parser.add_subparsers(dest="cmd", required=True)
    p_apply = sub.add_parser("apply-plan", help="校验并解压离线切换计划至新版本目录")
    p_apply.add_argument("--plan", required=True, help="switch_plan.json 路径")
    p_apply.add_argument("--target-root", required=True, help="新版本解压父目录")
    p_apply.add_argument("--releases-dir", default=None, help="可信发布目录")
    p_apply.add_argument("--approved-hashes", default=None, help="独立批准哈希清单路径")

    args = parser.parse_args(argv)
    if args.cmd == "apply-plan":
        dest = apply_plan_offline(
            Path(args.plan),
            Path(args.target_root),
            Path(args.releases_dir) if args.releases_dir else None,
            Path(args.approved_hashes) if args.approved_hashes else None,
        )
        print(json.dumps({"ok": True, "extracted_dir": str(dest)}, ensure_ascii=False))
        return 0
    return 1


if __name__ == "__main__":
    raise SystemExit(main())
