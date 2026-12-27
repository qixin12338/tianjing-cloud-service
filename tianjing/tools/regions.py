"""Read the local administrative boundaries without publishing the source files."""
import json
from functools import lru_cache
from pathlib import Path

ROOT = Path(__file__).resolve().parents[2]
FILES = {"省": "中国_省.geojson", "市": "中国_市.geojson", "县": "中国_县 (1).geojson"}


@lru_cache(maxsize=1)
def catalog():
    result = {}
    for level, name in FILES.items():
        path = ROOT / name
        if not path.is_file():
            continue
        for f in json.loads(path.read_bytes())["features"]:
            props = f["properties"]
            gb = props.get("gb")
            if not gb or f["geometry"]["type"] not in ("Polygon", "MultiPolygon"):
                continue
            key = f"{level}-{gb}"
            if key in result:
                raise ValueError("行政区编码重复")
            result[key] = ({"id": key, "name": props["name"], "level": level}, f)
    return result


def lookup(key):
    if not isinstance(key, str) or key not in catalog():
        raise ValueError("分析区不可用，请检查本机行政区文件并重新选择")
    return catalog()[key]


def serve_regions(handler, path):
    if path != "/api/regions" and not path.startswith("/api/regions/"):
        return False
    try:
        data = ([record for record, _ in catalog().values()] if path == "/api/regions"
                else {"type": "FeatureCollection", "features": [lookup(path.split("/")[-1])[1]]})
        handler.send_json(200, data, {"Cache-Control": "no-store"})
    except (ConnectionAbortedError, ConnectionResetError, BrokenPipeError):
        return True
    except (ValueError, OSError, KeyError, TypeError):
        try:
            handler.send_json(422, {"error": "本机行政区数据不可用"})
        except (ConnectionAbortedError, ConnectionResetError, BrokenPipeError):
            pass
    return True
