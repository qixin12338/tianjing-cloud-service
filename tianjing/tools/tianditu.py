"""Same-origin Tianditu WMTS proxy, 4326-to-3857 XYZ resampler, and cloud-fast 3D DEM."""
from collections import OrderedDict
from concurrent.futures import ThreadPoolExecutor
import io
import json
import math
import os
import re
import threading
import time
import urllib.parse
import urllib.request
import zlib

import numpy as np
from PIL import Image

try:
    import httpx
except ImportError:
    httpx = None

LAYERS = ("vec", "cva", "img", "cia", "ter", "cta")
TOKEN = re.compile(r"^[A-Za-z0-9_-]{1,256}$")
MAX_TILE = 2 * 1024 * 1024
TIMEOUT = 10
SIZE = 256
CACHE_MAX_ITEMS = 512
CACHE_MAX_BYTES = 24 * 1024 * 1024

_CACHE: OrderedDict[str, tuple[bytes, str]] = OrderedDict()
_CACHE_BYTES = 0
_CACHE_LOCK = threading.Lock()
_HTTPX_CLIENT = None
_HTTPX_LOCK = threading.Lock()
_ROW_POOL = ThreadPoolExecutor(max_workers=8, thread_name_prefix="tdt-row")
_FLAT_DEM_PNG: bytes | None = None
_TRANSPARENT_PNG: bytes | None = None
_TDT_BLOCKED_UNTIL = 0.0

_ARCGIS_WGS84 = {
    "img": "https://server.arcgisonline.com/ArcGIS/rest/services/World_Imagery/MapServer/tile/{z}/{y}/{x}",
    "vec": "https://server.arcgisonline.com/ArcGIS/rest/services/World_Street_Map/MapServer/tile/{z}/{y}/{x}",
    "ter": "https://server.arcgisonline.com/ArcGIS/rest/services/World_Topo_Map/MapServer/tile/{z}/{y}/{x}",
    "cia": "https://server.arcgisonline.com/ArcGIS/rest/services/Reference/World_Boundaries_and_Places/MapServer/tile/{z}/{y}/{x}",
}


def _is_cloud_mode() -> bool:
    return bool(os.environ.get("TJ_PUBLIC_HOST", "").strip())


def _get_httpx():
    global _HTTPX_CLIENT
    if httpx is None:
        return None
    with _HTTPX_LOCK:
        if _HTTPX_CLIENT is None:
            _HTTPX_CLIENT = httpx.Client(
                follow_redirects=False,
                timeout=httpx.Timeout(12.0, connect=5.0),
                limits=httpx.Limits(max_connections=64, max_keepalive_connections=32),
                headers={
                    "User-Agent": "Tianjing/1.0",
                    "Accept": "*/*",
                },
            )
        return _HTTPX_CLIENT


def _cache_get(key: str):
    with _CACHE_LOCK:
        item = _CACHE.get(key)
        if item is not None:
            _CACHE.move_to_end(key)
        return item


def _cache_put(key: str, data: bytes, content_type: str) -> None:
    global _CACHE_BYTES
    if not data or len(data) > MAX_TILE:
        return
    with _CACHE_LOCK:
        old = _CACHE.pop(key, None)
        if old is not None:
            _CACHE_BYTES -= len(old[0])
        _CACHE[key] = (data, content_type)
        _CACHE_BYTES += len(data)
        while len(_CACHE) > CACHE_MAX_ITEMS or _CACHE_BYTES > CACHE_MAX_BYTES:
            _, evicted = _CACHE.popitem(last=False)
            _CACHE_BYTES -= len(evicted[0])


def _send(h, status, body, content_type="application/json; charset=utf-8", cache_control="no-store"):
    data = body if isinstance(body, bytes) else json.dumps(body).encode()
    h.send_response(status)
    h.send_header("Content-Type", content_type)
    h.send_header("Content-Length", str(len(data)))
    h.send_header("Cache-Control", cache_control)
    h.end_headers()
    h.wfile.write(data)


def _valid_token():
    t = os.environ.get("TIANDITU_TK", "").strip()
    return t if TOKEN.fullmatch(t) else None


def _valid_browser_token():
    t = os.environ.get("TIANDITU_BROWSER_TK", "").strip()
    return t if TOKEN.fullmatch(t) else None


def _url(layer, z, x, y, token, matrix="w", sub_offset=0):
    sub = (x + y + sub_offset) % 8
    if layer == "swdx":
        q = urllib.parse.urlencode(dict(T="elv_c", x=x, y=y, l=z, tk=token))
        return f"https://t{sub}.tianditu.gov.cn/mapservice/swdx?{q}"
    q = urllib.parse.urlencode(dict(SERVICE="WMTS", REQUEST="GetTile", VERSION="1.0.0", LAYER=layer,
        STYLE="default", TILEMATRIXSET=matrix, FORMAT="tiles", TILEMATRIX=z, TILEROW=y, TILECOL=x, tk=token))
    return f"https://t{sub}.tianditu.gov.cn/{layer}_{matrix}/wmts?{q}"


class _NoRedirect(urllib.request.HTTPRedirectHandler):
    def redirect_request(self, req, fp, code, msg, headers, newurl):
        return None


def _transparent_png() -> bytes:
    global _TRANSPARENT_PNG
    if _TRANSPARENT_PNG is None:
        _TRANSPARENT_PNG = _png(Image.new("RGBA", (SIZE, SIZE), (0, 0, 0, 0)))
    return _TRANSPARENT_PNG


def _fetch_arcgis_fallback(layer: str, z: int, x: int, y: int) -> tuple[bytes, str]:
    """WGS84-aligned global CDN fallback when Tianditu WAF (HTTP 418) blocks overseas cloud IPs."""
    if layer in ("cva", "cta"):
        return _transparent_png(), "image/png"
    tmpl = _ARCGIS_WGS84.get(layer)
    if not tmpl:
        raise ValueError("no fallback layer")
    url = tmpl.format(z=z, x=x, y=y)
    client = _get_httpx()
    if client is not None:
        resp = client.get(url, headers={"User-Agent": "Mozilla/5.0"})
        if resp.status_code == 404 and layer == "cia":
            return _transparent_png(), "image/png"
        if resp.status_code != 200:
            raise ValueError(f"fallback status {resp.status_code}")
        raw = resp.content
    else:
        req = urllib.request.Request(url, headers={"User-Agent": "Mozilla/5.0"})
        with urllib.request.urlopen(req, timeout=TIMEOUT) as resp:
            raw = resp.read(MAX_TILE + 1)
    ct = _detect_image_content_type(raw)
    if ct is None or len(raw) > MAX_TILE:
        if layer == "cia":
            return _transparent_png(), "image/png"
        raise ValueError("invalid fallback image")
    return raw, ct


def _fetch_raw_tdt(layer, z, x, y, token, matrix="w") -> bytes:
    global _TDT_BLOCKED_UNTIL
    allowed_hosts = {f"t{i}.tianditu.gov.cn" for i in range(8)}
    if _is_cloud_mode() and httpx is not None:
        if time.time() < _TDT_BLOCKED_UNTIL:
            raise ValueError("tianditu cloud cooldown after WAF 418")
        client = _get_httpx()
        url = _url(layer, z, x, y, token, matrix, sub_offset=0)
        resp = client.get(
            url,
            timeout=3.0,
            headers={
                "User-Agent": "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/130.0.0.0 Safari/537.36",
                "Referer": "https://lbs.tianditu.gov.cn/",
                "Accept": "image/avif,image/webp,image/apng,image/*,*/*;q=0.8",
            },
        )
        if resp.status_code in (403, 418):
            _TDT_BLOCKED_UNTIL = time.time() + 300.0
            raise ValueError(f"tianditu waf {resp.status_code}")
        if resp.status_code != 200:
            raise ValueError(f"upstream status {resp.status_code}")
        u = urllib.parse.urlparse(str(resp.url))
        if u.scheme != "https" or u.hostname not in allowed_hosts:
            raise ValueError("unexpected upstream origin")
        raw = resp.content
        if not raw or len(raw) > MAX_TILE:
            raise ValueError("invalid tile size")
        return raw

    req = urllib.request.Request(_url(layer, z, x, y, token, matrix), headers={"User-Agent": "Tianjing/1.0", "Accept": "*/*"})
    opener = urllib.request.build_opener(_NoRedirect)
    with opener.open(req, timeout=TIMEOUT) as response:
        u = urllib.parse.urlparse(response.geturl())
        if u.scheme != "https" or u.hostname not in allowed_hosts:
            raise ValueError("unexpected upstream origin")
        raw = response.read(MAX_TILE + 1)
    if len(raw) > MAX_TILE:
        raise ValueError("tile too large")
    return raw


def _detect_image_content_type(raw: bytes) -> str | None:
    if raw.startswith(b"\xff\xd8\xff"):
        return "image/jpeg"
    if raw.startswith(b"\x89PNG\r\n\x1a\n"):
        return "image/png"
    return None


def _fetch(layer, z, x, y, token, matrix="w"):
    raw = _fetch_raw_tdt(layer, z, x, y, token, matrix)
    if layer == "swdx":
        decoder = zlib.decompressobj(47)
        data = decoder.decompress(raw, 150 * 150 * 4 + 1)
        if not decoder.eof or len(data) not in (45000, 90000):
            raise ValueError("unknown elevation tile")
        heights = np.frombuffer(data, dtype="<i2" if len(data) == 45000 else "<f4").reshape(150, 150)
        if not np.isfinite(heights).all() or heights.min() < -12000 or heights.max() > 10000:
            raise ValueError("invalid elevations")
        return Image.fromarray(heights.astype("float32")).resize((SIZE, SIZE), Image.Resampling.BILINEAR)
    with Image.open(io.BytesIO(raw)) as im:
        if im.format not in ("PNG", "JPEG") or im.size != (SIZE, SIZE):
            raise ValueError("invalid tile image")
        im.load()
        return im.convert("RGBA")


def _png(im):
    out = io.BytesIO()
    im.save(out, format="PNG", compress_level=1)
    return out.getvalue()


def _flat_dem_png() -> bytes:
    global _FLAT_DEM_PNG
    if _FLAT_DEM_PNG is None:
        # Mapbox Terrain-RGB encoding for 0.0m elevation: (0 + 10000) * 10 = 100000 -> (1, 134, 160)
        arr = np.empty((SIZE, SIZE, 3), dtype=np.uint8)
        arr[:, :, 0] = 1
        arr[:, :, 1] = 134
        arr[:, :, 2] = 160
        _FLAT_DEM_PNG = _png(Image.fromarray(arr, mode="RGB"))
    return _FLAT_DEM_PNG


def _fetch_terrarium_as_mapbox_png(z: int, x: int, y: int) -> bytes:
    """Fetch global Web Mercator Terrarium DEM from AWS Open Terrain and convert to Mapbox Terrain-RGB."""
    url = f"https://s3.amazonaws.com/elevation-tiles-prod/terrarium/{z}/{x}/{y}.png"
    client = _get_httpx()
    if client is not None:
        resp = client.get(url)
        if resp.status_code != 200:
            raise ValueError(f"terrarium status {resp.status_code}")
        raw = resp.content
    else:
        req = urllib.request.Request(url, headers={"User-Agent": "Tianjing/1.0"})
        with urllib.request.urlopen(req, timeout=TIMEOUT) as resp:
            raw = resp.read(MAX_TILE + 1)
    if not raw or len(raw) > MAX_TILE:
        raise ValueError("invalid terrarium tile")
    with Image.open(io.BytesIO(raw)) as im:
        rgb = np.asarray(im.convert("RGB"), dtype=np.float32)
    if rgb.shape[:2] != (SIZE, SIZE):
        rgb = np.asarray(Image.fromarray(rgb.astype(np.uint8)).resize((SIZE, SIZE), Image.Resampling.BILINEAR), dtype=np.float32)
    heights = (rgb[:, :, 0] * 256.0 + rgb[:, :, 1] + rgb[:, :, 2] / 256.0) - 32768.0
    val = np.rint((heights + 10000.0) * 10.0).clip(0, 16777215).astype(np.uint32)
    out = np.stack([(val >> 16) & 255, (val >> 8) & 255, val & 255], axis=-1).astype(np.uint8)
    return _png(Image.fromarray(out, mode="RGB"))


def _resample(layer, z, x, y, token):
    """Map destination Web Mercator pixel centers to Tianditu 4326 matrix pixels."""
    n = 1 << z
    # Source CRS: 2**z columns by 2**(z-1) rows, 256 pixels per tile.
    j = np.arange(SIZE, dtype=np.float64)
    my = math.pi - 2.0 * math.pi * (y + (j + 0.5) / SIZE) / n
    lat = np.degrees(np.arctan(np.sinh(my)))
    py = (90.0 - lat) / 180.0 * ((1 << (z - 1)) * SIZE) - 0.5
    # Longitude columns coincide. At most two geographic rows span one XYZ tile.
    rows = np.clip(np.rint(py).astype(int), 0, n // 2 * SIZE - 1)
    row0 = int(rows.min() // SIZE)
    row1 = int(rows.max() // SIZE)
    row_indices = list(range(row0, row1 + 1))
    if len(row_indices) == 1:
        parts = [np.asarray(_fetch(layer, z, x, row_indices[0], token, "c"))]
    else:
        futs = [_ROW_POOL.submit(_fetch, layer, z, x, r, token, "c") for r in row_indices]
        parts = [np.asarray(f.result()) for f in futs]
    strip = np.concatenate(parts)
    pixels = strip[rows - row0 * SIZE]
    if layer == "swdx":
        rgb = np.rint((pixels + 10000) * 10).clip(0, 16777215).astype(np.uint32)
        pixels = np.stack([(rgb >> 16) & 255, (rgb >> 8) & 255, rgb & 255], axis=-1).astype(np.uint8)
    return Image.fromarray(pixels)


def handle_tianditu(handler, parsed):
    if parsed.path.startswith("/api/tdt/") and getattr(handler, "headers", {}).get("Sec-Fetch-Site", "none") not in ("none", "same-origin"):
        _send(handler, 403, {"error": "same origin only"})
        return True
    if parsed.path == "/api/tdt/status":
        tk = _valid_token()
        btk = _valid_browser_token()
        body = {"configured": tk is not None or btk is not None, "terrain": tk is not None or btk is not None}
        if btk is not None:
            body["browserTk"] = btk
        _send(handler, 200, body)
        return True
    m = re.fullmatch(r"/api/tdt/([a-z0-9_]+)/([0-9]{1,2})/([0-9]{1,6})/([0-9]{1,6})\.png", parsed.path)
    if not m:
        return False
    requested, zs, xs, ys = m.groups()
    derived = requested.endswith("_c")
    layer = requested[:-2] if requested.endswith(("_w", "_c")) else requested
    if requested == "swdx":
        derived = True
    elif layer not in LAYERS or not requested.endswith(("_w", "_c")):
        _send(handler, 404, {"error": "invalid tile"})
        return True
    z, x, y = map(int, (zs, xs, ys))
    n = 1 << z
    if not (1 <= z <= 18 and x < n and y < n) or (layer == "swdx" and not 6 <= z <= 11):
        _send(handler, 400, {"error": "invalid tile coordinates"})
        return True
    token = _valid_token()
    if token is None:
        _send(handler, 503, {"error": "Tianditu is not configured"})
        return True

    cloud = _is_cloud_mode()
    cache_key = f"{requested}/{z}/{x}/{y}"
    if cloud:
        cached = _cache_get(cache_key)
        if cached is not None:
            _send(handler, 200, cached[0], cached[1], "public, max-age=86400")
            return True

    try:
        if cloud and layer == "swdx":
            # In overseas cloud (Render US), AWS Open Terrain Terrarium is ~20ms with 100% global coverage.
            try:
                payload = _fetch_terrarium_as_mapbox_png(z, x, y)
            except Exception:
                try:
                    payload = _png(_resample(layer, z, x, y, token))
                except Exception:
                    payload = _flat_dem_png()
            _cache_put(cache_key, payload, "image/png")
            _send(handler, 200, payload, "image/png", "public, max-age=86400")
            return True

        if cloud:
            try:
                if not derived:
                    raw = _fetch_raw_tdt(layer, z, x, y, token, "w")
                    ct = _detect_image_content_type(raw)
                    if ct is None:
                        raise ValueError("invalid tile image")
                    payload = raw
                else:
                    payload = _png(_resample(layer, z, x, y, token))
                    ct = "image/png"
            except Exception:
                payload, ct = _fetch_arcgis_fallback(layer, z, x, y)
            _cache_put(cache_key, payload, ct)
            _send(handler, 200, payload, ct, "public, max-age=86400")
            return True

        im = _resample(layer, z, x, y, token) if derived else _fetch(layer, z, x, y, token)
        payload = _png(im)
        _send(handler, 200, payload, "image/png", "public, max-age=86400")
    except Exception:
        _send(handler, 502, {"error": "Tianditu tile unavailable"})
    return True
