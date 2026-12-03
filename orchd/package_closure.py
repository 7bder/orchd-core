"""L5 分发层：静态闭包推导 / 三档能力判定 / 宿主等价门禁（task-closure-host-parity）。

设计真源 ``design/agent-efficiency-redesign-20261110.md`` §4.2–§4.7、I5、I6、H1–H6。
1. **闭包（I5/H2）**：静态入口注册表 → AST import 图 + 路径常量 + 规则索引 +
   ``.md`` 引用；**绝不 import 被分析模块**（§4.2 硬约束）。
2. **三档（H3）**：闭包路径按 ``package-plan.json::tiers`` 分档；host-optional 缺失必须
   显式 ``skipped`` + ``hint``。
3. **host-parity-first（I6/H4–H6）**：:func:`host_parity_gaps` 供 done 链调用，新增能力
   未进闭包或缺五维等价用例即阻断（码 :data:`FAILURE_CODE` = ``E-PKG-CLOSURE``）。
单一真源：planned 的**数据**只来自 ``.orchd/shared/package-plan.json``（H1 四清单合一）；
``release/install.py::_planned_relpaths`` 与本模块 :func:`planned_relpaths` 是同口径的两份
实现（安装器不能依赖引擎包、引擎不能依赖 engine-only 的 ``release/``），等价性由
``tests/contract/test_host_parity.py`` 逐路径锁定；``.md`` 引用提取以本模块为唯一实现，
``release/install.py`` 只保留基于它的闭包判定循环。:data:`CLOSURE_ALLOWLIST` 与
:data:`HOST_PARITY_WHITELIST` 计数上限只降不升（棘轮）。
"""

from __future__ import annotations

import ast
import json
import re
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Iterable, Mapping, Sequence

from orchd import docs_manifest
from orchd.errors import OrchdError
from orchd.pysource import parse_source, record_degraded
from orchd.facts import code_digest as _code_digest
from orchd.features.manifest import FEATURES, FEATURE_MANIFEST_VERSION

__all__ = ("ALLOWLIST_BASELINE", "CLOSURE_ALLOWLIST", "CONTRACT_VERSION", "Entry",
           "FAILURE_CODE", "FEATURE_RUNTIME_PROVIDED", "HOST_PARITY_CAPABILITIES",
           "HOST_PARITY_WHITELIST", "PARITY_DIMENSIONS", "PARITY_TEST_RELPATH",
           "PARITY_WHITELIST_BASELINE", "TIERS",
           "closure_baseline_relpaths", "closure_check", "closure_gaps",
           "derive", "entries", "extract_md_references", "feature_dimension_gaps",
           "host_parity_gaps",
           "planned_relpaths", "read_package_plan", "strip_code_fences")

CONTRACT_VERSION = "C-CLOSURE@1"
FAILURE_CODE = "E-PKG-CLOSURE"
TIERS = ("host-required", "host-optional", "engine-only")
HOST_TIERS = frozenset({"host-required", "host-optional"})
PACKAGE_PLAN_RELPATH = Path(".orchd") / "shared" / "package-plan.json"
PACKAGE_PLAN_RELEASE_FILENAME = "package-plan.json"
PARITY_TEST_RELPATH = "tests/contract/test_host_parity.py"
PARITY_DIMENSIONS = ("command_availability", "structured_output", "failure_semantics",
                     "upgrade_idempotency", "docs_validation")

CLOSURE_ALLOWLIST: dict[str, str] = {
    ".orchd/shared/package-plan.json": (
        "planned 真源本身：由安装器分发与引擎读取，但不对应任何代码引用点，"
        "静态推导必然不可达（数据真源而非能力）"
    ),
}
ALLOWLIST_BASELINE = 1
HOST_PARITY_WHITELIST: tuple[tuple[str, str, str, str], ...] = (
    ("structured_output", "mode", "*", "安装形态不同，JSON 中 mode 取值天然不同"),
    ("structured_output", "root", "*", "开发仓根与临时宿主根是不同绝对路径"),
    ("failure_semantics", "detail_paths", "*", "错误 details 的绝对路径随运行根变化"),
    ("docs_validation", "skipped", "engine", "引擎仓额外校验 drift/generated，宿主无对应输入"),
    ("docs_validation", "skipped", "host", "宿主无 scripts/ 与 design/，引擎侧校验项显式 skipped"),
    ("upgrade_idempotency", "generated_at", "*", "安装清单时间戳每次重写，不参与等价比较"),
)
PARITY_WHITELIST_BASELINE = 6

_INDEX_NAMES = frozenset({"GUARD_NAMES"})
_PATH_LITERAL_RE = re.compile(
    r"^(?:[A-Za-z0-9._/-]+\.(?:md|py|json|toml|in|txt|ya?ml|sh|cfg|ini|lock))$"
)
_MODULE_LITERAL_RE = re.compile(r"^orchd(?:\.[A-Za-z_][A-Za-z0-9_]*)+$")
_SKIP_DIRS = frozenset({".git", ".orchd-runtime", "__pycache__", ".mypy_cache", ".pytest_cache",
                        "node_modules", ".venv", "venv", "dist", "build"})
_SEP = chr(92)
_LITERAL_NAMESPACE_PREFIXES = ("orchd/", "rules/", "templates/", "schema/", "docs/")
_TIER_SCOPE_PREFIXES = _LITERAL_NAMESPACE_PREFIXES + ("skill-",)
_TIER_SCOPE_NAMES = frozenset({"SKILL.md", "IDEAS.md", "README.md", "__main__.py", "VERSION"})


@dataclass(frozen=True)
class Entry:

    kind: str
    name: str
    root: str


def resource_root(root: Path | str) -> Path:
    """分发资源根：引擎仓 = 仓库根；宿主 = ``<host>/.orchd``（与安装器同判据）。

    container 布局宿主（task-host-inheritance-closeout）：``init`` 后主工作树位于
    ``<host>/main``，引擎与分发资源在**父级** ``<host>/.orchd``——从主工作树调用
    CLI 时须向上找回该载体，否则 plan 读空、闭包基线失真。
    """
    base = Path(root)
    if (base / "orchd").is_dir():
        return base
    nested = base / ".orchd"
    if (nested / "orchd").is_dir():
        return nested
    parent_orchd = base.parent / ".orchd"
    return parent_orchd if (parent_orchd / "orchd").is_dir() else base


def read_package_plan(root: Path | str) -> dict:
    base = resource_root(root)
    for candidate in (base / PACKAGE_PLAN_RELPATH, base / "shared" / PACKAGE_PLAN_RELEASE_FILENAME,
                      base / PACKAGE_PLAN_RELEASE_FILENAME):
        if candidate.is_file():
            try:
                data = json.loads(candidate.read_text(encoding="utf-8"))
            except (OSError, ValueError):
                return {}
            return data if isinstance(data, dict) else {}
    return {}


def _plan_entries(plan: Mapping, key: str) -> list[tuple[str, str]]:
    return [(str(e.get("src")), str(e.get("dst"))) for e in plan.get(key) or []]


#: 运行时资源（与 ``release/install.py::RUNTIME_FILES`` 同口径，见该常量注释）。
_RUNTIME_FILES: tuple[tuple[str, str], ...] = (
    ("scripts/file_census.py", "scripts/file_census.py"),
)


def _plan_names(plan: Mapping, key: str) -> list[str]:
    return [str(name) for name in plan.get(key) or []]


def _resolve_resource(root: Path, src_name: str) -> Path:
    """资源源三形态解析（主项目 ``.orchd/rules`` / orchd-core ``skill/rules`` / 扁平）。"""
    path = root / src_name
    if src_name == "skill/rules" and not path.is_dir():
        path = root / ".orchd" / "rules"
        if not path.is_dir():
            path = root / "rules"
    return path


def _collect(rels: list[str], src: Path, prefix: str) -> None:
    if not src.is_dir():
        return
    rels.extend(f"{prefix}/{path.relative_to(src).as_posix()}"
                for path in src.rglob("*")
                if path.is_file() and "__pycache__" not in path.parts)


def planned_relpaths(root: Path | str, plan: Mapping | None = None) -> list[str]:
    """安装器写入 ``.orchd/`` 的相对路径全集（与 ``install._planned_relpaths`` 同口径）."""
    base = resource_root(root)
    plan = read_package_plan(base) if plan is None else plan
    rels: list[str] = []
    _collect(rels, base / "orchd", "orchd")
    for src_name, dst_name in _plan_entries(plan, "resource_dirs"):
        _collect(rels, _resolve_resource(base, src_name), dst_name)
    rels.extend(dst for _src, dst in _plan_entries(plan, "resource_files"))
    # 运行时资源（非宿主继承文档）：与 release/install.py::RUNTIME_FILES 同口径，
    # 安装器刻意独立分发不反向 import 引擎，逐路径等价性由 test_host_parity 锁定。
    rels.extend(dst for _src, dst in _RUNTIME_FILES)
    rels.extend(f"docs/_generated/{name}" for name in _plan_names(plan, "generated_doc_files"))
    rels.extend(_plan_names(plan, "packaging_files"))
    rels.extend(_plan_names(plan, "skill_files"))
    rels.extend(["SKILL.md", "__main__.py", "VERSION", "shared/package-plan.json"])
    return sorted(set(rels))


def closure_baseline_relpaths(root: Path | str, plan: Mapping | None = None) -> list[str]:
    base = resource_root(root)
    plan = read_package_plan(base) if plan is None else plan
    return sorted(set(planned_relpaths(base, plan)) | set(_plan_names(plan, "workspace_docs")))


_MD_LINK_RE = re.compile(r"(?<!!)\[[^\]]*\]\(\s*([^)\s]+?)\s*\)")
_MD_BARE_RE = re.compile(r"(?<![\w/])([A-Za-z0-9._-]+(?:/[A-Za-z0-9._-]+)*\.md)\b")
_MD_FENCE_RE = re.compile(r"^\s*(`{3,}|~{3,})")
_MD_EXTERNAL_PREFIXES = ("http://", "https://", "mailto:", "//", "#")


def strip_code_fences(text: str) -> str:
    """去掉代码围栏内区段（§4.2 排除项：围栏里的示例路径不计引用）。"""
    kept: list[str] = []
    fence: str | None = None
    for line in text.splitlines():
        match = _MD_FENCE_RE.match(line)
        if match:
            marker = match.group(1)[0]
            if fence is None:
                fence = marker
            elif fence == marker:
                fence = None
            continue
        if fence is None:
            kept.append(line)
    return "\n".join(kept)


def extract_md_references(text: str) -> list[tuple[str, str]]:
    """按 §4.2 提取 ``.md`` 引用：``[(形态, 原始引用)]``，形态 ∈ {``link``, ``bare``}。"""
    body = strip_code_fences(text)
    refs = [("link", m.group(1)) for m in _MD_LINK_RE.finditer(body)]
    bare_body = re.sub(r"!?\[[^\]]*\]\([^)]*\)", " ", body)
    bare_body = re.sub(r"(?:https?|ftp)://\S+", " ", bare_body)
    refs += [("bare", m.group(1)) for m in _MD_BARE_RE.finditer(bare_body)]
    return [(form, ref) for form, ref in refs if not ref.startswith(_MD_EXTERNAL_PREFIXES)]


def _tree_files(root: Path) -> set[str]:
    return {path.relative_to(root).as_posix() for path in root.rglob("*")
            if path.is_file() and not _SKIP_DIRS.intersection(path.relative_to(root).parts)}


def _parse_source(path: Path) -> ast.AST | None:
    try:
        return parse_source(path)
    except OrchdError as exc:
        record_degraded(exc)
        return None


def _module_files(files: set[str], module: str) -> set[str]:
    dotted = module.replace(".", "/")
    segments = dotted.split("/")
    hits = {cand for cand in (f"{dotted}.py", f"{dotted}/__init__.py") if cand in files}
    for i in range(1, len(segments)):
        init = "/".join(segments[:i]) + "/__init__.py"
        if init in files:
            hits.add(init)
    return hits


def _module_refs(tree: ast.AST, rel: str) -> list[str]:
    package = list(Path(rel).with_suffix("").parts[:-1])
    refs: list[str] = []
    for node in ast.walk(tree):
        if isinstance(node, ast.Import):
            refs.extend(alias.name for alias in node.names)
        elif isinstance(node, ast.ImportFrom):
            base = package[: len(package) - node.level + 1] if node.level else []
            target = ".".join(base + ([node.module] if node.module else []))
            refs.extend([target] + [f"{target}.{alias.name}" for alias in node.names])
    return refs


def _literal_targets(tree: ast.AST, files: set[str],
                     basenames: Mapping[str, tuple[str, ...]]) -> set[str]:
    hits: set[str] = set()
    for node in ast.walk(tree):
        if not isinstance(node, ast.Constant) or not isinstance(node.value, str):
            continue
        value = node.value.strip()
        if not value:
            continue
        if _PATH_LITERAL_RE.match(value):
            for candidate in (value, f"orchd/{value}"):
                if candidate in files:
                    hits.add(candidate)
            if "/" not in value:
                hits.update(rel for rel in basenames.get(value, ())
                            if rel.startswith(_LITERAL_NAMESPACE_PREFIXES))
        elif _MODULE_LITERAL_RE.match(value):
            hits.update(_module_files(files, value))
    return hits


def _index_targets(tree: ast.AST, files: set[str]) -> set[str]:
    hits: set[str] = set()
    for node in ast.walk(tree):
        targets = getattr(node, "targets", None) or [getattr(node, "target", None)]
        names = {t.id for t in targets if isinstance(t, ast.Name)}
        value = getattr(node, "value", None)
        if not names & _INDEX_NAMES or not isinstance(value, (ast.Tuple, ast.List)):
            continue
        for element in value.elts:
            if isinstance(element, ast.Constant) and isinstance(element.value, str):
                token = element.value.strip()
                for cand in (f"orchd/guards/{token}.py", f"orchd/{token}.py",
                             f"orchd/{token.replace('.', '/')}.py"):
                    if cand in files:
                        hits.add(cand)
    return hits


class _Deriver:

    def __init__(self, root: Path, files: set[str]) -> None:
        self.root = root
        self.files = files
        index: dict[str, list[str]] = {}
        for rel in sorted(files):
            index.setdefault(rel.rsplit("/", 1)[-1], []).append(rel)
        self.basenames = {name: tuple(paths) for name, paths in index.items()}
        self._edges: dict[str, set[str]] = {}

    def successors(self, rel: str) -> set[str]:
        if rel in self._edges:
            return self._edges[rel]
        out: set[str] = set()
        path = self.root / rel
        if rel.endswith(".py"):
            tree = _parse_source(path)
            if tree is not None:
                for module in _module_refs(tree, rel):
                    out |= _module_files(self.files, module)
                out |= _literal_targets(tree, self.files, self.basenames)
                out |= _index_targets(tree, self.files)
        elif rel.endswith(".md"):
            for _form, ref in extract_md_references(
                    path.read_text(encoding="utf-8", errors="replace")):
                try:
                    resolved = (path.parent / ref.split("#", 1)[0]).resolve()
                    target_rel = resolved.relative_to(self.root).as_posix()
                except (ValueError, OSError):
                    continue
                if target_rel in self.files:
                    out.add(target_rel)
        self._edges[rel] = out
        return out

    def closure(self, seeds: Iterable[str]) -> set[str]:
        seen: set[str] = set()
        queue = list(seeds)
        while queue:
            rel = queue.pop()
            if rel in seen or rel not in self.files:
                continue
            seen.add(rel)
            queue.extend(self.successors(rel))
        return seen


def _command_modules(root: Path) -> dict[str, str]:
    mapping: dict[str, str] = {}
    for path in sorted((root / "orchd" / "cli" / "commands").glob("*.py")):
        tree = _parse_source(path)
        if tree is None:
            continue
        for node in ast.walk(tree):
            func = getattr(node, "func", None)
            args = getattr(node, "args", None) or []
            if isinstance(node, ast.Call) and isinstance(func, ast.Attribute) \
                    and func.attr == "add_parser" and args \
                    and isinstance(args[0], ast.Constant) and isinstance(args[0].value, str):
                mapping.setdefault(args[0].value, path.relative_to(root).as_posix())
    return mapping


def entries(root: Path | str) -> list[Entry]:
    base = Path(root)
    files = _tree_files(base)
    registered = [Entry("launcher", name, name) for name in sorted(files)
                  if name == "__main__.py" or name.endswith("/__main__.py")]
    registered += [Entry("guidance", name, name) for name in ("SKILL.md", "rules/README.md")
                   if name in files]
    registered.extend(Entry("cli", f"cli:{command}", module)
                      for command, module in sorted(_command_modules(base).items()))
    registered.extend(Entry("generated", f"generated:{artifact.id}", artifact.artifact)
                      for artifact in docs_manifest.DOC_ARTIFACTS
                      if artifact.kind == "file" and artifact.artifact in files)
    return registered


def _tier(rel: str, plan: Mapping) -> str | None:
    """路径三档（复用 docs_manifest 唯一分档实现，避免第二份匹配规则）。"""
    return docs_manifest.tier_for_path(rel, plan)  # type: ignore[arg-type]





def derive(root: Path | str, plan: Mapping | None = None) -> dict:
    base = resource_root(root)
    plan = read_package_plan(base) if plan is None else plan
    files = _tree_files(base)
    deriver = _Deriver(base, files)
    baseline = set(closure_baseline_relpaths(base, plan))
    source: dict[str, str] = {}
    closure: set[str] = set()
    registry = entries(base)
    for entry in registry:
        found = {_canonical(rel, baseline) for rel in deriver.closure([entry.root])}
        closure |= found
        for rel in found:
            source.setdefault(rel, entry.name)
    tiers = {tier: 0 for tier in TIERS}
    untiered: list[str] = []
    for rel in closure:
        tier = _tier(rel, plan)
        if tier in tiers:
            tiers[tier] += 1
        else:
            untiered.append(rel)
    return {"entries": len(registry), "closure": sorted(closure),
            "closure_count": len(closure), "tiers": tiers, "untiered": sorted(untiered),
            "source": source}


_GAP_ORDER = {"unplanned": 0, "untiered": 1, "stale-planned": 2,
             "unregistered-block": 3}
_GENERATED_BLOCK_PREFIX = "<!-- BEGIN GENERATED:"


def _canonical(rel: str, baseline: set[str]) -> str:
    """源路径 → 分发路径归一：``.orchd/x`` 在计划内时按 ``x`` 计入闭包（宿主落点口径）。"""
    stripped = rel.removeprefix(".orchd/")
    return stripped if stripped != rel and stripped in baseline else rel


def _in_tier_scope(rel: str) -> bool:
    return rel in _TIER_SCOPE_NAMES or rel.startswith(_TIER_SCOPE_PREFIXES)


def closure_gaps(root: Path | str, plan: Mapping | None = None,
                 derived: Mapping | None = None) -> list[dict]:
    """三类缺口（§4.4）：``unplanned`` / ``untiered`` / ``stale-planned``。

    - ``unplanned``：闭包内 host-* 档路径不在 planned 基线（宿主会缺文件）；
    - ``untiered``：闭包内路径未在 ``package-plan.json::tiers`` 分档；
    - ``stale-planned``：planned 内**代码面**（``orchd/**``）无任何入口可达（死登记）；
      数据面（schema/templates/rules/docs）由计划显式登记即成立，不以引用可达性判死。
    """
    base = resource_root(root)
    plan = read_package_plan(base) if plan is None else plan
    derived = derive(base, plan) if derived is None else derived
    baseline = set(closure_baseline_relpaths(base, plan))
    source = derived["source"]
    gaps: list[dict] = []
    for rel in derived["closure"]:
        tier = _tier(rel, plan)
        if tier is None and _in_tier_scope(rel):
            gaps.append({"kind": "untiered", "path": rel, "entry": source.get(rel),
                         "code": FAILURE_CODE, "fix": "在 package-plan.json::tiers 登记该路径"})
        elif tier == "host-required" and rel not in baseline:
            gaps.append({"kind": "unplanned", "path": rel, "entry": source.get(rel),
                         "code": FAILURE_CODE, "fix": f"orchd package plan --add {rel}"})
    for rel in planned_relpaths(base, plan):
        if rel.startswith("orchd/") and rel not in derived["closure"] \
                and rel not in CLOSURE_ALLOWLIST:
            gaps.append({"kind": "stale-planned", "path": rel, "code": FAILURE_CODE,
                         "fix": f"从 package-plan.json 移除 {rel}（或补齐入口推导）"})
    registered_blocks = {artifact.artifact for artifact in docs_manifest.DOC_ARTIFACTS
                         if artifact.kind == "block"}
    rules_dir = base / ".orchd" / "rules"
    if not rules_dir.is_dir():
        rules_dir = base / "rules"
    for path in sorted(rules_dir.glob("*.md")) if rules_dir.is_dir() else ():
        rel = path.relative_to(base).as_posix()
        try:
            text = path.read_text(encoding="utf-8")
        except OSError:
            continue
        # 宿主布局归一（task-host-inheritance-closeout）：宿主 rules/ 无 .orchd/ 前缀，
        # 而注册表产物路径为引擎仓形态（.orchd/rules/X.md）——两形态视为同一登记。
        registered_here = rel in registered_blocks or (
            not rel.startswith(".orchd/") and f".orchd/{rel}" in registered_blocks)
        if _GENERATED_BLOCK_PREFIX in text and not registered_here:
            gaps.append({"kind": "unregistered-block", "path": rel, "code": FAILURE_CODE,
                         "fix": f"在 docs_manifest.DOC_ARTIFACTS 登记 {rel} 的宿主产物"})
    return sorted(gaps, key=lambda gap: (_GAP_ORDER[str(gap["kind"])], str(gap["path"])))


_UNPLANNED_HINT = "闭包可达但未登记分发（host-optional 降级：引用方须容忍缺失）"

#: 特性产物中由宿主运行时供给的路径（不要求随包 planned）。与 release/install.py
#: 的同名常量同口径（安装器为独立分发形态各持一份实现），等价性由
#: ``tests/contract/test_installer_manifest.py`` 逐路径锁定。
FEATURE_RUNTIME_PROVIDED: tuple[str, ...] = (
    "shared/guards.json",
    "shared/deps.json",
    "proposals/",
)


def feature_dimension_gaps(root: Path | str, plan: Mapping | None = None,
                           baseline: Iterable[str] | None = None) -> list[dict]:
    """特性维度缺口（task-installer-manifest-driven AC2）。

    特性清单（:data:`orchd.features.manifest.FEATURES`）声明的每个**随包**宿主产物
    必须能被分发基线（``closure_baseline_relpaths`` = planned ∪ 工作区文档）覆盖：
    文件精确命中、目录以路径前缀命中；:data:`FEATURE_RUNTIME_PROVIDED` 里的运行时
    供给产物（``guards init`` / ``deps init`` / draft compile 按需生成）豁免。
    缺口 = 安装器会报 missing 的产物 ⇒ ``closure_check`` 的 ``ok`` 因此变假。

    Returns:
        缺口列表（``feature_artifact_unplanned``，含 feature id / 期望路径 / 行为档）。
    """
    base = resource_root(root)
    plan = read_package_plan(base) if plan is None else plan
    baseline_set = set(baseline) if baseline is not None \
        else set(closure_baseline_relpaths(base, plan))
    runtime_exact = {item.rstrip("/") for item in FEATURE_RUNTIME_PROVIDED}
    gaps: list[dict] = []
    for feature in FEATURES:
        for artifact in feature.host_artifacts:
            key = str(artifact).strip().replace("\\", "/")
            if not key or key.rstrip("/") in runtime_exact:
                continue
            if key.endswith("/"):
                prefix = key.rstrip("/")
                covered = any(rel == prefix or rel.startswith(prefix + "/")
                              for rel in baseline_set)
            else:
                covered = key in baseline_set
            if not covered:
                gaps.append({
                    "kind": "feature_artifact_unplanned",
                    "feature": feature.id,
                    "path": key,
                    "behavior": feature.host_behavior,
                    "code": FAILURE_CODE,
                    "fix": (f"把 {key} 纳入 package-plan.json 分发计划，或改由宿主"
                            "运行时供给并在特性声明中去掉该静态产物"),
                })
    return gaps


def closure_check(root: Path | str, plan: Mapping | None = None) -> dict:
    base = resource_root(root)
    plan = read_package_plan(base) if plan is None else plan
    derived = derive(base, plan)
    gaps = closure_gaps(base, plan, derived)
    baseline = set(closure_baseline_relpaths(base, plan))
    feature_gaps = feature_dimension_gaps(base, plan, baseline)
    skipped = [{"path": rel, "reason": "host_optional_missing",
                "hint": "宿主可缺省该文档：orchd docs check 显式 skipped 而非失败"}
               for rel in sorted(baseline)
               if _tier(rel, plan) == "host-optional" and not (base / rel).is_file()]
    skipped += [{"path": rel, "reason": "host_optional_unplanned", "hint": _UNPLANNED_HINT}
                for rel in derived["closure"]
                if _tier(rel, plan) == "host-optional" and rel not in baseline]
    try:
        digest = _code_digest(base)
    except Exception:  # noqa: BLE001 - 摘要失败显式留痕为空，不掩盖闭包结论
        digest = ""
    behaviors = {"full": 0, "degraded": 0, "unsupported": 0}
    for feature in FEATURES:
        behaviors[feature.host_behavior] = behaviors.get(feature.host_behavior, 0) + 1
    return {"ok": not gaps and not feature_gaps, "contract": CONTRACT_VERSION,
            "code_digest": digest, "entries": derived["entries"],
            "closure": derived["closure_count"], "planned": len(baseline),
            "tiers": derived["tiers"], "gaps": gaps, "skipped": skipped,
            "features": {"count": len(FEATURES), "behaviors": behaviors,
                         "manifest_version": FEATURE_MANIFEST_VERSION},
            "feature_gaps": feature_gaps,
            "allowlist": {"count": len(CLOSURE_ALLOWLIST), "baseline": ALLOWLIST_BASELINE,
                          "items": sorted(CLOSURE_ALLOWLIST)}}


_CAPABILITY_PREFIXES = ("orchd/", "rules/", "templates/", "schema/", "skill-", "SKILL.md",
                        ".orchd/", "docs/_generated/", "release/install.py")
HOST_PARITY_CAPABILITIES: tuple[dict[str, Any], ...] = (
    {"capability": "package-closure", "dims": PARITY_DIMENSIONS},
    {"capability": "docs-manifest", "dims": ("structured_output", "docs_validation")},
    {"capability": "repo-role", "dims": ("structured_output", "docs_validation")},
    # task-engine-defect-host-inherit-closeout（AC3）：三条宿主能力各有可失败的
    # 夹具冒烟；用例命名必须与 capability/dim 一一对应（见 _implemented_parity_tests）。
    {"capability": "snapshot-face", "dims": ("structured_output",)},
    {"capability": "tree-mutation-guard", "dims": ("structured_output",)},
    {"capability": "rework-transaction", "dims": ("structured_output",)},
    # task-host-inheritance-closeout-20261114（AC1）：本批五条根因修复的宿主等价面。
    # 每项与 tests/contract/test_host_parity.py 的 test_parity_<capability>_<dim>
    # 一一对应（host_parity_gaps 机判）；白名单计数不增（棘轮只降不升）。
    {"capability": "residue-safety", "dims": ("failure_semantics",)},
    {"capability": "docs-managed-landing", "dims": ("docs_validation",)},
    {"capability": "design-task-targets", "dims": ("command_availability",)},
    {"capability": "runtime-contracts", "dims": ("structured_output",)},
    {"capability": "hook-rebake", "dims": ("upgrade_idempotency",)},
    # task-write-conflict-a5-host-inherit（AC2）：并行写冲突判据与租约心跳两块
    # 宿主规则面的等价用例（tests/contract/test_host_parity.py 的
    # test_parity_<capability>_structured_output）。
    {"capability": "parallel-face", "dims": ("structured_output",)},
    {"capability": "claim-lease", "dims": ("structured_output",)},
    # task-delta-integrity（AC4）：增量提交完整性（done 提交兜住 deps.d/census.d
    # 增量 + merge 零增量对拍）的宿主等价面。两侧共用同一段代码、同一 degraded
    # 通道，不引入 role 条件差异 ⇒ 白名单计数不变。
    {"capability": "delta-integrity",
     "dims": ("structured_output", "failure_semantics")},
)


def _capability_hit(files_to_edit: Iterable[str]) -> bool:
    return any(str(rel).replace(_SEP, "/").removeprefix("./").startswith(_CAPABILITY_PREFIXES)
               for rel in files_to_edit)


def _implemented_parity_tests(root: Path) -> set[str] | None:
    """静态扫描用例文件里的 ``test_parity_*`` 函数名（不 import 测试模块）。"""
    if not (root / "tests").is_dir():
        return None  # 宿主无登记测试面：等价用例是引擎仓交付物，不在此判
    path = root / PARITY_TEST_RELPATH
    tree = _parse_source(path) if path.is_file() else None
    if tree is None:
        return set()
    return {node.name for node in ast.walk(tree)
            if isinstance(node, ast.FunctionDef) and node.name.startswith("test_parity_")}


def host_parity_gaps(root: Path | str, files_to_edit: Iterable[str]) -> list[dict]:
    """done 前置（host-parity-first）：未触及能力面无缺口；闭包不完整 ⇒
    ``closure_incomplete``；已登记能力的用例缺失 ⇒ ``parity_missing``（一次返回全部）；
    特性清单（task-host-parity-contract AC4）逐特性冒烟缺失 ⇒ ``parity_missing``
    （用例命名 ``test_parity_feature_<id>``——新增特性未加冒烟时清单门失败）。"""
    base = resource_root(root)
    if not _capability_hit(files_to_edit):
        return []
    # 分发根判据：没有 package-plan.json 的工作树（既不是引擎仓，也不是已安装宿主，
    # 例如只放了 orchd/__init__.py 的临时工程）没有闭包基线可比，门禁无从判定。
    # 此时若继续按 ``planned_relpaths`` 的引擎默认集合比对，会把宿主的少量文件
    # 全判成 stale-planned（test_done 的 bare 仓库正是这种形态）。
    if not read_package_plan(base):
        return []
    gaps: list[dict] = []
    closure = closure_gaps(base)
    if closure:
        detail = ", ".join(f"{gap['kind']}:{gap['path']}" for gap in closure[:3])
        gaps.append({"code": FAILURE_CODE, "kind": "closure_incomplete",
                     "detail": f"{len(closure)} 条闭包缺口（{detail}）",
                     "fix": "在 .orchd/shared/package-plan.json 登记 <path> 并修正 entry 推导"})
    implemented = _implemented_parity_tests(base)
    if implemented is None:
        return gaps
    for spec in HOST_PARITY_CAPABILITIES:
        capability = str(spec["capability"])
        for dimension in spec["dims"]:
            name = f"test_parity_{capability.replace('-', '_')}_{dimension}"
            if name not in implemented:
                gaps.append({"code": FAILURE_CODE, "kind": "parity_missing",
                             "detail": f"{PARITY_TEST_RELPATH}::{name} 未实现",
                             "fix": f"补齐 {PARITY_TEST_RELPATH} 的 {capability}/{dimension}"})
    for feature in FEATURES:
        name = f"test_parity_feature_{feature.id.replace('-', '_')}"
        if name not in implemented:
            gaps.append({"code": FAILURE_CODE, "kind": "parity_missing",
                         "detail": f"{PARITY_TEST_RELPATH}::{name} 未实现"
                                   f"（特性 {feature.id} 的宿主冒烟缺失）",
                         "fix": f"在 {PARITY_TEST_RELPATH} 补特性 {feature.id} 的宿主冒烟用例"
                                f"（命名 {name}）"})
    registered = {str(spec["capability"]) for spec in HOST_PARITY_CAPABILITIES}
    for artifact in docs_manifest.DOC_ARTIFACTS:
        if artifact.kind == "block" and artifact.host == "host-required" \
                and artifact.id not in registered:
            gaps.append({"code": FAILURE_CODE, "kind": "capability_unregistered",
                         "detail": f"{artifact.id} 未在 HOST_PARITY_CAPABILITIES 登记",
                         "fix": f"登记 {artifact.id} 并补 test_parity_<capability>_<dim>"})
    return gaps
