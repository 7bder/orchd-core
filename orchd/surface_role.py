"""落地面角色默认值：宿主 opt-in 面判定（独立小模块，避免注册表模块继续膨胀）。

引擎仓（自托管）需要 file_census/deps/dependency_graph；宿主默认不启用，
仅当 ``.orchd/shared/surfaces.json`` 显式声明该面时才生效。
"""

from __future__ import annotations

from pathlib import Path

#: 仅按仓角色/宿主显式声明启用的面：宿主（非引擎仓）默认关闭，引擎仓恒开。
OPT_IN_FACES: frozenset[str] = frozenset({"file_census", "deps", "dependency_graph"})


def enabled_faces(project_root: Path | str) -> frozenset[str]:
    """按仓角色取**生效面**集合（宿主默认面 ≠ 引擎默认面）。"""
    from orchd.repo_role import is_engine_repo
    from orchd.surfaces import SURFACE_CONFIG_REL, _host_surfaces, load_surfaces

    root = Path(project_root)
    specs = load_surfaces(root)
    if is_engine_repo(root):
        return frozenset(specs)
    declared = frozenset(_host_surfaces(root, SURFACE_CONFIG_REL))
    return frozenset(
        name for name in specs if name not in OPT_IN_FACES or name in declared
    )


def enabled_specs(project_root: Path | str) -> dict:
    """注册表中当前生效的面（供 merge 物化按角色过滤）。"""
    from orchd.surfaces import load_surfaces

    enabled = enabled_faces(project_root)
    return {
        name: spec for name, spec in load_surfaces(project_root).items()
        if name in enabled
    }


def docsgen_enabled(face_id: str, project_root: Path | str) -> bool:
    """docsgen 条目 id（连字符）→ 面名（下划线）后按角色判定是否启用。"""
    face = str(face_id).replace("-", "_")
    return face not in OPT_IN_FACES or face in enabled_faces(project_root)
