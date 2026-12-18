from __future__ import annotations
_DEFAULT_ENTRY_TEMPLATE = "- {task_id}：{summary}"
from collections.abc import Iterable, Mapping
from typing import Any
from dataclasses import dataclass, field

@dataclass(frozen=True)
class SurfaceSpec:
    """一个落地面的注册表规约（不可变）。
    Attributes:
        name: 面名（注册表键）。
        mode: ``fragments`` / ``generated`` / ``serial``。
        path: 主文件仓库相对 POSIX 路径。
        dir: 片段目录（仅 ``fragments`` 模式；不得与 ``path`` 相同或互相包含）。
        filename: 片段文件模板，必须含 ``{task_id}`` 与 ``{category}``。
        categories: 片段分类白名单（``fragments`` 模式必填）。
        entry: 片段行模板，必须含 ``{task_id}`` 与 ``{summary}``。
        anchor: 装配锚（主文件内插入位置，S2a 使用）。
        sections: 分类 → section 标题映射（S2a 使用）。
        generator: 生成器的逻辑 id（``generated`` 模式必填，由引擎映射到内置命令）。
        required: 面是否强制存在（False 表示宿主可缺省）。
        delta_dir: 增量目录（仓库相对；任务分支只写 ``<delta_dir>/<task_id>.json``，
            merge 点由生成器吸收后删除）。
        materialize: 物化入口 ``<generator>:<action>``（如 ``file_census:write``），
            声明该面的增量如何并入主文件。
        companions: 引擎物化时与主产物同事务刷新的伴随产物（项目内相对路径；
            merge 点与主产物同 commit 提交，E020 受管写集一并放行）。
    """
    name: str
    mode: str
    path: str
    dir: str | None = None
    filename: str = "{task_id}.{category}.md"
    categories: tuple[str, ...] = ()
    entry: str = _DEFAULT_ENTRY_TEMPLATE
    anchor: str | None = None
    sections: Mapping[str, str] = field(default_factory=dict)
    generator: str | None = None
    required: bool = True
    delta_dir: str | None = None
    materialize: str | None = None
    companions: tuple[str, ...] = ()

@dataclass(frozen=True)
class Fragment:
    """一个已通过校验的片段文件。"""
    task_id: str
    category: str
    rel_path: str
    line: str
    text: str

@dataclass(frozen=True)
class FragmentScan:
    """片段目录扫描结果（``invalid`` 为文件名可识别但内容非法的相对路径）。"""
    surface: str
    dir_rel: str
    fragments: Mapping[str, Fragment] = field(default_factory=dict)
    invalid: tuple[str, ...] = ()

@dataclass(frozen=True)
class SurfaceScan:
    """单面扫描结果（读主文件 + 扫片段；``degradation`` 非空表示降级留痕）。"""
    name: str
    mode: str
    path: str
    text: str = ""
    fragments: Mapping[str, Fragment] = field(default_factory=dict)
    fragment_ids: tuple[str, ...] = ()
    unassembled: tuple[str, ...] = ()
    rows: int = 0
    degradation: str | None = None
    detail: str = ""
    invalid: tuple[str, ...] = ()
    missing: tuple[str, ...] = ()
    degraded: bool = False

@dataclass(frozen=True)
class SurfaceEntry:
    """done 期一条待写片段（已校验：面/任务/分类/摘要/路径/行）。"""
    surface: str
    task_id: str
    category: str
    summary: str
    rel_path: str
    line: str

def _wrap(name):
    def call(*a, **k):
        from orchd import surfaces as _m
        return getattr(_m, name)(*a, **k)
    return call

_error = _wrap("_error")
generator_command = _wrap("generator_command")

SURFACE_REFRESH_FIELD = "surface_refresh"

#: 刷新声明条目允许键（未知键 fail-closed）。
_REFRESH_KEYS = frozenset({"surface", "path", "generator", "reason"})

#: 刷新理由最大字符数（单行，进 AMEND 审计）。
_MAX_REFRESH_REASON_CHARS = 200


def _normalize_refresh_path(raw: Any) -> str:
    r"""刷新路径归一化（``\``→``/``、去 ``./``、折叠、casefold）。"""
    import posixpath

    text = str(raw).strip().replace("\\", "/")
    while text.startswith("./"):
        text = text[2:]
    if not text:
        return ""
    return posixpath.normpath(text).strip("/").casefold()


def _refresh_reason(reason: Any) -> str:
    """刷新理由：去空白后非空、单行、长度上限内。"""
    if not isinstance(reason, str) or not reason.strip():
        raise _error(
            "刷新声明缺少非空 reason（--reason \"<为何需要刷新>\"）",
            rule="surface_refresh",
        )
    text = reason.strip()
    if "\n" in text or "\r" in text:
        raise _error(
            "刷新声明的 reason 必须是单行文本（✓ 一句说明为何刷新）",
            rule="surface_refresh",
        )
    if len(text) > _MAX_REFRESH_REASON_CHARS:
        raise _error(
            f"刷新声明的 reason 超长（{len(text)} > {_MAX_REFRESH_REASON_CHARS} 字符）",
            rule="surface_refresh",
        )
    return text


def build_refresh_entry(
    specs: Mapping[str, SurfaceSpec],
    surface_name: Any,
    reason: Any,
    *,
    declared_paths: Iterable[str] = (),
) -> dict[str, str]:
    """构造一条 generated 面刷新声明（注册表解析 path/generator）。

    Raises:
        OrchdError: E007 —— 面不存在 / 非 generated / 生成器未登记 / reason 非法
            / 路径与 files_to_edit ∪ exempt_files 重复。
    """
    name = surface_name.strip() if isinstance(surface_name, str) else ""
    if not name:
        raise _error("刷新声明缺少 surface 名", rule="surface_refresh")
    spec = specs.get(name)
    if spec is None:
        raise _error(
            f"刷新声明引用了未注册的共享面 '{name}'"
            f"（可用面：{', '.join(sorted(specs)) or '无'}）",
            surface=name,
            rule="surface_refresh",
        )
    if spec.mode != "generated":
        raise _error(
            f"共享面 '{spec.name}' 为 {spec.mode} 面，只有 generated 面支持受控刷新",
            surface=spec.name,
            mode=spec.mode,
            rule="surface_refresh",
        )
    if not generator_command(spec.generator):
        raise _error(
            f"共享面 '{spec.name}' 的生成器 '{spec.generator}' 未在引擎登记，"
            "无法刷新",
            surface=spec.name,
            generator=spec.generator,
            rule="surface_refresh",
        )
    key = _normalize_refresh_path(spec.path)
    for raw in declared_paths:
        if key and key == _normalize_refresh_path(raw):
            raise _error(
                f"刷新路径 '{spec.path}' 不得同时出现在 files_to_edit/exempt_files"
                "（generated 面不进入任务写集，刷新走 surface_refresh 声明）",
                surface=spec.name,
                path=spec.path,
                rule="surface_refresh",
            )
    return {
        "surface": spec.name,
        "path": spec.path,
        "generator": str(spec.generator or ""),
        "reason": _refresh_reason(reason),
    }


def normalize_refresh_entries(
    specs: Mapping[str, SurfaceSpec],
    entries: Any,
    *,
    declared_paths: Iterable[str] = (),
) -> list[dict[str, str]]:
    """校验并归一化 ``surface_refresh`` 数组（amend/register 共用同一套判定）。

    ``entries`` 为 None/空 → ``[]``；非列表 / 非对象条目 / 未知键 / 重复面 /
    声明内 path|generator 与注册表不一致一律 E007。
    """
    if entries is None:
        return []
    if not isinstance(entries, (list, tuple)):
        raise _error(
            "surface_refresh 必须是数组",
            value_type=type(entries).__name__,
            rule="surface_refresh",
        )
    out: list[dict[str, str]] = []
    seen: set[str] = set()
    declared = list(declared_paths)
    for index, raw in enumerate(entries):
        if not isinstance(raw, Mapping):
            raise _error(
                f"surface_refresh[{index}] 必须是对象",
                index=index,
                rule="surface_refresh",
            )
        unknown = sorted(set(raw) - _REFRESH_KEYS)
        if unknown:
            raise _error(
                f"surface_refresh[{index}] 含未知键 {unknown}",
                index=index,
                keys=unknown,
                rule="surface_refresh",
            )
        entry = build_refresh_entry(
            specs, raw.get("surface"), raw.get("reason"),
            declared_paths=declared,
        )
        for key in ("path", "generator"):
            if key in raw and raw[key] not in (None, ""):
                if str(raw[key]) != entry[key]:
                    raise _error(
                        f"surface_refresh[{index}].{key} 与共享面注册表不一致"
                        f"（注册表：{entry[key]!r}，声明：{raw[key]!r}）",
                        index=index,
                        field=key,
                        rule="surface_refresh",
                    )
        if entry["surface"] in seen:
            raise _error(
                f"surface_refresh 重复声明同一面 '{entry['surface']}'",
                surface=entry["surface"],
                rule="surface_refresh",
            )
        seen.add(entry["surface"])
        out.append(entry)
    return out


def refresh_rel_paths(task: Any) -> list[str]:
    """任务 ``surface_refresh`` 声明的路径（仅取 path；校验在 amend 期完成）。"""
    entries = (task or {}).get(SURFACE_REFRESH_FIELD) or ()
    out: list[str] = []
    for item in entries:
        if isinstance(item, Mapping):
            path = item.get("path")
            if isinstance(path, str) and path.strip():
                out.append(path.strip())
    return out
