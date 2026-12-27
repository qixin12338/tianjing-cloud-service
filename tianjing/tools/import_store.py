from contextlib import contextmanager
import datetime
import hashlib
import json
import os
import shutil
import tempfile
import threading
import uuid
from pathlib import Path
from typing import BinaryIO

if os.name == "nt":
    import msvcrt
else:
    import fcntl

MAX_UPLOAD_FILE_BYTES = 3 * 1024 * 1024 * 1024  # 3 GiB
MAX_BATCH_BYTES = 3 * 1024 * 1024 * 1024  # 3 GiB
CHUNK_SIZE = 256 * 1024

_WINDOWS_ILLEGAL_CHARS = frozenset('<>:"/\\|?*')

WINDOWS_RESERVED_NAMES = {
    "CON", "PRN", "AUX", "NUL",
    "COM1", "COM2", "COM3", "COM4", "COM5", "COM6", "COM7", "COM8", "COM9",
    "LPT1", "LPT2", "LPT3", "LPT4", "LPT5", "LPT6", "LPT7", "LPT8", "LPT9",
}


def _validate_uuid(val: str, label: str) -> str:
    if not isinstance(val, str):
        raise ValueError(f"{label} 必须为 UUID 字符串")
    try:
        parsed = uuid.UUID(val)
    except ValueError as exc:
        raise ValueError(f"{label} 不是有效的 UUID") from exc
    return str(parsed)


def _validate_filename(name: str) -> str:
    if not isinstance(name, str) or not name.strip():
        raise ValueError("文件名不能为空")
    if name != name.strip() or name.endswith(".") or name.endswith(" "):
        raise ValueError("文件名不能包含首尾空格或结尾点号")
    if ".." in name or any(ord(ch) < 32 or ch in _WINDOWS_ILLEGAL_CHARS for ch in name):
        raise ValueError("文件名包含非法路径、ADS 或系统禁止字符")
    base_name = name.split(".", 1)[0].upper()
    stem = Path(name).stem.upper()
    if stem in WINDOWS_RESERVED_NAMES or base_name in WINDOWS_RESERVED_NAMES or name.upper() in WINDOWS_RESERVED_NAMES:
        raise ValueError("文件名使用了系统保留名称")
    return name


def _now_iso() -> str:
    return datetime.datetime.now(datetime.timezone.utc).isoformat()


def _run_preflight(files: list[Path], options: dict, county_boundary_path: Path) -> dict:
    from intake_preflight import preflight
    return preflight(files, options, county_boundary_path)


def _canonical_uuid(raw: object) -> str | None:
    if not isinstance(raw, str):
        return None
    try:
        parsed = str(uuid.UUID(raw))
    except ValueError:
        return None
    return parsed if raw == parsed else None


def _is_link_or_junction(path: Path) -> bool:
    if path.is_symlink():
        return True
    if hasattr(os.path, "isjunction"):
        try:
            return os.path.isjunction(path)
        except OSError:
            return False
    return False


def _safe_rmtree_no_follow(path: Path) -> None:
    if _is_link_or_junction(path):
        return
    if not path.exists():
        return
    for entry in list(path.iterdir()):
        if _is_link_or_junction(entry):
            try:
                if os.name == "nt" and entry.is_dir():
                    os.rmdir(entry)
                else:
                    entry.unlink(missing_ok=True)
            except OSError:
                pass
        elif entry.is_dir():
            _safe_rmtree_no_follow(entry)
        else:
            entry.unlink(missing_ok=True)
    path.rmdir()


class ImportStore:
    def __init__(self, imagery_dir: Path) -> None:
        raw_imagery = Path(imagery_dir)
        if _is_link_or_junction(raw_imagery):
            raise ValueError("出于安全策略，拒绝符号链接或目录连接")
        self.imagery_dir = raw_imagery.resolve()
        self.root = self.imagery_dir / "projects" / "rongcheng"
        self.staging_dir = self.root / "staging"
        self.sessions_dir = self.root / "sessions"
        self.permanent_dir = self.root / "permanent"
        self.instances_dir = Path(tempfile.gettempdir()) / "tianjing-import-locks"
        self.permanent_manifest = self.permanent_dir / "manifest.json"
        self.instance_id = str(uuid.uuid4())
        self._instance_lock_file = None
        self._instance_lock_path = self.instances_dir / f"{self.instance_id}.lock"
        self._lock = threading.RLock()
        self._readers = threading.Condition()
        self._reading = 0
        self._preflights: dict[tuple[str, str], dict] = {}
        self._ensure_safe_store_dirs()
        self._acquire_instance_lock()
        self._startup_sweep()

    def _ensure_safe_store_dirs(self) -> None:
        for path in (
            self.imagery_dir,
            self.imagery_dir / "projects",
            self.root,
            self.staging_dir,
            self.sessions_dir,
            self.permanent_dir,
        ):
            if path.exists() and _is_link_or_junction(path):
                raise ValueError("出于安全策略，拒绝符号链接或目录连接")
            if _is_link_or_junction(path):
                raise ValueError("出于安全策略，拒绝符号链接或目录连接")

    def _acquire_instance_lock(self) -> None:
        self.instances_dir.mkdir(parents=True, exist_ok=True)
        fh = self._instance_lock_path.open("a+b")
        fh.seek(0, os.SEEK_END)
        if fh.tell() == 0:
            fh.write(b"1")
            fh.flush()
        fh.seek(0)
        if os.name == "nt":
            msvcrt.locking(fh.fileno(), msvcrt.LK_NBLCK, 1)
        else:
            fcntl.flock(fh.fileno(), fcntl.LOCK_EX | fcntl.LOCK_NB)
        self._instance_lock_file = fh

    def close(self) -> None:
        fh = self._instance_lock_file
        if fh is not None:
            self._instance_lock_file = None
            try:
                if os.name == "nt":
                    fh.seek(0)
                    msvcrt.locking(fh.fileno(), msvcrt.LK_UNLCK, 1)
                else:
                    fcntl.flock(fh.fileno(), fcntl.LOCK_UN)
            except OSError:
                pass
            try:
                fh.close()
            except OSError:
                pass
            try:
                self._instance_lock_path.unlink(missing_ok=True)
            except OSError:
                pass

    def __del__(self) -> None:
        self.close()

    def _is_instance_alive(self, owner_instance_id: str) -> bool:
        canon_inst = _canonical_uuid(owner_instance_id)
        if canon_inst is None:
            return True
        if canon_inst == self.instance_id:
            return True
        lock_path = self.instances_dir / f"{canon_inst}.lock"
        if _is_link_or_junction(lock_path):
            return True
        if not lock_path.resolve(strict=False).is_relative_to(self.instances_dir.resolve()):
            return True
        if not lock_path.exists():
            return False
        try:
            with lock_path.open("r+b") as fh:
                fh.seek(0)
                if os.name == "nt":
                    msvcrt.locking(fh.fileno(), msvcrt.LK_NBLCK, 1)
                    fh.seek(0)
                    msvcrt.locking(fh.fileno(), msvcrt.LK_UNLCK, 1)
                else:
                    fcntl.flock(fh.fileno(), fcntl.LOCK_EX | fcntl.LOCK_NB)
                    fcntl.flock(fh.fileno(), fcntl.LOCK_UN)
        except OSError:
            return True
        try:
            lock_path.unlink(missing_ok=True)
        except OSError:
            pass
        return False

    def _write_owner_marker(self, session_dir: Path, session: str) -> None:
        session_dir.mkdir(parents=True, exist_ok=True)
        marker_path = session_dir / ".owner.json"
        if _is_link_or_junction(marker_path):
            raise ValueError("出于安全策略，拒绝符号链接")
        self._write_json(
            marker_path,
            {
                "projectId": "rongcheng",
                "instanceId": self.instance_id,
                "pid": os.getpid(),
                "session": session,
                "updatedAt": _now_iso(),
            },
        )

    def _startup_sweep(self) -> None:
        self.staging_dir.mkdir(parents=True, exist_ok=True)
        self.sessions_dir.mkdir(parents=True, exist_ok=True)
        self.permanent_dir.mkdir(parents=True, exist_ok=True)
        if not self.permanent_manifest.exists():
            self._write_json(self.permanent_manifest, {"items": []})

        for base_dir in (self.staging_dir, self.sessions_dir):
            base_resolved = base_dir.resolve()
            for child in list(base_dir.iterdir()):
                if _is_link_or_junction(child) or not child.is_dir():
                    continue
                child_uuid = _canonical_uuid(child.name)
                if child_uuid is None:
                    continue
                if not child.resolve(strict=False).is_relative_to(base_resolved):
                    continue
                marker_path = child / ".owner.json"
                if _is_link_or_junction(marker_path) or not marker_path.is_file():
                    continue
                try:
                    owner = json.loads(marker_path.read_text(encoding="utf-8"))
                except (OSError, UnicodeDecodeError, json.JSONDecodeError):
                    continue
                if not isinstance(owner, dict) or owner.get("projectId") != "rongcheng":
                    continue
                owner_inst = _canonical_uuid(owner.get("instanceId"))
                owner_session = _canonical_uuid(owner.get("session"))
                if owner_inst is None or owner_session != child_uuid:
                    continue
                if not self._is_instance_alive(owner_inst):
                    try:
                        _safe_rmtree_no_follow(child)
                    except OSError:
                        continue

    def _write_json(self, path: Path, data: dict) -> None:
        tmp = path.with_suffix(".tmp")
        tmp.write_text(json.dumps(data, ensure_ascii=False, indent=2), encoding="utf-8")
        tmp.replace(path)

    def _read_json(self, path: Path) -> dict:
        if not path.exists():
            return {"items": []}
        return json.loads(path.read_text(encoding="utf-8"))

    def _session_manifest_path(self, session: str) -> Path:
        return self.sessions_dir / session / "manifest.json"

    def _load_scope_items(self, session: str, permanent: bool) -> list[dict]:
        path = self.permanent_manifest if permanent else self._session_manifest_path(session)
        return self._read_json(path).get("items", [])

    def _save_scope_items(self, session: str, permanent: bool, items: list[dict]) -> None:
        path = self.permanent_manifest if permanent else self._session_manifest_path(session)
        path.parent.mkdir(parents=True, exist_ok=True)
        if not permanent:
            self._write_owner_marker(self.sessions_dir / session, session)
        self._write_json(path, {"items": items})

    def _ensure_safe_path(self, base: Path, target: Path) -> Path:
        if base.is_symlink() or target.is_symlink():
            raise ValueError("出于安全策略，拒绝符号链接")
        resolved = target.resolve(strict=False)
        if not resolved.is_relative_to(base.resolve()):
            raise ValueError("检测到非法越界路径")
        return resolved

    def upload(self, session: str, batch: str, name: str, stream: BinaryIO, size: int) -> dict:
        session = _validate_uuid(session, "session")
        batch = _validate_uuid(batch, "batch")
        name = _validate_filename(name)
        if not isinstance(size, int) or size <= 0 or size > MAX_UPLOAD_FILE_BYTES:
            raise ValueError("上传文件大小超出限制（1B - 3GiB）")

        with self._lock:
            self._preflights.pop((session, batch), None)
            session_staging = self.staging_dir / session
            self._write_owner_marker(session_staging, session)
            batch_dir = session_staging / batch
            batch_dir.mkdir(parents=True, exist_ok=True)
            existing_total = 0
            for p in batch_dir.iterdir():
                if p.is_symlink():
                    raise ValueError("出于安全策略，拒绝符号链接")
                if p.is_file():
                    existing_total += p.stat().st_size
            if existing_total + size > MAX_BATCH_BYTES:
                raise ValueError("批次总大小超过 3 GiB 上限")

            dest = batch_dir / name
            self._ensure_safe_path(batch_dir, dest)
            if dest.exists() or dest.is_symlink():
                raise ValueError(f"暂存区已存在同名文件：{name}")

            tmp_dest = batch_dir / f".{uuid.uuid4().hex}.part"
            hasher = hashlib.sha256()
            received = 0
            try:
                with tmp_dest.open("wb") as out:
                    while True:
                        chunk = stream.read(CHUNK_SIZE)
                        if not chunk:
                            break
                        received += len(chunk)
                        if received > size:
                            raise ValueError("实际上传字节数超过声明大小")
                        hasher.update(chunk)
                        out.write(chunk)

                if received != size:
                    raise ValueError("实际上传字节数与声明大小不一致")

                tmp_dest.replace(dest)
            except Exception:
                tmp_dest.unlink(missing_ok=True)
                raise

            return {
                "name": name,
                "size": received,
                "sha256": hasher.hexdigest(),
            }

    def _compute_batch_digest(self, files: list[Path]) -> str:
        hasher = hashlib.sha256()
        for p in sorted(files, key=lambda x: x.name):
            if p.is_symlink():
                raise ValueError("出于安全策略，拒绝符号链接")
            hasher.update(p.name.encode("utf-8"))
            hasher.update(b"\x00")
            with p.open("rb") as f:
                while True:
                    chunk = f.read(CHUNK_SIZE)
                    if not chunk:
                        break
                    hasher.update(chunk)
        return f"sha256:{hasher.hexdigest()}"

    def _validate_dictionary(self, dictionary: dict, expected_resource_id: str | None, preflight_info: dict | None) -> None:
        if not isinstance(dictionary, dict):
            raise ValueError("dictionary 必须为对象")
        if dictionary.get("projectId") != "rongcheng":
            raise ValueError("dictionary.projectId 必须为 rongcheng")
        if expected_resource_id and dictionary.get("resourceId") != expected_resource_id:
            raise ValueError("dictionary.resourceId 与批次或资源标识不一致")
        rows = dictionary.get("rows")
        if not isinstance(rows, list):
            raise ValueError("dictionary.rows 必须为列表")
        info_year = preflight_info.get("year") if preflight_info else None
        seen_keys: set[tuple[str, str, int | None]] = set()
        non_manual_keys: set[tuple[str, str, int | None, int | None]] = set()

        for r in rows:
            if not isinstance(r, dict):
                raise ValueError("dictionary.rows 每项必须为对象")
            r_year = r.get("year") if r.get("year") is not None else info_year
            dup_key = (type(r.get("code")).__name__, str(r.get("code")), r_year)
            if dup_key in seen_keys:
                raise ValueError("字典中存在重复的 code/year 记录")
            seen_keys.add(dup_key)

            if r.get("source") == "manual":
                if r.get("count") is not None:
                    raise ValueError("手工类别不可携带数量 count")
            else:
                non_manual_keys.add(
                    (
                        type(r.get("code")).__name__,
                        str(r.get("code")),
                        r_year,
                        r.get("count"),
                    )
                )

        if preflight_info and preflight_info.get("classes"):
            pre_keys = {
                (
                    type(c.get("code")).__name__,
                    str(c.get("code")),
                    c.get("year") if c.get("year") is not None else info_year,
                    c.get("count"),
                )
                for c in preflight_info["classes"]
            }
            if pre_keys != non_manual_keys:
                raise ValueError("字典原始类别 code/year/count 与预检结果不一致")

    def _find_item(self, session: str, item_id: str) -> tuple[bool, int, list[dict], dict]:
        for permanent in (True, False):
            items = self._load_scope_items(session, permanent)
            for idx, item in enumerate(items):
                if item.get("id") == item_id:
                    return permanent, idx, items, item
        raise ValueError("未找到指定的导入记录")

    def _deactivate_same_kind_year(self, items: list[dict], kind: str, year: int | None, except_id: str) -> None:
        index = next((i.get("info", {}).get("indexType", "") for i in items if i.get("id") == except_id), "")
        for item in items:
            if kind == "imagery" and item.get("info", {}).get("indexType", "") != index:
                continue
            if item.get("id") != except_id and item.get("kind") == kind and item.get("year") == year:
                item["active"] = False

    def action(self, action: str, data: dict) -> dict:
        if not isinstance(data, dict):
            raise ValueError("请求体必须为 JSON 对象")
        session = _validate_uuid(data.get("session", ""), "session")

        with self._lock:
            if action in ("clear", "delete"):
                # Keep new readers out while existing GDAL file handles close.
                with self._readers:
                    if not self._readers.wait_for(lambda: self._reading == 0, timeout=15):
                        raise ValueError("地图仍在读取影像，请稍后重试清理")
            if action == "preflight":
                batch = _validate_uuid(data.get("batch", ""), "batch")
                self._preflights.pop((session, batch), None)
                options = data.get("options") or {}
                if not isinstance(options, dict):
                    raise ValueError("options 必须为对象")
                batch_dir = self.staging_dir / session / batch
                if not batch_dir.exists():
                    raise ValueError("未找到对应上传批次")
                files = sorted(p for p in batch_dir.iterdir() if p.is_file() and not p.is_symlink())
                if not files:
                    raise ValueError("上传批次为空")
                info = dict(_run_preflight(files, options, self.imagery_dir / "county.geojson"))
                digest = self._compute_batch_digest(files)
                info["digest"] = digest
                self._preflights[(session, batch)] = {
                    "info": info,
                    "options": options,
                    "digest": digest,
                    "names": [p.name for p in files],
                }
                return {"info": info}

            if action == "save":
                permanent = data.get("permanent", False)
                copy_authorized = data.get("copyAuthorized", False)
                if not isinstance(permanent, bool) or not isinstance(copy_authorized, bool):
                    raise ValueError("permanent 与 copyAuthorized 必须为布尔值")
                if permanent and not copy_authorized:
                    raise ValueError("永久保存需要 copyAuthorized=true 授权")

                batch = data.get("batch")
                dictionary = data.get("dictionary")
                items = self._load_scope_items(session, permanent)
                dest_dir: Path | None = None

                if batch is not None:
                    batch = _validate_uuid(batch, "batch")
                    pre = self._preflights.get((session, batch))
                    if not pre:
                        raise ValueError("请先对当前批次执行预检")
                    info = pre["info"]
                    if (info.get("coverage") or {}).get("status") == "disjoint" and data.get("confirmDisjoint") is not True:
                        raise ValueError("此批次与核对范围无交集，请确认是否继续关联")
                    digest = pre["digest"]
                    kind = info.get("kind")
                    year = info.get("year")
                    names = pre["names"]
                    src_dir = self.staging_dir / session / batch
                    current_files = sorted(p for p in src_dir.iterdir() if p.is_file() and not p.is_symlink()) if src_dir.exists() else []
                    if self._compute_batch_digest(current_files) != digest:
                        self._preflights.pop((session, batch), None)
                        raise ValueError("暂存文件已变更，请重新执行预检")
                    if dictionary is not None:
                        self._validate_dictionary(dictionary, batch, info)
                    for existing in items:
                        existing_dict = existing.get("dictionary")
                        existing_sig = (existing_dict.get("projectId"), existing_dict.get("rows")) if isinstance(existing_dict, dict) else None
                        current_sig = (dictionary.get("projectId"), dictionary.get("rows")) if isinstance(dictionary, dict) else None
                        if (
                            existing.get("registered", True)
                            and existing.get("info", {}).get("digest") == digest
                            and existing.get("kind") == kind
                            and existing.get("year") == year
                            and existing.get("_options") == pre["options"]
                            and existing_sig == current_sig
                        ):
                            return {"item": existing, "reused": True}

                    item_id = str(uuid.uuid4())
                    base_dir = self.permanent_dir if permanent else (self.sessions_dir / session)
                    dest_dir = base_dir / "items" / item_id
                    dest_dir.mkdir(parents=True, exist_ok=True)
                    try:
                        for name in names:
                            shutil.copy2(src_dir / name, dest_dir / name)
                    except Exception:
                        shutil.rmtree(dest_dir, ignore_errors=True)
                        raise
                    options = pre["options"]
                else:
                    if dictionary is None:
                        raise ValueError("手工保存必须提供 dictionary")
                    manual_year = data.get("manualYear")
                    if not isinstance(manual_year, int) or isinstance(manual_year, bool) or manual_year < 1000 or manual_year > 9999:
                        raise ValueError("手工保存必须提供四位整数 manualYear（1000-9999）")
                    self._validate_dictionary(dictionary, None, None)
                    kind = "dictionary"
                    year = manual_year
                    names = []
                    digest = f"manual:{hashlib.sha256(json.dumps(dictionary, sort_keys=True).encode('utf-8')).hexdigest()}"
                    info = {
                        "kind": "dictionary",
                        "year": year,
                        "digest": digest,
                        "classes": [],
                        "warnings": [],
                    }
                    item_id = str(uuid.uuid4())
                    options = {"kind": "dictionary", "year": year}

                new_item = {
                    "id": item_id,
                    "kind": kind,
                    "year": year,
                    "permanent": permanent,
                    "active": True,
                    "registered": True,
                    "createdAt": _now_iso(),
                    "names": names,
                    "info": info,
                    "_options": options,
                }
                if dictionary is not None:
                    new_item["dictionary"] = dictionary

                try:
                    items.append(new_item)
                    self._deactivate_same_kind_year(items, kind, year, item_id)
                    self._save_scope_items(session, permanent, items)
                except Exception:
                    if dest_dir is not None and dest_dir.exists():
                        shutil.rmtree(dest_dir, ignore_errors=True)
                    raise
                return {"item": new_item, "reused": False}

            if action == "list":
                perm_items = self._load_scope_items(session, True)
                temp_items = self._load_scope_items(session, False)
                return {"items": perm_items + temp_items}

            if action == "revise":
                item_id = _validate_uuid(data.get("id", ""), "id")
                dictionary = data.get("dictionary")
                copy_authorized = data.get("copyAuthorized", False)
                if not isinstance(copy_authorized, bool):
                    raise ValueError("copyAuthorized 必须为布尔值")
                permanent, _, items, old_item = self._find_item(session, item_id)
                if permanent and not copy_authorized:
                    raise ValueError("修订永久记录需要 copyAuthorized=true 授权")
                old_res_id = old_item.get("dictionary", {}).get("resourceId")
                self._validate_dictionary(dictionary, old_res_id, old_item.get("info"))
                new_id = str(uuid.uuid4())
                base_dir = self.permanent_dir if permanent else (self.sessions_dir / session)
                old_dir = base_dir / "items" / item_id
                new_dir = base_dir / "items" / new_id
                new_item = {
                    **old_item,
                    "id": new_id,
                    "createdAt": _now_iso(),
                    "active": True,
                    "registered": True,
                    "dictionary": dictionary,
                }
                try:
                    if old_dir.exists():
                        shutil.copytree(old_dir, new_dir)
                    self._deactivate_same_kind_year(items, new_item["kind"], new_item["year"], new_id)
                    items.append(new_item)
                    self._save_scope_items(session, permanent, items)
                except Exception:
                    if new_dir.exists():
                        shutil.rmtree(new_dir, ignore_errors=True)
                    raise
                return {"item": new_item}

            if action == "activate":
                item_id = _validate_uuid(data.get("id", ""), "id")
                permanent, idx, items, item = self._find_item(session, item_id)
                item["registered"] = True
                item["active"] = True
                self._deactivate_same_kind_year(items, item["kind"], item["year"], item_id)
                items[idx] = item
                self._save_scope_items(session, permanent, items)
                return {}

            if action == "unregister":
                item_id = _validate_uuid(data.get("id", ""), "id")
                permanent, idx, items, item = self._find_item(session, item_id)
                item["registered"] = False
                item["active"] = False
                items[idx] = item
                self._save_scope_items(session, permanent, items)
                return {}

            if action == "delete":
                item_id = _validate_uuid(data.get("id", ""), "id")
                confirm = data.get("confirm", False)
                if not isinstance(confirm, bool):
                    raise ValueError("confirm 必须为布尔值")
                permanent, idx, items, item = self._find_item(session, item_id)
                if item.get("registered", True):
                    raise ValueError("请先注销记录后再确认删除")
                if not confirm:
                    raise ValueError("删除托管副本需要 confirm=true 确认")
                items.pop(idx)
                self._save_scope_items(session, permanent, items)
                base_dir = self.permanent_dir if permanent else (self.sessions_dir / session)
                item_dir = base_dir / "items" / item_id
                if item_dir.exists():
                    shutil.rmtree(item_dir)
                return {}

            if action == "discard":
                batch = _validate_uuid(data.get("batch", ""), "batch")
                batch_dir = self.staging_dir / session / batch
                if batch_dir.exists():
                    shutil.rmtree(batch_dir)
                self._preflights.pop((session, batch), None)
                return {}

            if action == "clear":
                sess_dir = self.sessions_dir / session
                if sess_dir.exists():
                    shutil.rmtree(sess_dir)
                st_dir = self.staging_dir / session
                if st_dir.exists():
                    shutil.rmtree(st_dir)
                for key in [k for k in self._preflights if k[0] == session]:
                    self._preflights.pop(key, None)
                return {}

            raise ValueError(f"不支持的操作: {action}")

    @contextmanager
    def read_resource(self, session, item_id):
        # Register under the store lock, but allow tiles to render concurrently.
        with self._lock:
            resource = self.resolve_resource(session, item_id)
            if resource[0].get("registered") is False:
                raise PermissionError("该资源已注销，禁止预览")
            with self._readers:
                self._reading += 1
        try:
            yield resource
        finally:
            with self._readers:
                self._reading -= 1
                if not self._reading:
                    self._readers.notify_all()

    def resolve_resource(self, session: str, item_id: str) -> tuple[dict, list[Path], dict]:
        session = _validate_uuid(session, "session")
        item_id = _validate_uuid(item_id, "id")
        with self._lock:
            permanent, _, _, item = self._find_item(session, item_id)
            base_dir = self.permanent_dir if permanent else (self.sessions_dir / session)
            item_dir = base_dir / "items" / item_id
            paths = [item_dir / name for name in item.get("names", [])]
            options = item.get("_options", {"kind": item.get("kind"), "year": item.get("year")})
            return item, paths, options
