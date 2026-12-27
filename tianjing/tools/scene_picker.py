"""Only a user-selected local image may initiate sibling discovery."""
import json
import subprocess
import sys
import threading
import uuid
from pathlib import Path

_picker = threading.Lock()
BINARY = (".dat", ".img", ".bil", ".bip", ".bsq", "")
PRIMARY = (".tiff", ".tif", ".jp2")


def companions(image):
    def regular(p):
        return not p.is_symlink() and not getattr(p, "is_junction", lambda: False)() and p.is_file()

    if not regular(image):
        raise ValueError("请选择本机普通影像文件")
    suffix = image.suffix.lower()
    if suffix == ".hdr":
        stem_path = image.with_suffix("")
        if stem_path.suffix.lower() in BINARY and regular(stem_path):
            candidates = [stem_path]
        else:
            candidates = [image.with_suffix(ext) for ext in PRIMARY + BINARY if regular(image.with_suffix(ext))]
        if len(candidates) != 1:
            raise ValueError("未找到唯一对应的像元文件，请直接选择主影像")
        image = candidates[0]
        suffix = image.suffix.lower()
    result = [image]
    if suffix in PRIMARY:
        for ext in (".rpb", ".xml"):
            side = image.with_suffix(ext)
            if regular(side):
                result.append(side)
        return result
    if suffix in BINARY:
        h1 = image.with_suffix(".hdr")
        h2 = Path(str(image) + ".hdr")
        found_hdrs = [h for h in (h1, h2) if regular(h)]
        if len(found_hdrs) > 1:
            raise ValueError("存在多个 ENVI 头文件（.hdr 与 .dat.hdr），请明确选择其中一个")
        if found_hdrs:
            result.append(found_hdrs[0])
        elif suffix != ".img":
            raise ValueError("未找到同名 ENVI 头文件，请确认主影像与 .hdr 放在同一目录")
    else:
        header = Path(str(image) + ".hdr")
        if regular(header):
            result.append(header)
        else:
            raise ValueError("未找到同名 ENVI 头文件，请确认主影像与 .hdr 放在同一目录")
    for xml_cand in (image.with_suffix(".xml"), Path(str(image) + ".xml")):
        if regular(xml_cand) and xml_cand not in result:
            result.append(xml_cand)
    return result


def select_image():
    proc = subprocess.run([sys.executable, "-I", str(Path(__file__).resolve())],
                  capture_output=True, check=True, timeout=180)
    return json.loads(proc.stdout)


def pick(store, session):
    if not _picker.acquire(False):
        raise ValueError("已有选图窗口，请先完成或取消选择")
    try:
        try:
            selected = select_image()
        except (OSError, subprocess.SubprocessError, ValueError):
            raise ValueError("本机选图窗口不可用或已超时，请使用选择目录") from None
        if not selected:
            return {"cancelled": True}
        batch = str(uuid.uuid4())
        try:
            files = companions(Path(selected))
            for p in files:
                with p.open("rb") as src:
                    store.upload(session, batch, p.name, src, p.stat().st_size)
            return {"batch": batch, "names": [p.name for p in files]}
        except Exception as exc:
            try:
                store.action("discard", {"session": session, "batch": batch})
            except Exception:
                pass
            if isinstance(exc, ValueError):
                raise
            raise ValueError("无法读取所选影像及其配套文件") from None
    finally:
        _picker.release()


if __name__ == "__main__":
    import tkinter as tk
    from tkinter.filedialog import askopenfilename
    root = tk.Tk()
    root.withdraw()
    root.attributes("-topmost", True)
    chosen = askopenfilename(parent=root, title="田镜 · 只选一张主影像，自动读取同名定位和元数据文件",
                             filetypes=[("所有文件（含无扩展名影像）", "*"), ("遥感影像", "*.tif *.tiff *.hdr *.img *.dat *.jp2")])
    root.destroy()
    print(json.dumps(chosen or ""))
