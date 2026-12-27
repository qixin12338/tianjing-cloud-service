"""System maintenance center: persistent maintenance mode, metrics, backups, and offline release plans."""
from __future__ import annotations

import importlib
import shutil
import threading
import time
from typing import Any

from fastapi import APIRouter, Depends, HTTPException
from sqlalchemy import func, select

import db as d
from db import engine, jobs, lock, log

VERSION = "1.0.0"
_START_TIME = time.time()
_MAINT_LOCK = threading.Lock()


def _optional_module(name: str) -> Any | None:
    try:
        return importlib.import_module(name)
    except ImportError:
        return None


def _active_job_counts(c: Any) -> tuple[int, int]:
    rows = c.execute(
        select(jobs.c.status, func.count()).where(jobs.c.status.in_(["queued", "running"])).group_by(jobs.c.status)
    ).all()
    counts = {str(status): int(cnt) for status, cnt in rows}
    return counts.get("queued", 0), counts.get("running", 0)


def _worker_status(c: Any, running: int) -> str:
    hb = d.get_state(c, "worker_heartbeat")
    if isinstance(hb, dict) and isinstance(hb.get("time"), (int, float)):
        age = time.time() - float(hb["time"])
        if age <= 30.0:
            return "running" if running > 0 or hb.get("status") == "running" else "running"
        return "stale"
    return "stopped"


def _collect_metrics(c: Any, storage_mode: str) -> dict[str, Any]:
    queued, running = _active_job_counts(c)
    try:
        usage = shutil.disk_usage(d.DATA)
        disk_free: int | None = int(usage.free)
        disk_total: int | None = int(usage.total)
    except OSError:
        disk_free = None
        disk_total = None

    hb = d.get_state(c, "worker_heartbeat")
    hb_time = float(hb["time"]) if isinstance(hb, dict) and isinstance(hb.get("time"), (int, float)) else None
    computed_worker = _worker_status(c, running)

    metrics: dict[str, Any] = {
        "cpu_percent": None,
        "memory_percent": None,
        "disk_free": disk_free,
        "disk_total": disk_total,
        "uptime": int(max(0.0, time.time() - _START_TIME)),
        "worker": computed_worker,
        "queued": queued,
        "running": running,
        "database": engine.dialect.name,
        "storage": storage_mode,
        "envi": "unknown",
    }

    mod = _optional_module("maintenance_metrics")
    if mod is not None and callable(getattr(mod, "collect", None)):
        try:
            raw = mod.collect(
                db_source=d.engine,
                storage_dir=d.DATA,
                storage_label=storage_mode,
                worker_heartbeat=hb_time,
            )
            if isinstance(raw, dict):
                for key in metrics:
                    val = raw.get(key)
                    if val is None:
                        continue
                    if key == "worker" and str(val).lower() in ("", "unknown") and computed_worker != "unknown":
                        continue
                    metrics[key] = val
        except Exception as exc:
            d.record_error(f"指标采集失败：{type(exc).__name__}")
    # Ensure authoritative database queue/worker values and string types
    metrics["queued"] = queued
    metrics["running"] = running
    metrics["database"] = engine.dialect.name
    metrics["storage"] = storage_mode
    metrics["worker"] = str(metrics["worker"] or "unknown")
    metrics["envi"] = str(metrics["envi"] or "unknown")
    return metrics


def _safe_list_backups() -> list[dict[str, Any]]:
    mod = _optional_module("maintenance_backup")
    if mod is None or not callable(getattr(mod, "list_backups", None)):
        return []
    try:
        raw = mod.list_backups()
        out: list[dict[str, Any]] = []
        for item in raw if isinstance(raw, list) else []:
            if not isinstance(item, dict) or not item.get("id"):
                continue
            out.append({
                "id": str(item["id"]),
                "time": int(item["time"]) if isinstance(item.get("time"), (int, float)) else None,
                "size": int(item["size"]) if isinstance(item.get("size"), (int, float)) else None,
                "verified": bool(item["verified"]) if item.get("verified") is not None else False,
            })
        return out
    except Exception as exc:
        d.record_error(f"读取备份清单失败：{type(exc).__name__}")
        return []


def _safe_list_releases() -> list[dict[str, Any]]:
    mod = _optional_module("maintenance_release")
    if mod is None or not callable(getattr(mod, "list_releases", None)):
        return []
    try:
        raw = mod.list_releases()
        out: list[dict[str, Any]] = []
        for item in raw if isinstance(raw, list) else []:
            if not isinstance(item, dict) or not item.get("id"):
                continue
            out.append({
                "id": str(item["id"]),
                "version": str(item.get("version") or ""),
                "time": int(item["time"]) if isinstance(item.get("time"), (int, float)) else None,
                "verified": bool(item["verified"]) if item.get("verified") is not None else False,
                "status": str(item.get("status") or "unknown"),
            })
        return out
    except Exception as exc:
        d.record_error(f"读取发布清单失败：{type(exc).__name__}")
        return []


def _safe_recent_errors(c: Any) -> list[dict[str, Any]]:
    items: list[dict[str, Any]] = list(d.recent_errors(c))
    mod = _optional_module("maintenance_metrics")
    if mod is not None and callable(getattr(mod, "recent_errors", None)):
        try:
            raw = mod.recent_errors(d.engine)
            for entry in raw if isinstance(raw, list) else []:
                if not isinstance(entry, dict) or not entry.get("message"):
                    continue
                ts = entry.get("time")
                items.append({
                    "time": int(ts) if isinstance(ts, (int, float)) else int(time.time()),
                    "message": str(entry["message"])[:580],
                })
        except Exception as exc:
            d.record_error(f"读取运行错误日志失败：{type(exc).__name__}")
    items.sort(key=lambda e: e.get("time") or 0, reverse=True)
    return items[:100]


def _backup_available(storage_mode: str) -> bool:
    return engine.dialect.name == "sqlite" and storage_mode == "local"


def _require_maintenance_idle(c: Any) -> None:
    state = d.maintenance_state(c)
    if not state["enabled"]:
        raise HTTPException(409, "请先开启维护模式后再执行此操作")
    queued, running = _active_job_counts(c)
    if queued > 0 or running > 0:
        raise HTTPException(409, f"仍有活动任务（排队 {queued} 个、运行 {running} 个），请等待结束后再操作")


def _require_id(body: dict[str, Any]) -> str:
    raw = body.get("id")
    if not isinstance(raw, str) or not raw.strip() or len(raw.strip()) > 128:
        raise HTTPException(400, "缺少有效的目标编号 id")
    val = raw.strip()
    if "/" in val or "\\" in val or ".." in val:
        raise HTTPException(400, "编号包含非法字符")
    return val


def clear_stale_busy() -> None:
    """Clear any leftover maintenance busy flag from an unexpectedly interrupted process."""
    try:
        with engine.begin() as c:
            lock(c)
            cur = d.maintenance_state(c)
            if cur["busy"]:
                d.set_state(
                    c,
                    "maintenance",
                    {"enabled": cur["enabled"], "message": cur["message"], "busy": "", "busy_at": 0.0},
                )
    except Exception:
        pass


def is_maintenance_enabled() -> bool:
    try:
        with engine.connect() as c:
            return d.maintenance_state(c)["enabled"]
    except Exception:
        return False


def check_jobs_allowed(c: Any) -> None:
    state = d.maintenance_state(c)
    if state["enabled"]:
        detail = state["message"] or "系统正在维护中，已暂停新任务与重试"
        raise HTTPException(503, detail)
    if state["busy"]:
        raise HTTPException(503, "系统正在执行维护写入操作，请稍后再试")


def make_router(admin_dep: Any, storage_mode: str) -> APIRouter:
    router = APIRouter(prefix="/api/admin/maintenance")

    @router.get("")
    def status(_u: Any = Depends(admin_dep)) -> dict[str, Any]:
        with engine.connect() as c:
            state = d.maintenance_state(c)
            return {
                "version": VERSION,
                "enabled": state["enabled"],
                "message": state["message"],
                "backup_available": _backup_available(storage_mode),
                "metrics": _collect_metrics(c, storage_mode),
                "errors": _safe_recent_errors(c),
                "backups": _safe_list_backups(),
                "releases": _safe_list_releases(),
            }

    @router.post("/mode")
    def set_mode(body: dict[str, Any], u: Any = Depends(admin_dep)) -> dict[str, Any]:
        enabled = body.get("enabled")
        if type(enabled) is not bool:
            raise HTTPException(400, "enabled 必须为布尔值")
        raw_msg = body.get("message", "")
        if not isinstance(raw_msg, str) or len(raw_msg) > 200:
            raise HTTPException(400, "维护提示语应为不超过 200 字的字符串")
        msg = raw_msg.strip()
        if not _MAINT_LOCK.acquire(blocking=False):
            raise HTTPException(409, "正在执行其他维护操作，请稍后再试")
        try:
            with engine.begin() as c:
                lock(c)
                cur = d.maintenance_state(c)
                if cur["busy"]:
                    raise HTTPException(409, "当前有维护写入任务正在进行，暂无法切换模式")
                d.set_state(c, "maintenance", {"enabled": enabled, "message": msg, "busy": "", "busy_at": 0.0})
                log(c, u["username"], "开启维护模式" if enabled else "关闭维护模式", msg or ("enabled" if enabled else "disabled"))
            return {"ok": True, "message": "已开启维护模式" if enabled else "已恢复正常运行"}
        finally:
            _MAINT_LOCK.release()

    @router.post("/backup")
    def create_backup(_body: dict[str, Any], u: Any = Depends(admin_dep)) -> dict[str, Any]:
        if not _backup_available(storage_mode):
            raise HTTPException(400, "远程 PostgreSQL/S3 环境暂不支持本地备份，请使用数据库与对象存储原生备份策略")
        mod = _optional_module("maintenance_backup")
        if mod is None or not callable(getattr(mod, "create_backup", None)):
            raise HTTPException(503, "备份模块尚未就绪")
        if not _MAINT_LOCK.acquire(blocking=False):
            raise HTTPException(409, "正在执行其他维护操作，请稍后再试")
        try:
            with engine.begin() as c:
                lock(c)
                _require_maintenance_idle(c)
                cur = d.maintenance_state(c)
                d.set_state(c, "maintenance", {**cur, "busy": "backup", "busy_at": time.time()})
            try:
                result_msg = mod.create_backup()
                msg = str(result_msg or "备份已创建")
            except ValueError as exc:
                d.record_error(f"创建备份失败：{exc}")
                raise HTTPException(400, str(exc)) from exc
            except Exception as exc:
                d.record_error(f"创建备份异常：{type(exc).__name__}")
                raise HTTPException(500, "创建备份失败，请检查维护日志") from exc
            finally:
                with engine.begin() as c:
                    lock(c)
                    cur = d.maintenance_state(c)
                    d.set_state(c, "maintenance", {**cur, "busy": "", "busy_at": 0.0})
            with engine.begin() as c:
                log(c, u["username"], "创建备份", msg)
            return {"ok": True, "message": msg}
        finally:
            _MAINT_LOCK.release()

    @router.post("/verify-backup")
    def verify_backup(body: dict[str, Any], u: Any = Depends(admin_dep)) -> dict[str, Any]:
        key = _require_id(body)
        mod = _optional_module("maintenance_backup")
        if mod is None or not callable(getattr(mod, "verify_backup", None)):
            raise HTTPException(503, "备份模块尚未就绪")
        if not _MAINT_LOCK.acquire(blocking=False):
            raise HTTPException(409, "正在执行其他维护操作，请稍后再试")
        try:
            try:
                result_msg = mod.verify_backup(key)
                msg = str(result_msg or "备份校验通过")
            except ValueError as exc:
                d.record_error(f"校验备份失败：{exc}")
                raise HTTPException(400, str(exc)) from exc
            except Exception as exc:
                d.record_error(f"校验备份异常：{type(exc).__name__}")
                raise HTTPException(500, "校验备份失败，请检查维护日志") from exc
            with engine.begin() as c:
                log(c, u["username"], "校验备份", f"{key} {msg}")
            return {"ok": True, "message": msg}
        finally:
            _MAINT_LOCK.release()

    @router.post("/stage")
    def stage_release(body: dict[str, Any], u: Any = Depends(admin_dep)) -> dict[str, Any]:
        key = _require_id(body)
        mod = _optional_module("maintenance_release")
        if mod is None or not callable(getattr(mod, "stage", None)):
            raise HTTPException(503, "发布切换模块尚未就绪")
        if not _MAINT_LOCK.acquire(blocking=False):
            raise HTTPException(409, "正在执行其他维护操作，请稍后再试")
        try:
            with engine.begin() as c:
                lock(c)
                _require_maintenance_idle(c)
                cur = d.maintenance_state(c)
                d.set_state(c, "maintenance", {**cur, "busy": "stage", "busy_at": time.time()})
            try:
                result_msg = mod.stage(key)
                msg = str(result_msg or "已生成离线更新切换计划")
            except ValueError as exc:
                d.record_error(f"准备更新失败：{exc}")
                raise HTTPException(400, str(exc)) from exc
            except Exception as exc:
                d.record_error(f"准备更新异常：{type(exc).__name__}")
                raise HTTPException(500, "准备更新失败，请检查维护日志") from exc
            finally:
                with engine.begin() as c:
                    lock(c)
                    cur = d.maintenance_state(c)
                    d.set_state(c, "maintenance", {**cur, "busy": "", "busy_at": 0.0})
            with engine.begin() as c:
                log(c, u["username"], "生成更新计划", f"{key} {msg}")
            return {"ok": True, "message": msg}
        finally:
            _MAINT_LOCK.release()

    @router.post("/rollback")
    def rollback_release(body: dict[str, Any], u: Any = Depends(admin_dep)) -> dict[str, Any]:
        key = _require_id(body)
        mod = _optional_module("maintenance_release")
        if mod is None or not callable(getattr(mod, "rollback", None)):
            raise HTTPException(503, "发布切换模块尚未就绪")
        if not _MAINT_LOCK.acquire(blocking=False):
            raise HTTPException(409, "正在执行其他维护操作，请稍后再试")
        try:
            with engine.begin() as c:
                lock(c)
                _require_maintenance_idle(c)
                cur = d.maintenance_state(c)
                d.set_state(c, "maintenance", {**cur, "busy": "rollback", "busy_at": time.time()})
            try:
                result_msg = mod.rollback(key)
                msg = str(result_msg or "已生成离线回退切换计划")
            except ValueError as exc:
                d.record_error(f"准备回退失败：{exc}")
                raise HTTPException(400, str(exc)) from exc
            except Exception as exc:
                d.record_error(f"准备回退异常：{type(exc).__name__}")
                raise HTTPException(500, "准备回退失败，请检查维护日志") from exc
            finally:
                with engine.begin() as c:
                    lock(c)
                    cur = d.maintenance_state(c)
                    d.set_state(c, "maintenance", {**cur, "busy": "", "busy_at": 0.0})
            with engine.begin() as c:
                log(c, u["username"], "生成回退计划", f"{key} {msg}")
            return {"ok": True, "message": msg}
        finally:
            _MAINT_LOCK.release()

    return router
