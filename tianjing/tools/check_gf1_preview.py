#!/usr/bin/env python3
"""
Manual-only browser preview tile checker for real 2016 GF1 imagery served on 127.0.0.1.

Scope & Limitations:
- Only verifies browsing coverage, non-transparent PNG texture, and valid target pixels.
- Does NOT claim geometric accuracy, radiometric calibration, or classification accuracy.
- Strictly restricts HTTP requests to local same-origin http://127.0.0.1:<port>.
- Does NOT import server internals or write real imagery files.
"""

from __future__ import annotations

import argparse
import json
import math
import struct
import threading
import urllib.parse
import urllib.request
import zlib
from http.server import BaseHTTPRequestHandler, HTTPServer
from typing import Any

# Independent reference points from evidence/031-gf1-reference.md
REFERENCE_POINTS = [
    {"name": "rongcheng_center", "lon": 115.86, "lat": 39.05},
    {"name": "demo_center", "lon": 115.805, "lat": 39.005},
    {"name": "scene_center", "lon": 115.549596, "lat": 39.294749},
]


def lonlat_to_tile_and_pixel(lon: float, lat: float, zoom: int, tile_size: int = 256) -> dict[str, int]:
    """Compute Web Mercator XYZ tile indices and pixel coordinates inside a 256px tile."""
    n = 2**zoom
    x_float = (lon + 180.0) / 360.0 * n
    lat_rad = math.radians(lat)
    y_float = (1.0 - math.asinh(math.tan(lat_rad)) / math.pi) / 2.0 * n

    x_tile = int(math.floor(x_float))
    y_tile = int(math.floor(y_float))
    px_x = min(tile_size - 1, max(0, int(math.floor((x_float - x_tile) * tile_size))))
    px_y = min(tile_size - 1, max(0, int(math.floor((y_float - y_tile) * tile_size))))
    return {"z": zoom, "x": x_tile, "y": y_tile, "px_x": px_x, "px_y": px_y}


def validate_relative_tile_url(tile_url: str) -> str:
    """Ensure tileUrl is a relative path (no external host or scheme)."""
    parsed = urllib.parse.urlparse(tile_url)
    if parsed.scheme or parsed.netloc or not tile_url.startswith("/"):
        raise ValueError(f"Refusing non-relative or external tileUrl: {tile_url!r}")
    return tile_url


def fetch_local(port: int, rel_path: str, timeout: float = 10.0) -> bytes:
    """Fetch a path strictly from http://127.0.0.1:<port>."""
    if not rel_path.startswith("/"):
        raise ValueError(f"Path must start with '/': {rel_path!r}")
    url = f"http://127.0.0.1:{port}{rel_path}"
    parsed = urllib.parse.urlparse(url)
    if parsed.scheme != "http" or parsed.hostname != "127.0.0.1":
        raise ValueError(f"Blocked non-local request: {url!r}")
    req = urllib.request.Request(url, method="GET")
    with urllib.request.urlopen(req, timeout=timeout) as resp:
        if resp.status != 200:
            raise RuntimeError(f"HTTP {resp.status} for {url}")
        return resp.read()


def _paeth(a: int, b: int, c: int) -> int:
    p = a + b - c
    pa = abs(p - a)
    pb = abs(p - b)
    pc = abs(p - c)
    if pa <= pb and pa <= pc:
        return a
    if pb <= pc:
        return b
    return c


def decode_png_rgba(png_bytes: bytes) -> tuple[int, int, list[tuple[int, int, int, int]]]:
    """Decode an 8-bit RGB or RGBA PNG into (width, height, flat RGBA pixel list)."""
    if png_bytes[:8] != b"\x89PNG\r\n\x1a\n":
        raise ValueError("Invalid PNG signature")
    pos = 8
    width = height = bit_depth = color_type = 0
    idat_chunks: list[bytes] = []
    while pos < len(png_bytes):
        length = struct.unpack(">I", png_bytes[pos : pos + 4])[0]
        ctype = png_bytes[pos + 4 : pos + 8]
        cdata = png_bytes[pos + 8 : pos + 8 + length]
        pos += 12 + length
        if ctype == b"IHDR":
            width, height, bit_depth, color_type, _, _, _ = struct.unpack(">IIBBBBB", cdata)
        elif ctype == b"IDAT":
            idat_chunks.append(cdata)
        elif ctype == b"IEND":
            break

    if bit_depth != 8 or color_type not in (2, 6):
        raise ValueError(f"Unsupported PNG format: bit_depth={bit_depth}, color_type={color_type}")
    bpp = 4 if color_type == 6 else 3
    raw = zlib.decompress(b"".join(idat_chunks))
    stride = width * bpp
    pixels: list[tuple[int, int, int, int]] = []
    prev_row = bytearray(stride)
    idx = 0
    for _ in range(height):
        ftype = raw[idx]
        idx += 1
        scan = bytearray(raw[idx : idx + stride])
        idx += stride
        for i in range(stride):
            left = scan[i - bpp] if i >= bpp else 0
            up = prev_row[i]
            up_left = prev_row[i - bpp] if i >= bpp else 0
            if ftype == 1:
                scan[i] = (scan[i] + left) & 0xFF
            elif ftype == 2:
                scan[i] = (scan[i] + up) & 0xFF
            elif ftype == 3:
                scan[i] = (scan[i] + ((left + up) >> 1)) & 0xFF
            elif ftype == 4:
                scan[i] = (scan[i] + _paeth(left, up, up_left)) & 0xFF
            elif ftype != 0:
                raise ValueError(f"Unsupported PNG filter type: {ftype}")
        prev_row = scan
        for x in range(0, stride, bpp):
            r, g, b = scan[x], scan[x + 1], scan[x + 2]
            a = scan[x + 3] if bpp == 4 else 255
            pixels.append((r, g, b, a))
    return width, height, pixels


def select_real_2016_gf1(payload: dict[str, Any]) -> dict[str, Any]:
    """Select the real 2016 GF1 entry from GET /api/imagery images array."""
    images = payload.get("images")
    if not isinstance(images, list):
        raise ValueError("GET /api/imagery response missing 'images' array")
    for item in images:
        if not isinstance(item, dict):
            continue
        year = item.get("year")
        mode = str(item.get("mode", "real")).lower()
        ident = f"{item.get('id', '')} {item.get('sensor', '')} {item.get('name', '')} {item.get('title', '')}".lower()
        if year == 2016 and mode != "demo" and ("gf1" in ident or "wfv" in ident):
            return item
    raise RuntimeError("No real 2016 GF1 entry found in /api/imagery images")


def check_point_in_bounds(lon: float, lat: float, bounds: list[float] | None) -> bool:
    if not bounds or len(bounds) != 4:
        return True
    min_lon, min_lat, max_lon, max_lat = bounds
    return min_lon <= lon <= max_lon and min_lat <= lat <= max_lat


def verify_preview(port: int, zoom: int = 13) -> dict[str, Any]:
    """Run manual preview verification against http://127.0.0.1:<port>."""
    imagery_raw = fetch_local(port, "/api/imagery")
    payload = json.loads(imagery_raw.decode("utf-8"))
    entry = select_real_2016_gf1(payload)
    tile_tpl = validate_relative_tile_url(str(entry["tileUrl"]))
    bounds = entry.get("bounds")

    results = []
    for pt in REFERENCE_POINTS:
        in_bounds = check_point_in_bounds(pt["lon"], pt["lat"], bounds)
        if not in_bounds:
            raise AssertionError(f"Point {pt['name']} outside advertised bounds {bounds}")
        tp = lonlat_to_tile_and_pixel(pt["lon"], pt["lat"], zoom)
        tile_path = (
            tile_tpl.replace("{z}", str(tp["z"]))
            .replace("{x}", str(tp["x"]))
            .replace("{y}", str(tp["y"]))
        )
        validate_relative_tile_url(tile_path)
        png_bytes = fetch_local(port, tile_path)
        w, h, pixels = decode_png_rgba(png_bytes)
        if w != 256 or h != 256:
            raise AssertionError(f"Expected 256x256 tile, got {w}x{h}")

        non_transparent = [p for p in pixels if p[3] > 0]
        if not non_transparent:
            raise AssertionError(f"Tile {tile_path} is completely transparent")
        unique_rgb = {(p[0], p[1], p[2]) for p in non_transparent}
        if len(unique_rgb) < 2:
            raise AssertionError(f"Tile {tile_path} lacks texture (single flat color)")

        target_rgba = pixels[tp["px_y"] * w + tp["px_x"]]
        if target_rgba[3] == 0:
            raise AssertionError(f"Target pixel ({tp['px_x']},{tp['px_y']}) is transparent in {tile_path}")

        results.append(
            {
                "name": pt["name"],
                "lon": pt["lon"],
                "lat": pt["lat"],
                "tile": f"{tp['z']}/{tp['x']}/{tp['y']}",
                "pixel": [tp["px_x"], tp["px_y"]],
                "target_rgba": list(target_rgba),
                "non_transparent_pct": round(len(non_transparent) / len(pixels) * 100, 2),
                "unique_colors": len(unique_rgb),
            }
        )

    return {
        "note": "仅检验浏览覆盖、非透明纹理与目标像素有效，不宣称几何或辐射精度。",
        "entry_id": entry.get("id"),
        "tileUrl": tile_tpl,
        "zoom": zoom,
        "points": results,
    }


def _encode_synthetic_rgba_png(width: int = 256, height: int = 256) -> bytes:
    """Create an in-memory synthetic 256x256 textured RGBA PNG for --self-test."""
    def chunk(tag: bytes, data: bytes) -> bytes:
        return struct.pack(">I", len(data)) + tag + data + struct.pack(">I", zlib.crc32(tag + data) & 0xFFFFFFFF)

    rows = bytearray()
    for y in range(height):
        rows.append(0)
        for x in range(width):
            r = (x * 3 + y) % 200 + 30
            g = (x + y * 2) % 200 + 30
            b = (x ^ y) % 200 + 30
            a = 255
            rows.extend((r, g, b, a))
    ihdr = struct.pack(">IIBBBBB", width, height, 8, 6, 0, 0, 0)
    return (
        b"\x89PNG\r\n\x1a\n"
        + chunk(b"IHDR", ihdr)
        + chunk(b"IDAT", zlib.compress(bytes(rows)))
        + chunk(b"IEND", b"")
    )


def run_self_test() -> None:
    """Self-test calculation and PNG verification using independent synthetic in-memory data."""
    sample_png = _encode_synthetic_rgba_png()

    class MockHandler(BaseHTTPRequestHandler):
        def do_GET(self) -> None:
            if self.path == "/api/imagery":
                body = json.dumps(
                    {
                        "images": [
                            {
                                "id": "gf1-2016-real",
                                "year": 2016,
                                "sensor": "GF1-WFV2",
                                "mode": "real",
                                "bounds": [114.1, 38.1, 117.0, 40.5],
                                "tileUrl": "/api/tiles/gf1-2016/{z}/{x}/{y}.png",
                            }
                        ]
                    }
                ).encode("utf-8")
                self.send_response(200)
                self.send_header("Content-Type", "application/json")
                self.end_headers()
                self.wfile.write(body)
            elif self.path.startswith("/api/tiles/gf1-2016/") and self.path.endswith(".png"):
                self.send_response(200)
                self.send_header("Content-Type", "image/png")
                self.end_headers()
                self.wfile.write(sample_png)
            else:
                self.send_response(404)
                self.end_headers()

        def log_message(self, format: str, *args: Any) -> None:
            return

    server = HTTPServer(("127.0.0.1", 0), MockHandler)
    port = server.server_address[1]
    t = threading.Thread(target=server.serve_forever, daemon=True)
    t.start()
    try:
        res = verify_preview(port, zoom=13)
        assert len(res["points"]) == 3
        print("SELF_TEST_OK")
        print(json.dumps(res, indent=2, ensure_ascii=False))
    finally:
        server.shutdown()
        server.server_close()


def main() -> None:
    parser = argparse.ArgumentParser(description="Manual GF1 2016 preview tile checker (127.0.0.1 only).")
    parser.add_argument("--port", type=int, help="Local server port on 127.0.0.1")
    parser.add_argument("--zoom", type=int, default=13, help="Web Mercator zoom level (default: 13)")
    parser.add_argument("--self-test", action="store_true", help="Run synthetic in-memory self-test")
    args = parser.parse_args()

    if args.self_test:
        run_self_test()
        return
    if not args.port:
        parser.error("--port is required unless --self-test is set")
    report = verify_preview(args.port, zoom=args.zoom)
    print(json.dumps(report, indent=2, ensure_ascii=False))


if __name__ == "__main__":
    main()
