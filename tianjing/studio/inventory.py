#!/usr/bin/env python3
"""ENVI 5.6 full feature inventory generator (read-only).

Collects menus, context menus, toolbox tree, classic interactive actions,
built-in workbench algorithms, and all 266 .task templates (240 + 26).
Deduplicates by stable ID and records unlinked actions and dependency notes.

Exports:
- build_inventory() -> JSON-serializable dict with keys: actions, summary, sources
"""

from __future__ import annotations

import json
from pathlib import Path
import sys
from typing import Any

HERE = Path(__file__).resolve().parent
if str(HERE) not in sys.path:
    sys.path.insert(0, str(HERE))

import catalog  # noqa: E402

TEMPLATES_ROOT = catalog.BASE / "resource/templates"
OUTPUT_JSON = HERE / "inventory.json"

UI_CONFIG_SPECS: list[tuple[str, str, str]] = [
    ("envi_toolbox_config.json", "toolbox", "工具箱"),
    ("envi_ui_tool_config.json", "ui_menu", "主界面菜单"),
    ("context_menus_datamgr_config.json", "ctx_datamgr", "右键菜单(数据管理器)"),
    ("context_menus_layermgr_config.json", "ctx_layermgr", "右键菜单(图层管理器)"),
    ("context_menus_mainwindow_config.json", "ctx_mainwindow", "右键菜单(主窗口)"),
    ("context_menus_overviewwindow_config.json", "ctx_overview", "右键菜单(鹰眼图)"),
    ("context_menus_toolbox_config.json", "ctx_toolbox", "右键菜单(工具箱)"),
]


def _prop_map(node: dict[str, Any]) -> dict[str, str]:
    return {
        str(p.get("name", "")): str(p.get("value", ""))
        for p in node.get("properties", [])
        if isinstance(p, dict)
    }


def _param_map(node: dict[str, Any]) -> dict[str, str]:
    return {
        str(p.get("name", "")): str(p.get("value", ""))
        for p in node.get("parameters", [])
        if isinstance(p, dict)
    }


def _infer_dependencies(
    task_info: dict[str, Any] | None,
    operation: str,
    is_flaash: bool,
    mode: str,
    enabled: bool,
) -> list[str]:
    deps: list[str] = []
    if is_flaash:
        deps.append("ENVI_MODTRAN")
    if mode == "builtin":
        deps.append("local_python_numpy_rasterio")
    elif mode == "envi_task":
        deps.append("ENVI_5.6_taskengine.exe")
    elif mode == "desktop" or not enabled:
        if "ClassicBridge" in operation:
            deps.append("ENVI_Desktop_ClassicBridge")
        elif "Workflow" in operation:
            deps.append("ENVI_Desktop_Workflow")
        elif "ENVITask" in operation or task_info:
            deps.append("ENVI_Desktop_Objects")
        else:
            deps.append("ENVI_Desktop_UI")
    if task_info:
        if task_info.get("needs_secondary_raster"):
            deps.append("secondary_raster")
        if task_info.get("needs_vector"):
            deps.append("vector_file")
    return deps


def _build_note(
    task_info: dict[str, Any] | None,
    operation: str,
    is_flaash: bool,
    linked_task: str | None,
    enabled: bool,
) -> str:
    if is_flaash:
        return "需原版 ENVI MODTRAN 模块，离线工作台仅保留条目（可改用 DOS 暗像元大气校正或 QUAC）。"
    if task_info is not None:
        if enabled:
            if task_info["mode"] == "builtin":
                return "已关联工作台内置离线算法，可直接运行。"
            return "已关联 ENVI 5.6 taskengine 任务，支持无界面运行。"
        desc = str(task_info.get("description", "")).strip()
        return desc or "依赖桌面对象/多栅格序列或未受支持必填参数，仅保留在桌面模式。"
    if linked_task is None:
        if "ClassicBridge" in operation:
            return "未关联无界面任务：经典交互式桥接动作（需原版 ENVI 桌面界面）。"
        if "Workflow" in operation:
            return "未关联无界面任务：向导式交互工作流（需原版 ENVI 桌面界面）。"
        if operation:
            return f"未关联无界面任务：桌面交互动作（{operation}）。"
        return "未关联无界面任务：纯界面动作。"
    return "关联任务未在本地模板目录中找到。"


def _collect_ui_actions(
    filename: str,
    source_key: str,
    root_label: str,
    chn: dict[str, str],
    eng: dict[str, str],
    task_index: dict[str, dict[str, Any]],
) -> tuple[list[dict[str, Any]], int, int]:
    """Return (actions, raw_action_count, deduped_count)."""
    cfg_path = TEMPLATES_ROOT / filename
    if not cfg_path.is_file():
        return [], 0, 0
    raw = json.loads(cfg_path.read_text(encoding="utf-8-sig", errors="replace"))

    actions: list[dict[str, Any]] = []
    seen_ids: set[str] = set()
    raw_count = 0
    deduped_count = 0

    def walk(node: Any, path_labels: list[str], path_ids: list[str]) -> None:
        nonlocal raw_count, deduped_count
        if isinstance(node, list):
            for item in node:
                walk(item, path_labels, path_ids)
            return
        if not isinstance(node, dict):
            return

        cls = str(node.get("class", ""))
        nid = str(node.get("id", "")).strip()
        props = _prop_map(node)
        name_key = props.get("NAME", "")
        label_en = eng.get(name_key) or nid or name_key
        label_zh = chn.get(name_key) or label_en

        if cls == "IDLcfUIContainer":
            # Skip synthetic top wrapper ids from display path
            skip = nid in ("", "$TOOL", "UI", "Toolbox")
            next_labels = path_labels if skip else path_labels + [label_zh]
            next_ids = path_ids if skip else path_ids + [nid]
            for k, v in node.items():
                if isinstance(v, (list, dict)):
                    walk(v, next_labels, next_ids)
            return

        if cls == "IDLcfUIAdaptorAction":
            raw_count += 1
            params = _param_map(node)
            op = props.get("OPERATION", "")
            raw_task_name = params.get("TASK_NAME") or None
            is_flaash = "flaash" in f"{nid} {name_key} {label_en} {label_zh}".lower()

            if raw_task_name and raw_task_name in task_index:
                linked_task: str | None = raw_task_name
            elif source_key == "toolbox":
                linked_task = catalog._match_classic_link(nid, name_key, label_en, label_zh)
            else:
                linked_task = raw_task_name if (raw_task_name and raw_task_name in task_index) else None

            task_info = task_index.get(linked_task) if linked_task else None
            mode = "desktop" if is_flaash or not task_info else str(task_info["mode"])
            enabled = bool(task_info and task_info.get("enabled")) and not is_flaash

            # Build stable ID from source + container path + action id
            id_suffix = "/".join(path_ids + ([nid] if nid else [f"unnamed_{raw_count}"]))
            stable_id = f"{source_key}:{id_suffix}"
            if stable_id in seen_ids:
                deduped_count += 1
                return
            seen_ids.add(stable_id)

            full_path = " / ".join([root_label] + path_labels)
            deps = _infer_dependencies(task_info, op, is_flaash, mode, enabled)
            note = _build_note(task_info, op, is_flaash, linked_task, enabled)

            actions.append(
                {
                    "id": stable_id,
                    "label": label_zh or nid or "未命名动作",
                    "en": label_en or nid or "Unnamed Action",
                    "path": full_path,
                    "task_name": linked_task,
                    "note": note,
                    "source": source_key,
                    "kind": "toolbox_action" if source_key == "toolbox" else "menu_action",
                    "mode": mode,
                    "enabled": enabled,
                    "operation": op,
                    "dependencies": deps,
                }
            )
            return

        for k, v in node.items():
            if isinstance(v, (list, dict)):
                walk(v, path_labels, path_ids)

    walk(raw, [], [])
    return actions, raw_count, deduped_count


def build_inventory() -> dict[str, Any]:
    """Build complete, deduplicated ENVI 5.6 + built-in feature inventory."""
    cat = catalog.build_catalog()
    chn, eng = catalog._load_langcats()
    tasks: list[dict[str, Any]] = cat["tasks"]
    task_index: dict[str, dict[str, Any]] = {t["name"]: t for t in tasks}

    actions: list[dict[str, Any]] = []
    source_stats: dict[str, dict[str, int]] = {}
    referenced_tasks: set[str] = set()

    # 1. Built-in algorithms
    for t in catalog.BUILTIN_TOOLS:
        tname = t["name"]
        referenced_tasks.add(tname)
        actions.append(
            {
                "id": f"builtin:{tname}",
                "label": t["display"],
                "en": t["en"],
                "path": " / ".join(t["folder_path"]),
                "task_name": tname,
                "note": "工作台内置离线算法，不依赖原版 ENVI 桌面界面或 taskengine.exe。",
                "source": "builtin",
                "kind": "builtin",
                "mode": "builtin",
                "enabled": True,
                "operation": "Builtin",
                "dependencies": _infer_dependencies(t, "Builtin", False, "builtin", True),
            }
        )
    source_stats["builtin"] = {"count": len(catalog.BUILTIN_TOOLS), "raw": len(catalog.BUILTIN_TOOLS), "deduped": 0}

    # 2. Toolbox + main UI menu + context menus
    for filename, source_key, root_label in UI_CONFIG_SPECS:
        src_actions, raw_cnt, dedup_cnt = _collect_ui_actions(
            filename, source_key, root_label, chn, eng, task_index
        )
        for a in src_actions:
            if a["task_name"]:
                referenced_tasks.add(a["task_name"])
        actions.extend(src_actions)
        source_stats[source_key] = {"count": len(src_actions), "raw": raw_cnt, "deduped": dedup_cnt}

    # 3. All .task templates not referenced by UI actions (or add full template catalog entries)
    custom_names = {p.stem for p in catalog.CUSTOM_CODE.rglob("*.task")} if catalog.CUSTOM_CODE.is_dir() else set()
    unreferenced_templates = 0
    template_entries = 0
    for t in tasks:
        if t["mode"] == "builtin":
            continue
        tname = t["name"]
        is_unreferenced = tname not in referenced_tasks
        if is_unreferenced:
            unreferenced_templates += 1
        is_custom = tname in custom_names
        src = "custom_template" if is_custom else "template"
        path_str = " / ".join(
            (["扩展模板(custom_code)"] if is_custom else ["标准任务模板"]) + [t["category"]]
        )
        note_prefix = "未挂接工具箱/菜单，直接来自本地 .task 模板。" if is_unreferenced else "来自本地 .task 模板（已在工具箱或菜单中挂接）。"
        base_note = _build_note(t, "ENVITask", "flaash" in tname.lower(), tname, bool(t["enabled"]))
        actions.append(
            {
                "id": f"task:{tname}",
                "label": t["display"],
                "en": t["en"],
                "path": path_str,
                "task_name": tname,
                "note": f"{note_prefix} {base_note}",
                "source": src,
                "kind": "custom_template" if is_custom else "envi_template",
                "mode": t["mode"],
                "enabled": bool(t["enabled"]),
                "operation": "ENVITask",
                "dependencies": _infer_dependencies(t, "ENVITask", "flaash" in tname.lower(), t["mode"], bool(t["enabled"])),
            }
        )
        template_entries += 1

    source_stats["templates_total"] = {
        "count": template_entries,
        "unreferenced": unreferenced_templates,
        "standard": cat["summary"]["template_tasks"],
        "custom": cat["summary"]["custom_tasks"],
    }

    linked = sum(1 for a in actions if a["task_name"] is not None)
    unlinked = len(actions) - linked
    enabled_cnt = sum(1 for a in actions if a["enabled"])

    summary = {
        "total": len(actions),
        "linked": linked,
        "unlinked": unlinked,
        "enabled": enabled_cnt,
        "desktop": len(actions) - enabled_cnt,
        "builtin": sum(1 for a in actions if a["source"] == "builtin"),
        "toolbox_actions": source_stats["toolbox"]["count"],
        "ui_menu_actions": source_stats["ui_menu"]["count"],
        "context_menu_actions": sum(
            source_stats[k]["count"]
            for k in ("ctx_datamgr", "ctx_layermgr", "ctx_mainwindow", "ctx_overview", "ctx_toolbox")
        ),
        "template_tasks": cat["summary"]["template_tasks"],
        "custom_tasks": cat["summary"]["custom_tasks"],
        "unreferenced_templates": unreferenced_templates,
        "deduped_ui_actions": sum(
            source_stats[k]["deduped"] for _, k, _ in UI_CONFIG_SPECS
        ),
    }

    return {
        "summary": summary,
        "sources": source_stats,
        "actions": actions,
    }


def main() -> int:
    data = build_inventory()
    OUTPUT_JSON.write_text(json.dumps(data, ensure_ascii=False, indent=2), encoding="utf-8")
    print(json.dumps(data["summary"], ensure_ascii=False, indent=2))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
