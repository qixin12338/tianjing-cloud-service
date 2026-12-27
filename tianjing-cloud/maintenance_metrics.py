"""Cross-platform system maintenance metrics & safe failed-job error collector.

Constraints:
- Pure Python standard library only (zero extra dependencies).
- Works on both Windows and Linux; reports None / "未知" when a metric cannot be determined.
- Checks local ENVI engine file existence only — never claims licensed, never leaks paths.
- Sanitizes failed-job errors to strip stack traces, filesystem paths, URLs, and tokens.
"""
from __future__ import annotations

import ctypes
from datetime import datetime, timezone
import os
from pathlib import Path
import re
import shutil
import sqlite3
import sys
import time
from typing import Any

DEFAULT_ENVI_ENGINE = Path(r"D:\Harris\ENVI56\IDL88\bin\bin.x86_64\taskengine.exe")
_PROC_START_TIME = time.time()
_LAST_CPU_SAMPLE: tuple[int, int] | None = None

_WIN_PATH_RE = re.compile(r"[A-Za-z]:\\[^\s'\",;)\]]+")
_POSIX_PATH_RE = re.compile(r"(?<![A-Za-z0-9_:])/(?:[A-Za-z0-9._-]+/)+[A-Za-z0-9._-]*")
_WIN_SLASH_PATH_RE = re.compile(r"[A-Za-z]:/[^\s'\",;)\]]+")
_URL_RE = re.compile(r"[a-zA-Z][a-zA-Z0-9+.-]*://[^\s'\",;)\]]+")
_SECRET_RE = re.compile(r"(?i)(password|passwd|secret|token|apikey|api_key)\s*[=:]\s*[^\s,;]+")
_TRACEBACK_RE = re.compile(r"(?i)(traceback\s*\(most recent call last\)|file\s+\"[^\"]+\",\s*line\s+\d+)")


def _cpu_counters() -> tuple[int, int] | None:
    """Return (idle, total) CPU counters cross-platform, or None if unavailable."""
    if sys.platform == "win32":
        try:
            class FILETIME(ctypes.Structure):
                _fields_ = [("dwLowDateTime", ctypes.c_uint32), ("dwHighDateTime", ctypes.c_uint32)]

            idle, kernel, user = FILETIME(), FILETIME(), FILETIME()
            ok = ctypes.windll.kernel32.GetSystemTimes(
                ctypes.byref(idle), ctypes.byref(kernel), ctypes.byref(user)
            )
            if not ok:
                return None

            def to_int(ft: FILETIME) -> int:
                return (int(ft.dwHighDateTime) << 32) | int(ft.dwLowDateTime)

            idle_v = to_int(idle)
            total_v = to_int(kernel) + to_int(user)
            return idle_v, total_v
        except Exception:
            return None

    # Linux /proc/stat
    stat_path = Path("/proc/stat")
    if stat_path.is_file():
        try:
            first = stat_path.read_text(encoding="ascii", errors="ignore").splitlines()[0]
            parts = first.split()
            if parts[0] == "cpu" and len(parts) >= 5:
                nums = [int(x) for x in parts[1:]]
                idle_v = nums[3] + (nums[4] if len(nums) > 4 else 0)
                total_v = sum(nums)
                return idle_v, total_v
        except Exception:
            return None
    return None


def _get_cpu_percent() -> float | None:
    global _LAST_CPU_SAMPLE
    cur = _cpu_counters()
    if cur is None:
        return None
    if _LAST_CPU_SAMPLE is None:
        _LAST_CPU_SAMPLE = cur
        time.sleep(0.05)
        nxt = _cpu_counters()
        if nxt is None:
            return None
        prev, cur = cur, nxt
        _LAST_CPU_SAMPLE = cur
    else:
        prev = _LAST_CPU_SAMPLE
        _LAST_CPU_SAMPLE = cur

    d_idle = cur[0] - prev[0]
    d_total = cur[1] - prev[1]
    if d_total <= 0:
        return None
    usage = max(0.0, min(100.0, (1.0 - d_idle / d_total) * 100.0))
    return round(usage, 1)


def _get_memory_percent() -> float | None:
    if sys.platform == "win32":
        try:
            class MEMORYSTATUSEX(ctypes.Structure):
                _fields_ = [
                    ("dwLength", ctypes.c_uint32),
                    ("dwMemoryLoad", ctypes.c_uint32),
                    ("ullTotalPhys", ctypes.c_uint64),
                    ("ullAvailPhys", ctypes.c_uint64),
                    ("ullTotalPageFile", ctypes.c_uint64),
                    ("ullAvailPageFile", ctypes.c_uint64),
                    ("ullTotalVirtual", ctypes.c_uint64),
                    ("ullAvailVirtual", ctypes.c_uint64),
                    ("ullAvailExtendedVirtual", ctypes.c_uint64),
                ]

            ms = MEMORYSTATUSEX()
            ms.dwLength = ctypes.sizeof(MEMORYSTATUSEX)
            if not ctypes.windll.kernel32.GlobalMemoryStatusEx(ctypes.byref(ms)):
                return None
            if ms.ullTotalPhys <= 0:
                return None
            used = ms.ullTotalPhys - ms.ullAvailPhys
            return round(max(0.0, min(100.0, used / ms.ullTotalPhys * 100.0)), 1)
        except Exception:
            return None

    # Linux /proc/meminfo
    meminfo = Path("/proc/meminfo")
    if meminfo.is_file():
        try:
            kv: dict[str, int] = {}
            for line in meminfo.read_text(encoding="ascii", errors="ignore").splitlines():
                if ":" in line:
                    k, v = line.split(":", 1)
                    tokens = v.strip().split()
                    if tokens and tokens[0].isdigit():
                        kv[k.strip()] = int(tokens[0])
            total = kv.get("MemTotal", 0)
            avail = kv.get("MemAvailable")
            if total <= 0:
                return None
            if avail is None:
                avail = kv.get("MemFree", 0) + kv.get("Buffers", 0) + kv.get("Cached", 0)
            used = max(0, total - avail)
            return round(max(0.0, min(100.0, used / total * 100.0)), 1)
        except Exception:
            return None
    return None


def _get_disk_usage(storage_dir: Path | str | None) -> tuple[int | None, int | None]:
    target = Path(storage_dir) if storage_dir is not None else Path.cwd()
    try:
        if not target.exists():
            target = target.parent if target.parent.exists() else Path.cwd()
        usage = shutil.disk_usage(target)
        return int(usage.free), int(usage.total)
    except Exception:
        return None, None


def _parse_unix_seconds(raw: Any) -> int:
    if isinstance(raw, (int, float)) and not isinstance(raw, bool):
        return int(raw)
    if isinstance(raw, str):
        s = raw.strip()
        if s.isdigit():
            return int(s)
        try:
            iso = s.replace("Z", "+00:00")
            dt = datetime.fromisoformat(iso)
            if dt.tzinfo is None:
                dt = dt.replace(tzinfo=timezone.utc)
            return int(dt.timestamp())
        except Exception:
            pass
    return int(time.time())


def _check_envi(envi_engine_path: Path | str | None = None) -> str:
    """Check local ENVI engine file presence ONLY — never claim licensed, never leak paths."""
    if envi_engine_path is not None:
        candidate = Path(envi_engine_path)
    elif os.getenv("TJ_ENVI_HOME"):
        candidate = Path(os.environ["TJ_ENVI_HOME"]) / "IDL88" / "bin" / "bin.x86_64" / "taskengine.exe"
    elif os.getenv("TJ_ENVI_ENGINE"):
        candidate = Path(os.environ["TJ_ENVI_ENGINE"])
    else:
        candidate = DEFAULT_ENVI_ENGINE
    try:
        if candidate.is_file():
            return "已检测到本地引擎（未验证授权）"
        return "未检测到"
    except Exception:
        return "未知"


def _query_queue_counts(db_source: Any) -> tuple[int | None, int | None, float | None]:
    """Return (queued, running, latest_active_lease) from SQLite path/connection or SQLAlchemy engine."""
    if db_source is None:
        return None, None, None

    close_conn = False
    conn: sqlite3.Connection | None = None
    try:
        if isinstance(db_source, (str, Path)):
            p = Path(db_source)
            if not p.is_file():
                return None, None, None
            conn = sqlite3.connect(f"file:{p.as_posix()}?mode=ro", uri=True, timeout=5)
            close_conn = True
        elif isinstance(db_source, sqlite3.Connection):
            conn = db_source
        elif hasattr(db_source, "connect") and hasattr(db_source, "dialect"):
            # SQLAlchemy engine
            from sqlalchemy import text

            with db_source.connect() as sc:
                rows = sc.execute(
                    text("SELECT status, COUNT(*), MAX(lease) FROM jobs GROUP BY status")
                ).fetchall()
            counts = {str(r[0]): int(r[1]) for r in rows}
            leases = [float(r[2]) for r in rows if r[0] == "running" and r[2] is not None]
            return counts.get("queued", 0), counts.get("running", 0), (max(leases) if leases else None)
        else:
            return None, None, None

        cur = conn.execute("SELECT status, COUNT(*), MAX(lease) FROM jobs GROUP BY status")
        rows = cur.fetchall()
        counts = {str(r[0]): int(r[1]) for r in rows}
        leases = [float(r[2]) for r in rows if r[0] == "running" and r[2] is not None]
        return counts.get("queued", 0), counts.get("running", 0), (max(leases) if leases else None)
    except Exception:
        return None, None, None
    finally:
        if close_conn and conn is not None:
            try:
                conn.close()
            except Exception:
                pass


def _determine_worker_status(
    worker_heartbeat: float | int | str | None,
    running: int | None,
    latest_lease: float | None,
    heartbeat_ttl: float = 120.0,
) -> str:
    now = time.time()
    if worker_heartbeat is not None:
        hb = _parse_unix_seconds(worker_heartbeat)
        return "在线" if (now - hb) <= heartbeat_ttl else "离线"
    if latest_lease is not None and latest_lease > now:
        return "在线"
    if running is not None and running > 0:
        return "在线"
    return "未知"


def sanitize_error_message(raw_error: Any, tool: str | None = None, max_len: int = 180) -> str:
    """Strip stack traces, filesystem paths, URLs, and credential fragments."""
    text = str(raw_error or "").strip()
    if not text:
        return f"任务执行失败（{tool}）" if tool else "任务执行失败"

    # Drop traceback frames; keep only the last non-frame summary line if traceback present
    if _TRACEBACK_RE.search(text):
        lines = [ln.strip() for ln in text.splitlines() if ln.strip()]
        kept = [
            ln for ln in lines
            if not ln.startswith("File ")
            and not ln.lower().startswith("traceback")
            and not ln.startswith("^")
        ]
        text = kept[-1] if kept else "任务内部执行异常（详情已脱敏）"

    text = " ".join(text.splitlines())
    text = _URL_RE.sub("[地址已隐藏]", text)
    text = _WIN_PATH_RE.sub("[路径已隐藏]", text)
    text = _WIN_SLASH_PATH_RE.sub("[路径已隐藏]", text)
    text = _POSIX_PATH_RE.sub("[路径已隐藏]", text)
    text = _SECRET_RE.sub(lambda m: f"{m.group(1)}=[已隐藏]", text)
    text = re.sub(r"\s+", " ", text).strip()

    if not text:
        text = "任务执行失败（详情已脱敏）"
    if tool and tool not in text:
        text = f"{tool}: {text}"
    if len(text) > max_len:
        text = text[: max_len - 1] + "…"
    return text


def recent_errors(db_source: Any = None, limit: int = 20) -> list[dict[str, Any]]:
    """Return recent failed job summaries as [{time: int(unix), message: str}]."""
    cap = max(1, min(100, int(limit)))
    if db_source is None:
        return []

    raw_rows: list[tuple[Any, Any, Any]] = []
    close_conn = False
    conn: sqlite3.Connection | None = None

    try:
        if isinstance(db_source, list):
            for item in db_source:
                if isinstance(item, dict) and item.get("status") == "failed":
                    raw_rows.append((item.get("created"), item.get("tool"), item.get("error")))
            raw_rows.sort(key=lambda r: _parse_unix_seconds(r[0]), reverse=True)
            raw_rows = raw_rows[:cap]
        elif isinstance(db_source, (str, Path)):
            p = Path(db_source)
            if not p.is_file():
                return []
            conn = sqlite3.connect(f"file:{p.as_posix()}?mode=ro", uri=True, timeout=5)
            close_conn = True
            cur = conn.execute(
                "SELECT created, tool, error FROM jobs WHERE status='failed' ORDER BY created DESC LIMIT ?",
                (cap,),
            )
            raw_rows = cur.fetchall()
        elif isinstance(db_source, sqlite3.Connection):
            cur = db_source.execute(
                "SELECT created, tool, error FROM jobs WHERE status='failed' ORDER BY created DESC LIMIT ?",
                (cap,),
            )
            raw_rows = cur.fetchall()
        elif hasattr(db_source, "connect") and hasattr(db_source, "dialect"):
            from sqlalchemy import text

            with db_source.connect() as sc:
                raw_rows = list(
                    sc.execute(
                        text(
                            "SELECT created, tool, error FROM jobs "
                            "WHERE status='failed' ORDER BY created DESC LIMIT :lim"
                        ),
                        {"lim": cap},
                    ).fetchall()
                )
        else:
            return []
    except Exception:
        return []
    finally:
        if close_conn and conn is not None:
            try:
                conn.close()
            except Exception:
                pass

    return [
        {
            "time": _parse_unix_seconds(created_val),
            "message": sanitize_error_message(err_val, str(tool_val) if tool_val else None),
        }
        for created_val, tool_val, err_val in raw_rows
    ]


def collect(
    db_source: Any = None,
    storage_dir: Path | str | None = None,
    envi_engine_path: Path | str | None = None,
    started_at: float | int | None = None,
    worker_heartbeat: float | int | str | None = None,
    database_label: str | None = None,
    storage_label: str | None = None,
) -> dict[str, Any]:
    """Collect cross-platform maintenance metrics matching the maintenance API contract."""
    queued, running, latest_lease = _query_queue_counts(db_source)
    disk_free, disk_total = _get_disk_usage(storage_dir)
    base_start = float(started_at) if started_at is not None else _PROC_START_TIME
    uptime = max(0, int(time.time() - base_start))

    db_lbl = database_label
    if not db_lbl:
        if isinstance(db_source, (str, Path, sqlite3.Connection)):
            db_lbl = "sqlite"
        elif hasattr(db_source, "dialect"):
            db_lbl = str(getattr(db_source.dialect, "name", "未知"))
        else:
            db_lbl = "未知"

    st_lbl = storage_label or ("local" if storage_dir is not None else "未知")

    return {
        "cpu_percent": _get_cpu_percent(),
        "memory_percent": _get_memory_percent(),
        "disk_free": disk_free,
        "disk_total": disk_total,
        "uptime": uptime,
        "worker": _determine_worker_status(worker_heartbeat, running, latest_lease),
        "queued": queued,
        "running": running,
        "database": str(db_lbl),
        "storage": str(st_lbl),
        "envi": _check_envi(envi_engine_path),
    }
