"""changelog 片段交付判定与内联摘要写入（自 declarations.py 拆出）。"""
from __future__ import annotations
from pathlib import Path
from typing import Any
from orchd.declare import normalize_path

# ── changelog 交付方式（AC4：--require-assembled 与片段互斥消解）────────────
# 写集含 changelog 面且 verify 要求 fragments=0 时摘要内嵌版本节，否则片段交付。
REQUIRE_ASSEMBLED_FLAG = "--require-assembled"
MODE_FRAGMENT = "fragment"
MODE_INLINE = "inline"

def _changelog_face_paths(spec: Any, write_set: Any) -> list[str]:
    """写集中命中 changelog 面的路径（``spec.path`` 精确或 ``spec.dir`` 前缀）。"""
    path_key = normalize_path(getattr(spec, "path", ""))
    dir_key = normalize_path(getattr(spec, "dir", "") or "")
    hits: list[str] = []
    for raw in write_set or []:
        key = normalize_path(raw)
        if key and (key == path_key
                    or (dir_key and (key == dir_key or key.startswith(dir_key + "/")))):
            hits.append(key)
    return hits

def changelog_delivery(
    task_def: Any,
    project_root: Path | None,
    *,
    verify_command: str | None = None,
) -> dict[str, Any]:
    """判定 changelog 摘要交付方式（AC4）。

    写集含 changelog 面 **且** verify 含 ``--require-assembled`` ⇒ ``inline``
    （版本节内嵌，``fragments=0`` 与落地在册才可同时满足）；否则 ``fragment``
    （既有语义：写片段、由 done 纳入本次提交）。
    """
    from orchd import surfaces as _surfaces

    task = task_def if isinstance(task_def, dict) else {}
    spec = None
    if project_root is not None:
        spec = _surfaces.load_surfaces(project_root).get("changelog")
    write_set = [str(item) for item in (task.get("files_to_edit") or [])]
    face_paths = _changelog_face_paths(spec, write_set) if spec is not None else []
    command = verify_command
    if command is None:
        command = str(task.get("verify_command") or "")
    require_assembled = REQUIRE_ASSEMBLED_FLAG in command
    inline = bool(require_assembled and face_paths)
    if inline:
        reason = (f"verify 含 {REQUIRE_ASSEMBLED_FLAG} 且写集含 changelog 面（"
                  + "、".join(face_paths) + "）⇒ 摘要行进版本节、不落片段文件")
    elif require_assembled:
        reason = (f"verify 含 {REQUIRE_ASSEMBLED_FLAG} 但写集未含 changelog 面"
                  " ⇒ 片段交付")
    else:
        reason = "verify 未要求汇编 ⇒ 片段交付（由 done 纳入本次提交）"
    return {
        "mode": MODE_INLINE if inline else MODE_FRAGMENT,
        "surface": "changelog" if spec is not None else "",
        "require_assembled": require_assembled,
        "changelog_face_paths": sorted(face_paths),
        "reason": reason,
    }

def insert_changelog_summary_inline(
    project_root: Path,
    task_id: str,
    category: str,
    summary: str,
    *,
    version: str | None = None,
    spec: Any = None,
) -> dict[str, Any]:
    """把摘要行写入版本节对应 section（**不**落地片段文件，AC4）。

    复用 ``orchd.surface_assembly`` 的定位/插入原语（锚区 / section / 空行收口），
    与 ``surfaces assemble`` 排版单一真源；写盘经 ``surfaces._atomic_write_text``
    （既有原子写入口，不新增裸写点）。幂等：该行已在文件中则不重复写。

    Returns:
        ``{"written", "path", "anchor", "section", "line", "fragments": 0, "reason"?}``。
    """
    from orchd import surfaces as _surfaces
    from orchd.surface_assembly import (
        _anchor_index,
        _find_section,
        _section_end,
        _trim_blank_before,
    )

    root = Path(project_root)
    if spec is None:
        spec = _surfaces.load_surfaces(root)["changelog"]
    line = _surfaces.render_line(spec, task_id, summary)
    _surfaces.validate_fragment(spec, task_id, line)
    path = root / spec.path
    try:
        text = path.read_text(encoding=_surfaces.FRAGMENT_ENCODING)
    except (OSError, UnicodeDecodeError):
        return {"written": False, "path": spec.path,
                "reason": "changelog_unreadable", "fragments": 0}
    anchor = (f"## [{version}]" if version
              else str(getattr(spec, "anchor", "") or ""))
    lines = text.replace("\r\n", "\n").split("\n")
    anchor_index = _anchor_index(lines, anchor)
    if anchor_index is None:
        return {"written": False, "path": spec.path, "anchor": anchor,
                "reason": "anchor_missing", "fragments": 0}
    if line.strip() in {item.strip() for item in lines}:
        return {"written": False, "path": spec.path, "anchor": anchor,
                "line": line, "reason": "already_present", "fragments": 0}
    header = str((getattr(spec, "sections", {}) or {}).get(category) or "")
    if not header:
        return {"written": False, "path": spec.path, "anchor": anchor,
                "reason": "section_unmapped", "category": category, "fragments": 0}
    region_end = len(lines)
    for index in range(anchor_index + 1, len(lines)):
        stripped = lines[index].strip()
        if stripped.startswith("## ") and not stripped.startswith("### "):
            region_end = index
            break
    section_index = _find_section(lines, anchor_index, region_end, header)
    if section_index is not None:
        position = _trim_blank_before(
            lines, _section_end(lines, section_index, region_end), section_index
        )
        payload = [line]
    else:
        position = _trim_blank_before(lines, region_end, anchor_index)
        payload = ["", header.strip(), line]
    lines[position:position] = payload
    _surfaces._atomic_write_text(path, "\n".join(lines))
    return {"written": True, "path": spec.path, "anchor": anchor,
            "section": header.strip(), "line": line, "fragments": 0}
