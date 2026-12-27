"""Same-origin Tianditu WMTS proxy and 4326-to-3857 XYZ resampler."""
import io
import json
import math
import zlib
import numpy as np
import os
import re
import urllib.parse
import urllib.request

from PIL import Image

LAYERS = ("vec", "cva", "img", "cia", "ter", "cta")
TOKEN = re.compile(r"^[A-Za-z0-9_-]{1,256}$")
MAX_TILE = 2 * 1024 * 1024
TIMEOUT = 8
SIZE = 256


def _send(h, status, body, content_type="application/json; charset=utf-8"):
    data = body if isinstance(body, bytes) else json.dumps(body).encode()
    h.send_response(status)
    h.send_header("Content-Type", content_type)
    h.send_header("Content-Length", str(len(data)))
    h.send_header("Cache-Control", "no-store")
    h.end_headers()
    h.wfile.write(data)


def _valid_token():
    t = os.environ.get("TIANDITU_TK", "").strip()
    return t if TOKEN.fullmatch(t) else None


def _url(layer, z, x, y, token, matrix="w"):
    sub = (x + y) % 8
    if layer == "swdx":
        q = urllib.parse.urlencode(dict(T="elv_c", x=x, y=y, l=z, tk=token))
        return f"https://t{sub}.tianditu.gov.cn/mapservice/swdx?{q}"
    q = urllib.parse.urlencode(dict(SERVICE="WMTS", REQUEST="GetTile", VERSION="1.0.0", LAYER=layer,
        STYLE="default", TILEMATRIXSET=matrix, FORMAT="tiles", TILEMATRIX=z, TILEROW=y, TILECOL=x, tk=token))
    return f"https://t{sub}.tianditu.gov.cn/{layer}_{matrix}/wmts?{q}"


class _NoRedirect(urllib.request.HTTPRedirectHandler):
    def redirect_request(self, req, fp, code, msg, headers, newurl):
        return None


def _fetch(layer, z, x, y, token, matrix="w"):
    req = urllib.request.Request(_url(layer, z, x, y, token, matrix), headers={"User-Agent": "Tianjing/1.0", "Accept": "*/*"})
    opener = urllib.request.build_opener(_NoRedirect)
    with opener.open(req, timeout=TIMEOUT) as response:
        u = urllib.parse.urlparse(response.geturl())
        if u.scheme != "https" or u.hostname not in {f"t{i}.tianditu.gov.cn" for i in range(8)}:
            raise ValueError("unexpected upstream origin")
        raw = response.read(MAX_TILE + 1)
    if len(raw) > MAX_TILE:
        raise ValueError("tile too large")
    if layer == "swdx":
        decoder = zlib.decompressobj(47)
        data = decoder.decompress(raw, 150 * 150 * 4 + 1)
        if not decoder.eof or len(data) not in (45000, 90000):
            raise ValueError("unknown elevation tile")
        heights = np.frombuffer(data, dtype="<i2" if len(data)==45000 else "<f4").reshape(150,150)
        if not np.isfinite(heights).all() or heights.min() < -12000 or heights.max() > 10000:
            raise ValueError("invalid elevations")
        return Image.fromarray(heights.astype("float32")).resize((SIZE,SIZE), Image.Resampling.BILINEAR)
    with Image.open(io.BytesIO(raw)) as im:
        if im.format not in ("PNG", "JPEG") or im.size != (SIZE, SIZE):
            raise ValueError("invalid tile image")
        im.load()
        return im.convert("RGBA")


def _png(im):
    out = io.BytesIO()
    im.save(out, format="PNG")
    return out.getvalue()


def _resample(layer, z, x, y, token):
    """Map destination Web Mercator pixel centers to Tianditu 4326 matrix pixels."""
    n = 1 << z
    # Source CRS: 2**z columns by 2**(z-1) rows, 256 pixels per tile.
    py = []
    for j in range(SIZE):
        my = math.pi - 2 * math.pi * (y + (j + .5) / SIZE) / n
        lat = math.degrees(math.atan(math.sinh(my)))
        py.append((90.0 - lat) / 180.0 * ((1 << (z - 1)) * SIZE) - .5)
    # Longitude columns coincide. At most two geographic rows span one XYZ tile.
    rows = np.clip(np.rint(py).astype(int), 0, n//2*SIZE-1)
    row0 = rows.min() // SIZE
    strip = np.concatenate([np.asarray(_fetch(layer, z, x, r, token, "c"))
                            for r in range(row0, rows.max()//SIZE+1)])
    pixels = strip[rows-row0*SIZE]
    if layer == "swdx":
        rgb = np.rint((pixels+10000)*10).clip(0,16777215).astype(np.uint32)
        pixels = np.stack([rgb >> 16, rgb >> 8, rgb], axis=-1).astype(np.uint8)
    return Image.fromarray(pixels)


def handle_tianditu(handler, parsed):
    if parsed.path.startswith("/api/tdt/") and getattr(handler, "headers", {}).get("Sec-Fetch-Site", "none") not in ("none", "same-origin"):
        _send(handler, 403, {"error": "same origin only"})
        return True
    if parsed.path == "/api/tdt/status":
        _send(handler, 200, {"configured": _valid_token() is not None, "terrain": _valid_token() is not None})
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
        _send(handler, 404, {"error": "invalid tile"}); return True
    z, x, y = map(int, (zs, xs, ys)); n = 1 << z
    if not (1 <= z <= 18 and x < n and y < n) or (layer == "swdx" and not 6 <= z <= 11):
        _send(handler, 400, {"error": "invalid tile coordinates"}); return True
    token = _valid_token()
    if token is None:
        _send(handler, 503, {"error": "Tianditu is not configured"}); return True
    try:
        im = _resample(layer, z, x, y, token) if derived else _fetch(layer, z, x, y, token)
        _send(handler, 200, _png(im), "image/png")
    except Exception:
        _send(handler, 502, {"error": "Tianditu tile unavailable"})
    return True
