"""Atomic local SQLite + workspace backup, SHA-256 verification, and offline restore."""
from __future__ import annotations

import hashlib
import io
import json
import os
from pathlib import Path
import re
import shutil
import sqlite3
import sys
import tarfile
from tempfile import TemporaryDirectory
import time
from typing import Any

import db

_SAFE_ID_RE = re.compile(r"^[A-Za-z0-9_-]{8,80}$")
_EXCLUDED_DIRS = frozenset({"scratch", "backups", "releases", "maintenance", ".venv", "__pycache__", "node_modules"})
_EXCLUDED_SUFFIXES = frozenset({".tmp", ".lock", ".wal", ".shm", ".journal", ".log"})
_EXCLUDED_NAMES = frozenset({"cloud.db", "cloud.db-wal", "cloud.db-shm", "cloud.db-journal"})


def _backup_dir() -> Path:
    raw = os.getenv("TJ_BACKUP_DIR")
    return Path(raw).resolve() if raw else (db.DATA / "backups").resolve()


def _sqlite_path() -> Path:
    if not db.DSN.startswith("sqlite:///"):
        raise ValueError("当前为非 SQLite 数据库环境，本机备份模块未接入")
    return Path(db.DSN[len("sqlite:///"):]).resolve()


def _ensure_local_supported() -> None:
    if db.PROD or db.engine.dialect.name != "sqlite" or os.getenv("TJ_STORAGE") == "s3":
        raise ValueError("当前为生产 PostgreSQL/S3 环境，本机离线备份未接入，已禁用")


def _validate_id(backup_id: str) -> str:
    if not isinstance(backup_id, str) or not _SAFE_ID_RE.match(backup_id.strip()):
        raise ValueError("无效的备份标识")
    return backup_id.strip()


def _sha256_bytes(data: bytes) -> str:
    return hashlib.sha256(data).hexdigest()


def _sha256_file(path: Path) -> str:
    h = hashlib.sha256()
    with path.open("rb") as f:
        while True:
            chunk = f.read(65536)
            if not chunk:
                break
            h.update(chunk)
    return h.hexdigest()


def _is_relative_to(path: Path, base: Path) -> bool:
    try:
        path.resolve().relative_to(base.resolve())
        return True
    except ValueError:
        return False


def _iter_workspace_files(data_dir: Path, backup_dir: Path) -> list[tuple[Path, str]]:
    items: list[tuple[Path, str]] = []
    for root, dirs, files in os.walk(data_dir, followlinks=False):
        root_p = Path(root)
        dirs[:] = [
            d for d in sorted(dirs)
            if d not in _EXCLUDED_DIRS
            and not (root_p / d).is_symlink()
            and not _is_relative_to(root_p / d, backup_dir)
            and not _is_relative_to(root_p / d, db.TEMP)
        ]
        for fname in sorted(files):
            fp = root_p / fname
            if fp.is_symlink():
                continue
            if fname in _EXCLUDED_NAMES:
                continue
            if any(fname.endswith(sfx) for sfx in _EXCLUDED_SUFFIXES):
                continue
            if _is_relative_to(fp, backup_dir) or _is_relative_to(fp, db.TEMP):
                continue
            rel = fp.resolve().relative_to(data_dir.resolve()).as_posix()
            items.append((fp, rel))
    return items


def _atomic_write_json(path: Path, payload: dict[str, Any]) -> None:
    tmp = path.with_suffix(path.suffix + ".tmp")
    tmp.write_text(json.dumps(payload, ensure_ascii=False, indent=2), encoding="utf-8")
    os.replace(tmp, path)


def list_backups() -> list[dict[str, Any]]:
    bdir = _backup_dir()
    if not bdir.is_dir():
        return []
    out: list[dict[str, Any]] = []
    for mf in bdir.glob("*.manifest.json"):
        if mf.is_symlink():
            continue
        try:
            meta = json.loads(mf.read_text(encoding="utf-8"))
            bid = str(meta.get("id") or "")
            if not _SAFE_ID_RE.match(bid):
                continue
            archive = bdir / f"{bid}.tar.gz"
            if not archive.is_file() or archive.is_symlink():
                continue
            out.append({
                "id": bid,
                "time": int(meta.get("time") or int(archive.stat().st_mtime)),
                "size": int(archive.stat().st_size),
                "verified": bool(meta.get("verified", False)),
            })
        except (OSError, ValueError, TypeError):
            continue
    out.sort(key=lambda x: x["time"], reverse=True)
    return out


def create_backup() -> str:
    _ensure_local_supported()
    data_dir = db.DATA.resolve()
    bdir = _backup_dir()
    bdir.mkdir(parents=True, exist_ok=True)
    db_file = _sqlite_path()
    now_ts = int(time.time())
    backup_id = f"bk_{time.strftime('%Y%m%d_%H%M%S', time.gmtime(now_ts))}_{os.urandom(3).hex()}"
    archive_path = bdir / f"{backup_id}.tar.gz"
    tmp_archive = bdir / f"{backup_id}.tar.gz.tmp"
    manifest_path = bdir / f"{backup_id}.manifest.json"

    try:
        with TemporaryDirectory(prefix="tj_bk_") as td:
            scratch = Path(td)
            snap_db = scratch / "cloud.db"
            hashes: dict[str, str] = {}

            if db_file.is_file():
                src_conn = sqlite3.connect(f"file:{db_file.as_posix()}?mode=ro", uri=True, timeout=30)
                try:
                    dst_conn = sqlite3.connect(str(snap_db))
                    try:
                        src_conn.backup(dst_conn)
                    finally:
                        dst_conn.close()
                finally:
                    src_conn.close()
                hashes["cloud.db"] = _sha256_file(snap_db)

            ws_files = _iter_workspace_files(data_dir, bdir)
            for fp, rel in ws_files:
                hashes[f"files/{rel}"] = _sha256_file(fp)

            manifest = {
                "id": backup_id,
                "time": now_ts,
                "verified": False,
                "database": "sqlite",
                "storage": "local",
                "hashes": hashes,
            }
            manifest_bytes = json.dumps(manifest, ensure_ascii=False, indent=2).encode("utf-8")

            with tarfile.open(tmp_archive, "w:gz") as tf:
                if snap_db.is_file():
                    tf.add(snap_db, arcname="cloud.db", recursive=False)
                for fp, rel in ws_files:
                    tf.add(fp, arcname=f"files/{rel}", recursive=False)
                info = tarfile.TarInfo(name="manifest.json")
                info.size = len(manifest_bytes)
                info.mtime = now_ts
                tf.addfile(info, io.BytesIO(manifest_bytes))

        os.replace(tmp_archive, archive_path)
        _atomic_write_json(manifest_path, {**manifest, "size": archive_path.stat().st_size})
        verify_backup(backup_id)
        size = archive_path.stat().st_size
        return f"已创建并校验备份 {backup_id}（{size} 字节，{len(hashes)} 个文件）"
    except ValueError:
        tmp_archive.unlink(missing_ok=True)
        raise
    except Exception as exc:
        tmp_archive.unlink(missing_ok=True)
        raise ValueError(f"创建备份失败: {exc}") from exc


def _check_member_safe(member: tarfile.TarInfo) -> None:
    if member.issym() or member.islnk():
        raise ValueError(f"备份包含不安全的链接项: {member.name}")
    name = member.name
    if not name or name.startswith("/") or name.startswith("\\") or ".." in Path(name).parts or ":" in name:
        raise ValueError(f"备份包含非法路径项: {name}")


def verify_backup(backup_id: str) -> str:
    bid = _validate_id(backup_id)
    bdir = _backup_dir()
    archive_path = bdir / f"{bid}.tar.gz"
    manifest_path = bdir / f"{bid}.manifest.json"
    if not archive_path.is_file() or archive_path.is_symlink():
        raise ValueError(f"未找到备份文件: {bid}")

    try:
        with tarfile.open(archive_path, "r:gz") as tf:
            members = tf.getmembers()
            by_name: dict[str, tarfile.TarInfo] = {}
            for m in members:
                _check_member_safe(m)
                if m.isfile():
                    by_name[m.name] = m
            if "manifest.json" not in by_name:
                raise ValueError("备份缺少 manifest.json")
            mf_file = tf.extractfile(by_name["manifest.json"])
            if mf_file is None:
                raise ValueError("无法读取 manifest.json")
            manifest = json.loads(mf_file.read().decode("utf-8"))
            hashes = manifest.get("hashes")
            if not isinstance(hashes, dict):
                raise ValueError("manifest.json 缺少有效的 hashes 表")

            for rel, expected_sha in hashes.items():
                if rel not in by_name:
                    raise ValueError(f"备份缺失文件: {rel}")
                fobj = tf.extractfile(by_name[rel])
                if fobj is None:
                    raise ValueError(f"无法读取备份成员: {rel}")
                h = hashlib.sha256()
                while True:
                    chunk = fobj.read(65536)
                    if not chunk:
                        break
                    h.update(chunk)
                if h.hexdigest() != expected_sha:
                    raise ValueError(f"文件哈希校验失败: {rel}")

            if "cloud.db" in by_name:
                with TemporaryDirectory(prefix="tj_bk_verify_") as td:
                    tmp_db = Path(td) / "cloud.db"
                    fobj = tf.extractfile(by_name["cloud.db"])
                    assert fobj is not None
                    with tmp_db.open("wb") as out_f:
                        shutil.copyfileobj(fobj, out_f, 65536)
                    conn = sqlite3.connect(f"file:{tmp_db.as_posix()}?mode=ro", uri=True)
                    try:
                        row = conn.execute("PRAGMA integrity_check").fetchone()
                        if not row or row[0] != "ok":
                            raise ValueError(f"SQLite 完整性校验失败: {row}")
                    finally:
                        conn.close()

        manifest["verified"] = True
        manifest["size"] = archive_path.stat().st_size
        _atomic_write_json(manifest_path, manifest)
        return f"备份 {bid} 校验通过（{len(hashes)} 个文件哈希及 SQLite 完整性一致）"
    except Exception as exc:
        if manifest_path.is_file() and not manifest_path.is_symlink():
            try:
                old_meta = json.loads(manifest_path.read_text(encoding="utf-8"))
                if isinstance(old_meta, dict) and old_meta.get("verified") is not False:
                    old_meta["verified"] = False
                    _atomic_write_json(manifest_path, old_meta)
            except (OSError, ValueError):
                pass
        if isinstance(exc, ValueError):
            raise
        raise ValueError(f"备份校验失败: {exc}") from exc


def _sanitize_restored_db(restored_db: Path) -> None:
    """Clear stale busy lock and sessions ONLY on the offline-restored copy; keep maintenance mode."""
    if not restored_db.is_file():
        return
    conn = sqlite3.connect(str(restored_db))
    try:
        tables = {r[0] for r in conn.execute("SELECT name FROM sqlite_master WHERE type='table'").fetchall()}
        if "sessions" in tables:
            conn.execute("DELETE FROM sessions")
        if "system_state" in tables:
            row = conn.execute("SELECT value FROM system_state WHERE key='maintenance'").fetchone()
            if row and row[0] is not None:
                val = json.loads(row[0]) if isinstance(row[0], str) else row[0]
                if isinstance(val, dict):
                    val["busy"] = ""
                    val["busy_at"] = 0.0
                    conn.execute(
                        "UPDATE system_state SET value=? WHERE key='maintenance'",
                        (json.dumps(val, ensure_ascii=False),),
                    )
        conn.commit()
    finally:
        conn.close()


def restore_backup(backup_id: str, target_dir: str | Path) -> str:
    """Offline safe restore into a NEW EMPTY directory (never overwrites db.DATA)."""
    bid = _validate_id(backup_id)
    dest = Path(target_dir).resolve()
    if _is_relative_to(dest, db.DATA.resolve()):
        raise ValueError("禁止直接恢复到运行中的 db.DATA 目录，请指定新的空目录")
    if dest.exists() and any(dest.iterdir()):
        raise ValueError("恢复目标目录必须为空目录")

    verify_backup(bid)
    archive_path = _backup_dir() / f"{bid}.tar.gz"
    dest.mkdir(parents=True, exist_ok=True)
    with tarfile.open(archive_path, "r:gz") as tf:
        for m in tf.getmembers():
            _check_member_safe(m)
            if not m.isfile():
                continue
            if m.name == "cloud.db":
                out_fp = dest / "cloud.db"
            elif m.name.startswith("files/"):
                rel = m.name[len("files/"):]
                out_fp = (dest / rel).resolve()
                if not _is_relative_to(out_fp, dest):
                    raise ValueError(f"非法恢复路径: {m.name}")
            else:
                continue
            out_fp.parent.mkdir(parents=True, exist_ok=True)
            fobj = tf.extractfile(m)
            if fobj is not None:
                with out_fp.open("wb") as out_f:
                    shutil.copyfileobj(fobj, out_f, 65536)
    _sanitize_restored_db(dest / "cloud.db")
    return f"已离线安全恢复备份 {bid} 到新目录 {dest}"


if __name__ == "__main__":
    if len(sys.argv) == 4 and sys.argv[1] == "restore":
        print(restore_backup(sys.argv[2], sys.argv[3]))
    else:
        print("用法: python -B maintenance_backup.py restore <备份ID> <新的空目录>")
