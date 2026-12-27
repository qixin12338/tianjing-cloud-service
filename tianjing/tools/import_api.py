"""HTTP API adapter for /api/imports/* endpoints backed by ImportStore."""

from __future__ import annotations

import json
import pathlib
import re
import urllib.parse
import uuid
from typing import Any, BinaryIO

MAX_UPLOAD_BYTES = 3 * 1024 * 1024 * 1024  # 3 GiB
MAX_JSON_BYTES = 10 * 1024 * 1024  # 10 MiB

ALLOWED_ACTIONS = frozenset(
    {
        "publish",
        "restore-monitor",
        "pick",
        "preflight",
        "save",
        "list",
        "revise",
        "activate",
        "unregister",
        "delete",
        "discard",
        "clear",
    }
)
LOCAL_HOSTS = frozenset({"127.0.0.1", "localhost", "::1"})
_WIN_PATH_RE = re.compile(r"[A-Za-z]:[\\/][^\s'\"`，。；：]+")
_POSIX_PATH_RE = re.compile(r"/(?:Users|home|tmp|var|etc|mnt|app|srv)/[^\s'\"`，。；：]+")
_IMPORT_TILE_RE = re.compile(r"^/api/imports/tiles/(\d{1,2})/(\d+)/(\d+)\.png$")
_NO_STORE = {"Cache-Control": "no-store"}


class _BoundedStream:
    """Read-only binary stream bounded to exactly content_len bytes."""

    def __init__(self, raw_stream: BinaryIO, limit: int) -> None:
        self._raw = raw_stream
        self._remaining = limit

    def read(self, size: int = -1) -> bytes:
        if self._remaining <= 0:
            return b""
        to_read = self._remaining if size is None or size < 0 else min(size, self._remaining)
        chunk = self._raw.read(to_read)
        self._remaining -= len(chunk)
        return chunk


def create_import_store(imagery_dir: pathlib.Path) -> Any:
    """Instantiate a single ImportStore per server instance, supporting CLI and module import."""
    try:
        from import_store import ImportStore
    except ImportError:
        from .import_store import ImportStore
    return ImportStore(imagery_dir)


def sanitize_error_message(message: str, imagery_dir: pathlib.Path) -> str:
    text = str(message or "请求处理失败")
    for base in {str(imagery_dir), str(imagery_dir.resolve())}:
        if base:
            text = text.replace(base, "<本地目录>")
    text = _WIN_PATH_RE.sub("<本地路径>", text)
    text = _POSIX_PATH_RE.sub("<本地路径>", text)
    return text


def _extract_host_name(raw_host: str | None) -> str | None:
    if not raw_host:
        return None
    host = raw_host.strip().lower()
    if host.startswith("["):
        end = host.find("]")
        if end == -1:
            return None
        return host[1:end]
    return host.split(":", 1)[0]


def _check_local_origin_and_host(headers: Any) -> tuple[int, dict[str, str]] | None:
    host_name = _extract_host_name(headers.get("Host"))
    if host_name not in LOCAL_HOSTS:
        return 403, {"error": "禁止非本机 Host 访问"}

    origin = headers.get("Origin")
    if origin is not None:
        parsed = urllib.parse.urlparse(origin.strip())
        if parsed.scheme not in ("http", "https") or (parsed.hostname or "").lower() not in LOCAL_HOSTS:
            return 403, {"error": "禁止跨站 Origin 请求"}
    return None


def _is_valid_uuid(raw: Any) -> bool:
    if not isinstance(raw, str) or not raw.strip():
        return False
    try:
        uuid.UUID(raw.strip())
        return True
    except ValueError:
        return False


def _send_strict_json(
    handler: Any,
    status: int,
    payload: dict[str, Any],
    extra_headers: dict[str, str] | None = None,
) -> None:
    merged_headers = dict(extra_headers or {})
    if status >= 400:
        merged_headers["Connection"] = "close"
        handler.close_connection = True
    headers_arg = merged_headers or None
    try:
        json.dumps(payload, ensure_ascii=False, allow_nan=False)
    except (TypeError, ValueError):
        handler.send_json(500, {"error": "响应包含不可序列化的数据"}, extra_headers=headers_arg)
        return
    handler.send_json(status, payload, extra_headers=headers_arg)
    if status >= 400 and handler.command == "POST":
        # Windows can reset a connection closed with unread POST data.
        # Drain at most one small chunk after replying, never a whole upload.
        previous = handler.connection.gettimeout()
        try:
            handler.connection.settimeout(0.1)
            handler.rfile.read1(65536)
        except OSError:
            pass
        finally:
            handler.connection.settimeout(previous)


def _handle_upload(handler: Any, parsed: urllib.parse.ParseResult, store: Any, imagery_dir: pathlib.Path) -> None:
    qs = urllib.parse.parse_qs(parsed.query)
    authorized_raw = qs.get("authorized", [""])[0].strip().lower()
    if authorized_raw != "true":
        _send_strict_json(handler, 403, {"error": "未确认本地数据授权，禁止上传"})
        return

    session = qs.get("session", [""])[0].strip()
    batch = qs.get("batch", [""])[0].strip()
    if not _is_valid_uuid(session) or not _is_valid_uuid(batch):
        _send_strict_json(handler, 400, {"error": "无效的 session 或 batch UUID 参数"})
        return

    name_raw = qs.get("name", [""])[0]
    decoded_name = urllib.parse.unquote(name_raw)
    clean_name = pathlib.Path(decoded_name).name
    if not clean_name or ".." in decoded_name or "/" in decoded_name or "\\" in decoded_name:
        _send_strict_json(handler, 400, {"error": "文件名参数无效"})
        return

    try:
        content_len = int(handler.headers.get("Content-Length", "0"))
    except ValueError:
        _send_strict_json(handler, 400, {"error": "无效的 Content-Length"})
        return

    if content_len <= 0:
        _send_strict_json(handler, 400, {"error": "上传内容为空"})
        return
    if content_len > MAX_UPLOAD_BYTES:
        _send_strict_json(handler, 413, {"error": "上传文件超过 3 GiB 大小限制"})
        return

    try:
        bounded = _BoundedStream(handler.rfile, content_len)
        result = store.upload(session, batch, clean_name, bounded, content_len)
        if not isinstance(result, dict):
            _send_strict_json(handler, 500, {"error": "存储层返回格式无效"})
            return
        _send_strict_json(handler, 200, result)
    except PermissionError as exc:
        _send_strict_json(handler, 403, {"error": sanitize_error_message(str(exc), imagery_dir)})
    except FileNotFoundError as exc:
        _send_strict_json(handler, 404, {"error": sanitize_error_message(str(exc), imagery_dir)})
    except ValueError as exc:
        _send_strict_json(handler, 400, {"error": sanitize_error_message(str(exc), imagery_dir)})
    except Exception as exc:
        _send_strict_json(handler, 500, {"error": sanitize_error_message(str(exc), imagery_dir)})


def _handle_action(handler: Any, action: str, store: Any, imagery_dir: pathlib.Path) -> None:
    if action not in ALLOWED_ACTIONS:
        _send_strict_json(handler, 404, {"error": "不支持的导入操作"})
        return

    ctype = (handler.headers.get("Content-Type") or "").split(";", 1)[0].strip().lower()
    if ctype != "application/json":
        _send_strict_json(handler, 415, {"error": "请求 Content-Type 必须为 application/json"})
        return

    try:
        content_len = int(handler.headers.get("Content-Length", "0"))
    except ValueError:
        _send_strict_json(handler, 400, {"error": "无效的 Content-Length"})
        return

    if content_len <= 0:
        _send_strict_json(handler, 400, {"error": "JSON 请求体为空"})
        return
    if content_len > MAX_JSON_BYTES:
        _send_strict_json(handler, 413, {"error": "JSON 请求体超过大小限制"})
        return

    try:
        raw_bytes = handler.rfile.read(content_len)
        data = json.loads(raw_bytes.decode("utf-8"))
    except (UnicodeDecodeError, json.JSONDecodeError):
        _send_strict_json(handler, 400, {"error": "JSON 请求体解析失败"})
        return

    if not isinstance(data, dict):
        _send_strict_json(handler, 400, {"error": "JSON 请求体必须为对象"})
        return

    if not _is_valid_uuid(data.get("session")):
        _send_strict_json(handler, 400, {"error": "无效的 session UUID"})
        return

    if data.get("batch") is not None and not _is_valid_uuid(data.get("batch")):
        _send_strict_json(handler, 400, {"error": "无效的 batch UUID"})
        return

    try:
        if action in ("publish", "restore-monitor"):
            if handler.headers.get("Origin") != "http://" + handler.headers.get("Host", "") or data.get("authorized") is not True:
                raise PermissionError("请在本机确认纳入分析")
            if __package__:
                from .publish import publish, restore_monitor
            else:
                from publish import publish, restore_monitor
            if action == "restore-monitor":
                if data.get("confirmed") is not True:
                    raise PermissionError("请确认恢复原始成果")
                result = restore_monitor(imagery_dir)
            else:
                result = publish(store, imagery_dir, data)
        elif action == "pick":
            origin = handler.headers.get("Origin")
            if origin != "http://" + handler.headers.get("Host", "") or data.get("authorized") is not True:
                raise PermissionError("请从本机页面确认读取授权后选图")
            if set(data) != {"authorized", "session"}:
                raise ValueError("请选择本机窗口内的影像")
            if __package__:
                from .scene_picker import pick
            else:
                from scene_picker import pick
            result = pick(store, data["session"])
        else:
            result = store.action(action, data)
        if not isinstance(result, dict):
            _send_strict_json(handler, 500, {"error": "存储层返回格式无效"})
            return
        _send_strict_json(handler, 200, result)
    except PermissionError as exc:
        _send_strict_json(handler, 403, {"error": sanitize_error_message(str(exc), imagery_dir)})
    except FileNotFoundError as exc:
        _send_strict_json(handler, 404, {"error": sanitize_error_message(str(exc), imagery_dir)})
    except ValueError as exc:
        _send_strict_json(handler, 400, {"error": sanitize_error_message(str(exc), imagery_dir)})
    except Exception as exc:
        _send_strict_json(handler, 500, {"error": sanitize_error_message(str(exc), imagery_dir)})


def handle_import_post(
    handler: Any,
    parsed: urllib.parse.ParseResult,
    store: Any,
    imagery_dir: pathlib.Path,
) -> bool:
    """Handle POST /api/imports/{action}. Returns True if path matched /api/imports/*."""
    if not parsed.path.startswith("/api/imports/"):
        return False

    guard_err = _check_local_origin_and_host(handler.headers)
    if guard_err is not None:
        status, payload = guard_err
        _send_strict_json(handler, status, payload)
        return True

    if store is None:
        _send_strict_json(handler, 500, {"error": "本地导入存储尚未初始化"})
        return True

    action = parsed.path[len("/api/imports/") :]
    if action == "upload":
        _handle_upload(handler, parsed, store, imagery_dir)
    else:
        _handle_action(handler, action, store, imagery_dir)
    return True


def _load_import_layers() -> Any:
    try:
        import import_layers
        return import_layers
    except ImportError:
        from . import import_layers
        return import_layers


def _parse_hide_indices(raw_hide: str) -> set[int]:
    text = raw_hide.strip()
    if not text:
        return set()
    indices: set[int] = set()
    for part in text.split(","):
        token = part.strip()
        if not token or not token.isdigit():
            raise ValueError("无效的 hide 索引参数")
        indices.add(int(token))
    return indices


def handle_import_get(
    handler: Any,
    parsed: urllib.parse.ParseResult,
    store: Any,
    imagery_dir: pathlib.Path,
) -> bool:
    """Handle GET /api/imports/features and /api/imports/tiles/{z}/{x}/{y}.png."""
    if not parsed.path.startswith("/api/imports/"):
        return False

    guard_err = _check_local_origin_and_host(handler.headers)
    if guard_err is not None:
        status, payload = guard_err
        _send_strict_json(handler, status, payload, extra_headers=_NO_STORE)
        return True

    if store is None:
        _send_strict_json(handler, 500, {"error": "本地导入存储尚未初始化"}, extra_headers=_NO_STORE)
        return True

    qs = urllib.parse.parse_qs(parsed.query)
    session = qs.get("session", [""])[0].strip()
    item_id = qs.get("id", [""])[0].strip()

    try:
        if parsed.path == "/api/imports/attachment":
            if handler.headers.get("Sec-Fetch-Site") != "same-origin":
                raise PermissionError("请从本机导入工作台下载")
            if not _is_valid_uuid(session) or not _is_valid_uuid(item_id):
                raise ValueError("无效会话或资源")
            with store.read_resource(session, item_id) as (item, files, _):
                suffixes = {".pdf", ".docx"} if item["kind"] == "report" else {".csv", ".xlsx"}
                if (item["kind"] not in {"accuracy", "statistics", "metrics", "report"}
                        or len(files) != 1 or files[0].suffix.lower() not in suffixes):
                    raise PermissionError("当前资源不支持附件下载")
                import shutil
                path = files[0]
                with path.open("rb") as src:
                    handler.send_response(200)
                    handler.send_header("Content-Type", "application/octet-stream")
                    handler.send_header("X-Content-Type-Options", "nosniff")
                    handler.send_header("Cross-Origin-Resource-Policy", "same-origin")
                    handler.send_header("Cache-Control", "no-store")
                    handler.send_header("Content-Length", str(path.stat().st_size))
                    handler.send_header("Content-Disposition", "attachment; filename*=UTF-8''" + urllib.parse.quote(path.name))
                    handler.end_headers()
                    shutil.copyfileobj(src, handler.wfile)
            return True
        if parsed.path == "/api/imports/point":
            if not _is_valid_uuid(session) or not _is_valid_uuid(item_id):
                raise ValueError("无效会话或资源")
            with store.read_resource(session, item_id) as (item, files, options):
                lon = float(qs.get("lon", ["nan"])[0])
                lat = float(qs.get("lat", ["nan"])[0])
                result = _load_import_layers().point_class(item, files, options, lon, lat)
            _send_strict_json(handler, 200, result, extra_headers=_NO_STORE)
            return True

        if parsed.path == "/api/imports/features":
            if not _is_valid_uuid(session) or not _is_valid_uuid(item_id):
                _send_strict_json(handler, 400, {"error": "无效的 session 或 id UUID 参数"}, extra_headers=_NO_STORE)
                return True
            with store.read_resource(session, item_id) as (item, files, options):
                layers = _load_import_layers()
                fc = layers.vector_features(item, files, options)
            if not isinstance(fc, dict):
                _send_strict_json(handler, 500, {"error": "矢量要素返回格式无效"}, extra_headers=_NO_STORE)
                return True
            _send_strict_json(handler, 200, fc, extra_headers=_NO_STORE)
            return True

        m = _IMPORT_TILE_RE.match(parsed.path)
        if m:
            z_s, x_s, y_s = m.groups()
            z, x, y = int(z_s), int(x_s), int(y_s)
            if z < 0 or z > 22 or x < 0 or y < 0 or x >= (2 ** z) or y >= (2 ** z):
                _send_strict_json(handler, 400, {"error": "无效的瓦片坐标"}, extra_headers=_NO_STORE)
                return True
            if not _is_valid_uuid(session) or not _is_valid_uuid(item_id):
                _send_strict_json(handler, 400, {"error": "无效的 session 或 id UUID 参数"}, extra_headers=_NO_STORE)
                return True
            hidden = _parse_hide_indices(qs.get("hide", [""])[0])
            with store.read_resource(session, item_id) as (item, files, options):
                layers = _load_import_layers()
                png_bytes = layers.render_tile(item, files, options, z, x, y, hidden)
            handler.send_bytes(200, "image/png", png_bytes, extra_headers=_NO_STORE)
            return True

        _send_strict_json(handler, 404, {"error": "不支持的导入接口路径"}, extra_headers=_NO_STORE)
        return True
    except (ConnectionAbortedError, ConnectionResetError, BrokenPipeError):
        # Map navigation cancels previous tile and feature requests.
        return True
    except PermissionError as exc:
        _send_strict_json(handler, 403, {"error": sanitize_error_message(str(exc), imagery_dir)}, extra_headers=_NO_STORE)
        return True
    except FileNotFoundError as exc:
        _send_strict_json(handler, 404, {"error": sanitize_error_message(str(exc), imagery_dir)}, extra_headers=_NO_STORE)
        return True
    except ValueError as exc:
        _send_strict_json(handler, 400, {"error": sanitize_error_message(str(exc), imagery_dir)}, extra_headers=_NO_STORE)
        return True
    except Exception as exc:
        _send_strict_json(handler, 500, {"error": sanitize_error_message(str(exc), imagery_dir)}, extra_headers=_NO_STORE)
        return True
