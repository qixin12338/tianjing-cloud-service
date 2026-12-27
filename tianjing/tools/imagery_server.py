import argparse
import io
import json
import math
import mimetypes
import os
import pathlib
import re
import tempfile
import urllib.parse
import uuid
import zipfile
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

import numpy as np
import rasterio
from PIL import Image
from rasterio.enums import Resampling
from rasterio.windows import from_bounds

try:
    from regions import serve_regions
    from tianditu import handle_tianditu
    from import_api import _check_local_origin_and_host, create_import_store, handle_import_get, handle_import_post
    from prepare_gf1 import prepare_geotiff
except ImportError:
    from .regions import serve_regions
    from .tianditu import handle_tianditu
    from .import_api import _check_local_origin_and_host, create_import_store, handle_import_get, handle_import_post
    from .prepare_gf1 import prepare_geotiff

MAX_UPLOAD_BYTES = 3 * 1024 * 1024 * 1024  # 3 GiB
UPLOAD_CHUNK_BYTES = 1024 * 1024  # 1 MiB
SAFE_ID_RE = re.compile(r"^[a-zA-Z0-9_-]{1,64}$")
TILE_RE = re.compile(r"^/api/imagery/([a-zA-Z0-9_-]{1,64})/(\d{1,2})/(\d+)/(\d+)\.png$")
ORIGIN_SHIFT = 20037508.342789244


def tile_bounds_3857(z: int, x: int, y: int) -> tuple[float, float, float, float]:
    n = 2 ** z
    tile_size = (2 * ORIGIN_SHIFT) / n
    minx = -ORIGIN_SHIFT + x * tile_size
    maxx = minx + tile_size
    maxy = ORIGIN_SHIFT - y * tile_size
    miny = maxy - tile_size
    return (minx, miny, maxx, maxy)


def render_tile_png(cog_path: pathlib.Path, z: int, x: int, y: int) -> bytes:
    minx, miny, maxx, maxy = tile_bounds_3857(z, x, y)
    with rasterio.open(cog_path) as ds:
        ds_minx, ds_miny, ds_maxx, ds_maxy = ds.bounds
        if maxx <= ds_minx or minx >= ds_maxx or maxy <= ds_miny or miny >= ds_maxy:
            img = Image.new("RGBA", (256, 256), (0, 0, 0, 0))
            buf = io.BytesIO()
            img.save(buf, format="PNG")
            return buf.getvalue()

        win = from_bounds(minx, miny, maxx, maxy, ds.transform)
        data = ds.read(
            [1, 2, 3, 4],
            window=win,
            out_shape=(4, 256, 256),
            boundless=True,
            fill_value=0,
            resampling=Resampling.bilinear,
        )
        rgba = np.transpose(data, (1, 2, 0)).astype(np.uint8)
        img = Image.fromarray(rgba, mode="RGBA")
        buf = io.BytesIO()
        img.save(buf, format="PNG")
        return buf.getvalue()


def public_image_record(item: dict) -> dict:
    return {
        "id": item["id"],
        "name": item["name"],
        "year": item["year"],
        "bounds": item["bounds"],
        "tileUrl": item["tileUrl"],
        "description": item["description"],
        "maxZoom": item["maxZoom"],
        **({"metadata": item["metadata"]} if item.get("metadata") else {}),
    }


def make_handler(dist_dir: pathlib.Path, imagery_dir: pathlib.Path, import_store=None):
    store = import_store
    if store is None:
        try:
            store = create_import_store(imagery_dir)
        except ImportError:
            store = None

    class ImageryHandler(BaseHTTPRequestHandler):
        protocol_version = "HTTP/1.1"

        def handle(self):
            try:
                super().handle()
            except (ConnectionAbortedError, ConnectionResetError, BrokenPipeError):
                pass

        def log_message(self, format, *args):
            pass

        def send_json(
            self,
            status: int,
            payload: dict,
            extra_headers: dict[str, str] | None = None,
        ) -> None:
            body = json.dumps(payload, ensure_ascii=False).encode("utf-8")
            self.send_response(status)
            self.send_header("Content-Type", "application/json; charset=utf-8")
            self.send_header("Content-Length", str(len(body)))
            self.send_header("X-Content-Type-Options", "nosniff")
            if extra_headers:
                for key, value in extra_headers.items():
                    self.send_header(key, value)
            self.end_headers()
            self.wfile.write(body)

        def send_bytes(
            self,
            status: int,
            content_type: str,
            data: bytes,
            extra_headers: dict[str, str] | None = None,
        ) -> None:
            self.send_response(status)
            self.send_header("Content-Type", content_type)
            self.send_header("Content-Length", str(len(data)))
            self.send_header("X-Content-Type-Options", "nosniff")
            if extra_headers:
                for key, value in extra_headers.items():
                    self.send_header(key, value)
            self.end_headers()
            self.wfile.write(data)

        def load_index(self) -> list[dict]:
            index_path = imagery_dir / "index.json"
            if not index_path.exists():
                return []
            return json.loads(index_path.read_text(encoding="utf-8")).get("images", [])

        def do_GET(self):
            parsed = urllib.parse.urlparse(self.path)
            if serve_regions(self, urllib.parse.unquote(parsed.path)) or handle_tianditu(self, parsed):
                return
            if handle_import_get(self, parsed, store, imagery_dir):
                return
            req_path = parsed.path

            if req_path.startswith("/api/monitor/"):
                denied = _check_local_origin_and_host(self.headers)
                if denied:
                    self.send_json(*denied)
                    return
                name = req_path.removeprefix("/api/monitor/")
                headers = {"Cache-Control": "no-store", "Cross-Origin-Resource-Policy": "same-origin"}
                if name == "status":
                    original = imagery_dir / "monitor.zip"
                    active = imagery_dir / "analysis.zip"
                    custom = active.is_file()
                    path = active if custom else original
                    try:
                        years = []
                        if path.is_file():
                            with zipfile.ZipFile(path) as package:
                                if package.getinfo("summary.json").file_size > 32 * 1024 * 1024:
                                    raise ValueError()
                                years = [p["year"] for p in json.loads(package.read("summary.json"))["periods"]]
                                if not years or not all(type(y) is int and 1000 <= y <= 9999 for y in years):
                                    raise ValueError()
                        self.send_json(200, dict(years=years, custom=custom,
                            canRestore=custom and original.is_file()), headers)
                    except (OSError, TypeError, KeyError, ValueError, zipfile.BadZipFile):
                        self.send_json(503, {"error": "本机成果包无法读取", "canRestore": custom and original.is_file()}, headers)
                    return
                if not re.fullmatch(r"summary\.json|(?:[1-9][0-9]{3}(?:-rgb)?|heat|change)\.png", name):
                    self.send_json(404, {"error": "未登记的监测资源"}, headers)
                    return
                try:
                    archive = imagery_dir / "analysis.zip"
                    with zipfile.ZipFile(archive if archive.exists() else imagery_dir / "monitor.zip") as package:
                        if package.getinfo(name).file_size > 32 * 1024 * 1024:
                            raise ValueError("oversized")
                        body = package.read(name)
                    self.send_bytes(200, "image/png" if name.endswith(".png") else "application/json", body, headers)
                except ConnectionError:
                    # Switching a layer cancels in-flight image requests.
                    return
                except (OSError, KeyError, ValueError, zipfile.BadZipFile):
                    self.send_json(503, {"error": "本机监测成果缺失或损坏，请重新生成"}, headers)
                return

            if req_path == "/api/imagery":
                images = [public_image_record(i) for i in self.load_index()]
                self.send_json(200, {"images": images})
                return

            if req_path == "/api/boundary":
                no_store = {"Cache-Control": "no-store"}
                boundary_path = (imagery_dir / "county.geojson").resolve()
                if not boundary_path.is_relative_to(imagery_dir.resolve()) or not boundary_path.is_file():
                    self.send_json(404, {"error": "未找到县界边界文件"}, no_store)
                    return

                if boundary_path.stat().st_size > 10 * 1024 * 1024:
                    self.send_json(422, {"error": "县界边界文件超过大小限制"}, no_store)
                    return

                try:
                    raw = json.loads(boundary_path.read_text(encoding="utf-8"))
                except (UnicodeDecodeError, json.JSONDecodeError):
                    self.send_json(400, {"error": "县界边界文件格式无效，无法解析 JSON"}, no_store)
                    return

                if not isinstance(raw, dict) or raw.get("type") != "Feature":
                    self.send_json(422, {"error": "县界边界必须为 GeoJSON Feature"}, no_store)
                    return

                props = raw.get("properties")
                if (
                    not isinstance(props, dict)
                    or props.get("name") != "容城县"
                    or props.get("sourceCrs") != "EPSG:4490"
                ):
                    self.send_json(422, {"error": "县界属性必须包含 name=容城县 且 sourceCrs=EPSG:4490"}, no_store)
                    return

                geometry = raw.get("geometry")
                if not isinstance(geometry, dict) or geometry.get("type") != "Polygon":
                    self.send_json(422, {"error": "县界几何类型必须为单个 Polygon"}, no_store)
                    return

                coords = geometry.get("coordinates")
                if not isinstance(coords, list) or len(coords) != 1:
                    self.send_json(422, {"error": "县界 Polygon 仅允许单个外环，不支持孔洞"}, no_store)
                    return

                ring = coords[0]
                if not isinstance(ring, list) or len(ring) < 4 or ring[0] != ring[-1]:
                    self.send_json(422, {"error": "县界外环坐标无效或未闭合"}, no_store)
                    return

                import math
                lons = []
                lats = []
                for pt in ring:
                    if not isinstance(pt, list) or len(pt) != 2:
                        self.send_json(422, {"error": "县界坐标点必须为二维经纬度"}, no_store)
                        return
                    lon, lat = pt[0], pt[1]
                    if (
                        not isinstance(lon, (int, float))
                        or not isinstance(lat, (int, float))
                        or isinstance(lon, bool)
                        or isinstance(lat, bool)
                    ):
                        self.send_json(422, {"error": "县界坐标点包含非数值类型"}, no_store)
                        return
                    try:
                        lon_f = float(lon)
                        lat_f = float(lat)
                    except OverflowError:
                        self.send_json(422, {"error": "县界坐标点数值溢出"}, no_store)
                        return
                    if (
                        not math.isfinite(lon_f)
                        or not math.isfinite(lat_f)
                        or lon_f < -180
                        or lon_f > 180
                        or lat_f < -90
                        or lat_f > 90
                    ):
                        self.send_json(422, {"error": "县界坐标点包含无效经纬度"}, no_store)
                        return
                    lons.append(lon_f)
                    lats.append(lat_f)

                bbox = raw.get("bbox")
                if not isinstance(bbox, list) or len(bbox) != 4:
                    self.send_json(422, {"error": "县界 bbox 字段无效"}, no_store)
                    return
                bbox_f = []
                for v in bbox:
                    if not isinstance(v, (int, float)) or isinstance(v, bool):
                        self.send_json(422, {"error": "县界 bbox 字段包含非数值"}, no_store)
                        return
                    try:
                        vf = float(v)
                    except OverflowError:
                        self.send_json(422, {"error": "县界 bbox 数值溢出"}, no_store)
                        return
                    if not math.isfinite(vf):
                        self.send_json(422, {"error": "县界 bbox 包含非有限数值"}, no_store)
                        return
                    bbox_f.append(vf)

                if bbox_f[0] >= bbox_f[2] or bbox_f[1] >= bbox_f[3]:
                    self.send_json(422, {"error": "县界 bbox 范围无效"}, no_store)
                    return

                actual_bbox = [min(lons), min(lats), max(lons), max(lats)]
                if any(abs(bbox_f[i] - actual_bbox[i]) > 1e-9 for i in range(4)):
                    self.send_json(422, {"error": "县界 bbox 与实际坐标极值不一致"}, no_store)
                    return

                try:
                    from shapely.geometry import Polygon as ShapelyPolygon
                    poly = ShapelyPolygon(ring)
                    if not poly.is_valid or poly.area <= 0:
                        self.send_json(422, {"error": "县界多边形存在自交或退化"}, no_store)
                        return
                except ImportError:
                    area2 = sum(
                        lons[i] * lats[i + 1] - lons[i + 1] * lats[i]
                        for i in range(len(ring) - 1)
                    )
                    if abs(area2) <= 0:
                        self.send_json(422, {"error": "县界多边形面积为 0（退化）"}, no_store)
                        return

                sanitized = {
                    "type": "Feature",
                    "properties": {
                        "name": "容城县",
                        "sourceCrs": "EPSG:4490",
                    },
                    "bbox": bbox,
                    "geometry": {
                        "type": "Polygon",
                        "coordinates": [ring],
                    },
                }
                self.send_json(200, sanitized, no_store)
                return

            m = TILE_RE.match(req_path)
            if m:
                img_id, z_s, x_s, y_s = m.groups()
                z, x, y = int(z_s), int(x_s), int(y_s)
                if z < 0 or z > 22 or x < 0 or y < 0 or x >= (2 ** z) or y >= (2 ** z):
                    self.send_json(400, {"error": "无效的瓦片坐标"})
                    return
                cog_path = (imagery_dir / img_id / "cog.tif").resolve()
                if not cog_path.is_relative_to(imagery_dir.resolve()) or not cog_path.exists():
                    self.send_json(404, {"error": "未找到指定影像"})
                    return
                png_bytes = render_tile_png(cog_path, z, x, y)
                self.send_bytes(200, "image/png", png_bytes)
                return

            # Static file serving (same-origin)
            rel = req_path.lstrip("/") or "index.html"
            candidate = (dist_dir / rel).resolve()
            if not candidate.is_relative_to(dist_dir.resolve()):
                self.send_json(403, {"error": "禁止访问目录外路径"})
                return
            if not candidate.exists() or candidate.is_dir():
                candidate = (dist_dir / "index.html").resolve()
            if not candidate.exists():
                self.send_json(404, {"error": "未找到静态资源"})
                return
            ctype, _ = mimetypes.guess_type(str(candidate))
            if candidate.name == "index.html":
                tags = b'<meta name="tj-analysis" content="local">' if store is not None else b""
                if any((imagery_dir / name).is_file() for name in ("analysis.zip", "monitor.zip")):
                    tags += b'<meta name="tj-monitor" content="local">'
                page = candidate.read_bytes().replace(b"<head>", b"<head>" + tags, 1)
                self.send_bytes(200, "text/html; charset=utf-8", page, {"Cache-Control": "no-store"})
                return
            self.send_bytes(200, ctype or "application/octet-stream", candidate.read_bytes())

        def do_POST(self):
            parsed = urllib.parse.urlparse(self.path)
            if handle_import_post(self, parsed, store, imagery_dir):
                return
            if parsed.path != "/api/imagery":
                self.send_json(404, {"error": "不支持的接口路径"})
                return

            if self.headers.get("X-Tianjing") != "local":
                self.send_json(403, {"error": "缺少本地授权请求头 X-Tianjing: local"})
                return

            try:
                content_len = int(self.headers.get("Content-Length", "0"))
            except ValueError:
                self.send_json(400, {"error": "无效的 Content-Length"})
                return

            if content_len <= 0:
                self.send_json(400, {"error": "上传内容为空"})
                return
            if content_len > MAX_UPLOAD_BYTES:
                self.send_json(413, {"error": "上传文件超过大小限制"})
                return

            qs = urllib.parse.parse_qs(parsed.query)
            year_raw = qs.get("year", [""])[0]
            name_raw = qs.get("name", [""])[0]
            if not re.fullmatch(r"\d{4}", year_raw):
                self.send_json(400, {"error": "年份参数无效，须为四位数字"})
                return
            year = int(year_raw)
            if year < 1000 or year > 9999:
                self.send_json(400, {"error": "年份参数无效，须为 1000-9999"})
                return

            clean_name = pathlib.Path(urllib.parse.unquote(name_raw)).name
            if not clean_name or ".." in name_raw or "/" in name_raw or "\\" in name_raw:
                self.send_json(400, {"error": "文件名参数无效"})
                return
            if pathlib.Path(clean_name).suffix.lower() not in (".tif", ".tiff"):
                self.send_json(400, {"error": "仅支持 .tif 或 .tiff 格式影像"})
                return

            stem = re.sub(r"[^a-zA-Z0-9_-]+", "-", pathlib.Path(clean_name).stem).strip("-") or "upload"
            image_id = f"{stem[:32]}-{year}-{uuid.uuid4().hex[:8]}"
            if not SAFE_ID_RE.match(image_id):
                image_id = f"upload-{year}-{uuid.uuid4().hex[:8]}"

            tmp_path = None
            try:
                with tempfile.NamedTemporaryFile(suffix=".tif", delete=False) as tmp:
                    remaining = content_len
                    while remaining > 0:
                        chunk = self.rfile.read(min(UPLOAD_CHUNK_BYTES, remaining))
                        if not chunk:
                            break
                        tmp.write(chunk)
                        remaining -= len(chunk)
                    tmp_path = pathlib.Path(tmp.name)

                entry = prepare_geotiff(
                    tmp_path,
                    imagery_dir,
                    image_id=image_id,
                    name=clean_name,
                    year=year,
                    description=f"{year} 本地上传影像，未精校不作量测",
                    require_gtiff=True,
                )
                self.send_json(201, public_image_record(entry))
            except Exception as exc:
                self.send_json(400, {"error": f"影像处理失败: {exc}"})
            finally:
                if tmp_path is not None and tmp_path.exists():
                    try:
                        tmp_path.unlink()
                    except OSError:
                        pass

    return ImageryHandler


def create_server(
    port: int,
    dist_dir: pathlib.Path,
    imagery_dir: pathlib.Path,
    import_store=None,
) -> ThreadingHTTPServer:
    imagery_dir.mkdir(parents=True, exist_ok=True)
    return ThreadingHTTPServer(("127.0.0.1", port), make_handler(dist_dir, imagery_dir, import_store=import_store))


def main():
    parser = argparse.ArgumentParser(description="田镜本地影像与静态资源服务")
    parser.add_argument("--port", type=int, default=4180)
    parser.add_argument("--dist", type=str, default="dist")
    parser.add_argument("--imagery-dir", type=str, default=".local-imagery")
    args = parser.parse_args()

    root = pathlib.Path(__file__).resolve().parents[1]
    if (pathlib.Path(args.imagery_dir).resolve() == root / ".local-imagery"
            and not (root / ".local-imagery/monitor.zip").is_file()
            and all((root.parent / f"挑战杯{year}").is_dir() for year in (2016,2024))):
        try:
            if __package__:
                from .prepare_monitor import main as prepare
            else:
                from prepare_monitor import main as prepare
            prepare()
        except Exception as exc:
            print(f"本机监测成果生成失败，保留导入入口。{exc}")
    server = create_server(args.port, pathlib.Path(args.dist), pathlib.Path(args.imagery_dir))
    print(f"Imagery server listening on http://127.0.0.1:{args.port}")
    try:
        server.serve_forever()
    except KeyboardInterrupt:
        pass
    finally:
        server.server_close()


if __name__ == "__main__":
    main()
