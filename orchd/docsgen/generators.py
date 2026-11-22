"""契约文档生成器（P1-①，task-docsgen-relocate）：真源直读，纯函数可单测。

生成器实现随引擎包发布（``orchd/docsgen``），宿主安装后仍可 import 并只读生成到
临时目录；``scripts/gen_contract_docs.py`` 仅保留兼容入口。

根路径按引擎包位置推导：源码布局 ``<repo>/orchd`` → ``<repo>``；宿主布局
``<host>/.orchd/orchd`` → ``<host>``（与 ``orchd.deps._project_root_for`` 同口径）。
"""

from __future__ import annotations

import ast
import hashlib
import json
import pathlib
import sys
from typing import cast

import orchd
from orchd.ledger import _write_text_atomic
from orchd.surface_writer import write_text_surface

_FILE_BUDGET = 500

_EMPTY_DEPS_RAW: dict = {
    "schema_version": 1,
    "hard": {},
    "delayed": {},
    "wildcards": {},
    "owner_notes": {"_global": {"reason": "deps.json 不存在（宿主降级空图）", "card": ""}},
    "edge_notes": {},
}


def _project_root_for(pkg_dir: pathlib.Path) -> pathlib.Path:
    """由引擎包目录解析项目根（源码 ``<root>/orchd`` / 宿主 ``<root>/.orchd/orchd``）。"""
    parent = pkg_dir.parent
    return parent.parent if parent.name == ".orchd" else parent


_PACKAGE_DIR = pathlib.Path(orchd.__file__).resolve().parent
ROOT = _project_root_for(_PACKAGE_DIR)


def _resource_root() -> pathlib.Path:
    """资源根：引擎源码在项目根，宿主的 schema 等资源在 ``.orchd/`` 下。"""
    return ROOT if (ROOT / "schema").is_dir() else ROOT / ".orchd"


def _owner_of(path: pathlib.Path) -> str:
    """``orchd/`` 内模块 → 依赖图 owner（``__init__`` 退化为包名，根为空串）。"""
    rel = path.relative_to(_PACKAGE_DIR).with_suffix("").as_posix()
    parts = rel.split("/")
    if parts[-1] == "__init__":
        parts = parts[:-1]
    return ".".join(parts)


def _known_submodules() -> frozenset[str]:
    """``orchd/`` 下可作为 ``from orchd import <名>`` 目标的子模块 / 子包名。"""
    names: set[str] = set()
    for path in _PACKAGE_DIR.iterdir():
        if path.is_dir() and (path / "__init__.py").is_file():
            names.add(path.name)
        elif path.suffix == ".py" and path.name != "__init__.py":
            names.add(path.stem)
    return frozenset(names)


_KNOWN_SUBMODULES = _known_submodules()


def _module_exists(name: str) -> bool:
    """``orchd.<name>`` 是否为真实模块 / 子包（相对 ``from . import`` 用）。"""
    base = _PACKAGE_DIR
    for part in name.split(".") if name else []:
        base = base / part
    return base.with_suffix(".py").is_file() or (base / "__init__.py").is_file()


def _iter_import_statements(tree: ast.AST) -> list[ast.AST]:
    """只沿语句块下钻收集 ``Import`` / ``ImportFrom``（跳过全部表达式子树）。

    与 ``ast.walk`` 对 import 语句的覆盖面等价：import 只可能出现在模块/函数/
    类/if/try/with/for/while/match 的语句块里，不可能出现在表达式内部。
    ``ast.walk`` 会遍历约 49 万个表达式节点，这里只走语句骨架，显著降低
    生成物新鲜度评估耗时（真仓模块数已达 382）。
    """
    out: list[ast.AST] = []
    stack: list[ast.AST] = [tree]
    while stack:
        node = stack.pop()
        if isinstance(node, (ast.Import, ast.ImportFrom)):
            out.append(node)
            continue
        for block_attr in ("body", "orelse", "finalbody"):
            block = getattr(node, block_attr, None)
            if isinstance(block, list):
                stack.extend(block)
        for handler in getattr(node, "handlers", None) or ():
            stack.append(handler)
        for case in getattr(node, "cases", None) or ():
            stack.append(case)
    return out


def _targets_of(path: pathlib.Path) -> set[str]:
    """模块的全部 orchd 内部 import 目标（只读视图口径，门禁判定见契约测试）。

    与 ``tests/contract/test_dependency_direction.py::_targets_of`` 同语义：
    裸 ``import orchd`` 不记边，相对导入按所属包上溯 ``level-1`` 层。
    """
    tree = ast.parse(path.read_text(encoding="utf-8"))
    owner = _owner_of(path)
    is_init = path.name == "__init__.py"
    package = owner if is_init else (owner.rsplit(".", 1)[0] if "." in owner else "")
    parts = package.split(".") if package else []
    out: set[str] = set()

    def add(name: str) -> None:
        if name == "orchd":
            return
        out.add(name[len("orchd."):] if name.startswith("orchd.") else name)

    for node in _iter_import_statements(tree):
        if isinstance(node, ast.Import):
            for alias in node.names:
                if alias.name.startswith("orchd."):
                    add(alias.name)
        elif isinstance(node, ast.ImportFrom):
            if node.module == "orchd":
                for alias in node.names:
                    if alias.name in _KNOWN_SUBMODULES:
                        add("orchd." + alias.name)
            elif node.module is not None and node.module.startswith("orchd."):
                add(node.module)
            elif node.level > 0:
                up = node.level - 1
                base = parts[: len(parts) - up] if up else parts
                if node.module:
                    add("orchd." + ".".join(base + [node.module]))
                else:
                    for alias in node.names:
                        candidate = ".".join(base + [alias.name])
                        if _module_exists(candidate):
                            add("orchd." + candidate)
    return out


def _self_edge_count(files: list[pathlib.Path]) -> int:
    """AST 自身 / 子孙边计数（owner → owner 或 owner.*）。"""
    total = 0
    for path in files:
        owner = _owner_of(path)
        for target in _targets_of(path):
            if target == owner or target.startswith(owner + "."):
                total += 1
    return total


def _layer_counts(hard: dict[str, tuple[str, ...]]) -> dict[int, int]:
    """按 hard 边做依赖深度分层（无依赖 = 0，层 = 1 + max(依赖层)）。

    走 Kahn 拓扑推进而非记忆化 DFS：hard 图一旦出现环，DFS 的截断返回值会被
    memo 污染并被其它上下文复用，分层随集合迭代顺序变化（生成物非确定）。
    环内节点无法拓扑定序，统一记 0 层并在概览里由「hard 顶层环」显式披露。
    """
    nodes = set(hard) | {t for ts in hard.values() for t in ts}
    deps = {n: sorted(t for t in hard.get(n, ()) if t != n) for n in nodes}
    rdeps: dict[str, list[str]] = {n: [] for n in nodes}
    for node, targets in deps.items():
        for target in targets:
            rdeps[target].append(node)
    indegree = {n: len(deps[n]) for n in nodes}
    layer = {n: 0 for n in nodes}
    queue = sorted(n for n in nodes if indegree[n] == 0)
    done = 0
    while queue:
        node = queue.pop(0)
        done += 1
        for depender in sorted(rdeps[node]):
            layer[depender] = max(layer[depender], layer[node] + 1)
            indegree[depender] -= 1
            if indegree[depender] == 0:
                queue.append(depender)
    if done < len(nodes):
        for node in sorted(nodes):
            if indegree[node] > 0:
                layer[node] = 0
    counts: dict[int, int] = {}
    for value in layer.values():
        counts[value] = counts.get(value, 0) + 1
    return counts


def gen_dependency_graph_md() -> str:
    """依赖图视图：分层概览 + 逐模块影响面（真源 deps.json + AST 现算）。"""
    from orchd import deps
    from orchd.shared_entries import SHARED_ENTRY_TESTS, shared_entry_key_matches
    from orchd.spec.declarations import derive_related_test_files

    try:
        graph = deps.load()
    except (OSError, ValueError):
        # 宿主未生成 deps.json：降级空图，仍可只读生成到临时目录。
        graph = deps.decode(_EMPTY_DEPS_RAW)
    repo_root = ROOT
    try:
        deps_digest = hashlib.sha256(
            (repo_root / ".orchd" / "shared" / "deps.json")
            .read_text(encoding="utf-8")
            .encode()
        ).hexdigest()
    except OSError:
        deps_digest = "unavailable（宿主缺 deps.json）"
    all_files = sorted(_PACKAGE_DIR.rglob("*.py"))
    files = [p for p in all_files if p.name != "__init__.py"]
    self_edges = _self_edge_count(all_files)
    layers = _layer_counts(dict(graph.hard))
    try:
        hard_cycles = deps.cycles()
        all_cycles = deps.cycles(include_delayed=True)
    except (OSError, ValueError):
        hard_cycles = []
        all_cycles = []
    max_scc = max((len(c) for c in all_cycles), default=1)
    cycle_members = {name for group in all_cycles for name in group}

    forward_edges = [
        (owner, target) for owner, targets in graph.forward.items() for target in targets
    ]
    wildcard_hits = sum(
        1
        for owner, target in forward_edges
        if any(
            target == pattern or target.startswith(pattern + ".")
            for pattern in graph.wildcards.get(owner, ())
        )
    )
    wildcard_pct = (
        100.0 * wildcard_hits / len(forward_edges) if forward_edges else 0.0
    )

    lines = [
        "# 依赖图视图（生成物，勿手改）",
        "",
        "> 真源：`.orchd/shared/deps.json` + `orchd/**/*.py` 的 AST 现算；",
        "> 重新生成：`python scripts/gen_contract_docs.py --write docs/_generated`。",
        "",
        "## 1. 分层概览",
        "",
        f"- hard 图节点：{len(set(graph.hard) | {t for ts in graph.hard.values() for t in ts})}"
        f"（全部 .py {len(all_files)}，含 {len(all_files) - len(files)} 个包入口）",
        f"- 层数：{len(layers)}（无依赖=0，沿 hard 边取 1 + max(依赖层)）",
        "- 各层节点数：" + " / ".join(f"{k}:{v}" for k, v in sorted(layers.items())),
        f"- 最大 SCC：{max_scc} 节点（"
        + " / ".join(() + max(all_cycles, key=len, default=()))
        + f"；hard 顶层环 {len(hard_cycles)} 个）",
        f"- 边覆盖：hard {sum(len(v) for v in graph.hard.values())} / "
        f"delayed {sum(len(v) for v in graph.delayed.values())} / "
        f"自身子孙 {self_edges} / wildcards {sum(len(v) for v in graph.wildcards.values())}"
        f"（命中 {wildcard_hits} 条，{wildcard_pct:.1f}%）",
        f"- 文件：{len(files)} 个非包入口模块（预算 {_FILE_BUDGET} 行/文件）",
        f"- deps.json sha256：{deps_digest}",
        "",
        "## 2. 逐模块影响面",
        "",
        "| 路径 | 上游 | 下游 | 命名测试 | E039 | 行数/预算 | risk |",
        "|---|---:|---:|---|---|---:|---|",
    ]
    no_anchor = over_budget = cycle_rows = 0
    for path in files:
        rel = path.relative_to(ROOT).as_posix()
        owner = _owner_of(path)
        try:
            named = derive_related_test_files(rel, ROOT / "tests")
        except (OSError, ValueError):
            named = []
        named_text = named[0] if named else "-"
        e039 = [k for k in SHARED_ENTRY_TESTS if shared_entry_key_matches(k, rel)]
        e039_text = ", ".join(e039) if e039 else "-"
        count = len(path.read_text(encoding="utf-8").splitlines())
        if owner in cycle_members:
            risk = "cycle"
            cycle_rows += 1
        elif count > _FILE_BUDGET:
            risk = "over-budget"
            over_budget += 1
        elif named_text == "-" and e039_text == "-":
            risk = "no-anchor"
            no_anchor += 1
        else:
            risk = "ok"
        lines.append(
            f"| `{rel}` | {len(graph.forward.get(owner, ()))} | "
            f"{len(graph.reverse.get(owner, ()))} | {named_text} | {e039_text} | "
            f"{count}/{_FILE_BUDGET} | {risk} |"
        )
    ok_rows = len(files) - cycle_rows - no_anchor - over_budget
    lines.extend(
        [
            "",
            f"> risk 汇总（共 {len(files)} 行）：cycle {cycle_rows} 条"
            "（包入口不单独成行，成员见第 1 节）；"
            f"no-anchor {no_anchor} 条；over-budget {over_budget} 条；ok {ok_rows} 条。",
            "",
        ]
    )
    return "\n".join(lines)


def gen_error_codes_md() -> str:
    from orchd.errors import ErrorCode

    lines = ["# 错误码表（生成物，勿手改）", ""]
    for err in ErrorCode:
        lines.append(f"- {err.name}")
    lines.append("")
    return "\n".join(lines)


def gen_commands_md() -> str:
    from orchd.cli.parser import _build_parser

    parser = _build_parser()
    cmds: list[str] = []
    for action in parser._actions:
        if hasattr(action, "choices") and action.choices:
            cmds = sorted(action.choices)
    lines = ["# 命令表（生成物，勿手改）", ""]
    for cmd in cmds:
        lines.append(f"- {cmd}")
    lines.append("")
    return "\n".join(lines)


def gen_command_table_md() -> str:
    """命令总览表（正文生成块）：由 ``orchd/cli/manifest.py`` 元数据单源生成。

    每个顶层命令一行：参数列取 ``args``（子命令名 / 选项 / 占位符原样空格连接，
    无参记 ``-``）；读写 / 锁取 ``read_only`` / ``requires_lock``；用途即 ``purpose``
    （与 ``orchd docs list`` 的 ``commands`` 元数据同源）。块体约定：以换行开头
    结尾（``extract_block`` 取 begin 标记后到 end 标记前的原文，首尾换行使标记
    独占一行）。
    """
    from orchd.cli.manifest import COMMANDS

    lines = [
        "| 命令 | 参数 | 读写 | 锁 | 用途 |",
        "|------|------|------|----|------|",
    ]
    for item in COMMANDS:
        args = " ".join(item.args) if item.args else "-"
        lines.append(
            f"| `{item.name}` | {args} | {'只读' if item.read_only else '写'} "
            f"| {'是' if item.requires_lock else '否'} | {_md_cell(item.purpose)} |"
        )
    return "\n" + "\n".join(lines) + "\n"


def gen_compat_gates_md() -> str:
    """compat-policy §4 门禁映射表（正文生成块）：真源 ``docs_manifest.COMPAT_GATES``。"""
    from orchd.docs_manifest import COMPAT_GATES

    lines = ["| 变更面 | 门禁 |", "|---|---|"]
    for row in COMPAT_GATES:
        lines.append(f"| {row['surface']} | {row['gate']} |")
    return "\n" + "\n".join(lines) + "\n"


def gen_invariants_md() -> str:
    """kernel-contract §4 不变量清单（正文生成块）：真源 ``docs_manifest.KERNEL_INVARIANTS``。"""
    from orchd.docs_manifest import KERNEL_INVARIANTS

    lines = ["| # | 不变量 | 说明 | 测试锚点 |", "|---|---|---|---|"]
    for row in KERNEL_INVARIANTS:
        lines.append(
            f"| {row['id']} | {row['name']} | {row['note']} | {row['anchors']} |"
        )
    return "\n" + "\n".join(lines) + "\n"


def gen_constraints_md() -> str:
    """constraint-hardening §4 约束清单（正文生成块）：真源 ``docs_manifest.SINK_CONSTRAINTS``。"""
    from orchd.docs_manifest import SINK_CONSTRAINTS

    lines = ["| 约束 | 现状层 | 可沉性 | 状态 |", "|------|--------|--------|------|"]
    for row in SINK_CONSTRAINTS:
        lines.append(
            f"| {row['constraint']} | {row['layer']} | {row['sink']} | {row['status']} |"
        )
    return "\n" + "\n".join(lines) + "\n"


def gen_deps_summary_md() -> str:
    """conventions 依赖节快照（正文生成块）：由 ``.orchd/shared/deps.json`` 现算。"""
    import json as _json

    # deps.json 在引擎仓与宿主布局下都位于 <root>/.orchd/shared/。
    data = _json.loads(
        (ROOT / ".orchd" / "shared" / "deps.json").read_text(encoding="utf-8")
    )
    hard = data.get("hard", {})
    delayed = data.get("delayed", {})
    wildcards = data.get("wildcards", {})
    ratchet = (data.get("scc_ratchet") or {}).get("max_nodes", 0)
    lines = [
        f"- hard：{len(hard)} 模块 / {sum(len(v) for v in hard.values())} 边",
        f"- delayed：{len(delayed)} 模块 / {sum(len(v) for v in delayed.values())} 边",
        f"- 包级通配（限纯重导出）：{len(wildcards)} 项"
        f"（{', '.join(sorted(wildcards))}）",
        f"- SCC 棘轮：max_nodes {ratchet}（顶层 hard 图最大环上限，只降不升）",
    ]
    return "\n" + "\n".join(lines) + "\n"


def gen_surfaces_rule_md() -> str:
    """共享面注册表快照（正文生成块）：由 :mod:`orchd.surfaces` 现算。"""
    from orchd.surfaces import load_surfaces

    specs = load_surfaces(ROOT)
    lines = [
        "| 面 | 模式 | 主产物 | 增量目录 | 物化 |",
        "|------|------|--------|----------|------|",
    ]
    for name in sorted(specs):
        spec = specs[name]
        lines.append(
            f"| {name} | {spec.mode} | `{spec.path}` | "
            f"{spec.delta_dir or '-'} | {spec.materialize or '-'} |"
        )
    return "\n" + "\n".join(lines) + "\n"


def gen_tree_mutation_guard_md() -> str:
    """树变更守卫的宿主规则面（生成块）：写集由 surfaces 注册表现算。

    docs done 产物（``docs_manifest.done_sync_document_paths``）与 delta+materialize
    主产物**分列标注**（task-docs-engine-managed-landing）：前者由 done 自动提交 /
    声明域写（受管身份等同 fragments/generated），后者仅 merge 物化提交可写——
    统一标「仅物化提交可写」会把 done 产物误写成不可写（本卡返工修正的生成器
    潜伏缺陷）。
    """
    from orchd.docs_manifest import done_sync_document_paths
    from orchd.surfaces import ENGINE_MATERIALIZE_ENV, engine_managed_writes

    writes = engine_managed_writes(ROOT)
    docs_done = set(done_sync_document_paths())
    lines = [
        "| 引擎物化写集（派生） | 说明 |",
        "|------|------|",
    ]
    for path in writes:
        if path.endswith("/"):
            kind = "增量目录（任务可写）"
        elif path in docs_done:
            kind = "docs done 产物（done 提交/声明域可写）"
        else:
            kind = "主产物（仅物化提交可写）"
        lines.append(f"| `{path}` | {kind} |")
    lines.extend([
        "",
        f"- 物化提交由 `{ENGINE_MATERIALIZE_ENV}` 标记；任务分支手工写主产物仍 E020。",
        "- 写集单一派生：`orchd/surfaces.py::engine_managed_writes`，pre-commit、"
        "done 提交、越界守卫、merge materialize 临时 hook 四处同源消费。",
        "- 证据：`tests/test_surface_snapshot_face.py`、"
        "`tests/contract/test_engine_defect_host_inherit.py`。",
    ])
    return "\n" + "\n".join(lines) + "\n"


def gen_rework_transaction_md() -> str:
    """返工事务与显式角色的宿主规则面（生成块）：由 transitions 现算。"""
    from orchd.ledger.transitions import (
        FORCE_STATUS_ALLOWED_FROM,
        amend_field_policy,
        claim_roles_for_status,
    )

    lines = [
        "| 状态 | 可认领角色 | 可 amend 字段面 |",
        "|------|------------|-----------------|",
    ]
    for status in sorted({*FORCE_STATUS_ALLOWED_FROM, "pending", "claimed", "in_review",
                          "completed", "cancelled"}):
        roles = ", ".join(claim_roles_for_status(status)) or "-"
        fields = ", ".join(sorted(amend_field_policy(status))) or "-"
        lines.append(f"| {status} | {roles} | {fields} |")
    lines.extend([
        "",
        "- 返工入口：`orchd/onboard/lifecycle/rework.py::rework_transaction`；"
        "锁内先落 `REVIEW_SUBMITTED` 再落 `DECLARATION_REWORK`，失败整笔回滚。",
        "- 声明窗口只允许改审查点名路径；窗口事件记录 before/after、锚点与操作者指纹。",
        "- 写集冲突不阻断返工：返工窗口只校验 `review_points` 点名范围，"
        "写集重叠的口径统一交给 amend 事中门（`parallel-face` 块）判定。",
        "- `claim --as impl|reviewer` 显式区分角色；审查者仍强制 lineage，自审恒 E016。",
        "- 证据：`tests/test_rework_transaction.py`、"
        "`tests/contract/test_engine_defect_host_inherit.py`。",
    ])
    return "\n" + "\n".join(lines) + "\n"


def gen_parallel_face_md() -> str:
    """并行写冲突判据的宿主规则面（生成块）：三档等级与粒度由常量现算。"""
    from orchd.parallel_face import (
        DEFAULT_GRANULARITY,
        GRANULARITY_FILE,
        GRANULARITY_PACKAGE,
        GRANULARITY_VALUES,
        VERDICT_CROSS_UNIT,
        VERDICT_SAME_FILE,
        VERDICT_SAME_UNIT_COARSE,
    )

    lines = [
        "| 粒度取值 | 含义 | 现状 |",
        "|------|------|------|",
        f"| `{GRANULARITY_FILE}` | 文件级：已登记子域内各模块自成一个单元，"
        "同包不同文件可并行 | 缺省（回滚落点 = 常量） |",
        f"| `{GRANULARITY_PACKAGE}` | 包级兜底：同包即同一单元 | 仅作回滚，需登记理由 |",
        "",
        f"- 缺省粒度：`{DEFAULT_GRANULARITY}`；合法集合："
        f"{'、'.join(f'`{value}`' for value in GRANULARITY_VALUES)}。"
        "粒度只由模块常量决定，**不读 config 键、不做环境变量开关**。",
        "",
        "| verdict 等级 | blocking | 判据 |",
        "|------|------|------|",
        f"| `{VERDICT_SAME_FILE}` | 是 | 同一文件，或目录声明覆盖其下文件 |",
        f"| `{VERDICT_SAME_UNIT_COARSE}` | 是 | 落在同一粗粒度单元（包级兜底） |",
        f"| `{VERDICT_CROSS_UNIT}` | 否 | 跨单元，git 按文件合并，可并行 |",
        "",
        "- 判据单一真源：`orchd/parallel_face.py::verdict`；`pool.detect_file_conflict`"
        " 只把 Verdict 映射成 Conflict，不自行拼集合。",
        "- 强制点：`claim`（进入）按 `same_file` 档拦 E010；`amend`（写集变更）只取"
        " `same_file` 档并按 `config.conflict_policy` 分流（`warn` 留痕进响应"
        " `degraded_guards`，`serialize` / `block` 复用 E010）。",
        "- 判据异常一律 fail-closed（按冲突处理），不假设无冲突。",
        "- 证据：`tests/test_parallel_verdict.py`、"
        "`tests/contract/test_conflict_verdict_parity.py`、"
        "`tests/test_amend_conflict_gate.py`。",
    ]
    return "\n" + "\n".join(lines) + "\n"


def gen_claim_lease_md() -> str:
    """租约心跳与判活的宿主规则面（生成块）：阈值取注册表默认，env 覆盖只留消费点。

    阈值一律读 :data:`orchd.policy.limits.LIMITS` 的**注册表默认**（与
    :func:`orchd.policy.limits.render_markdown` 同源），**不读** ``limits.get`` /
    ``limits.value``——后两者的 ``default`` 是 env 生效值，会让同一块的文本随宿主机
    环境变量漂移（宿主 ``--update`` 与引擎仓拿到不同文本、merge 点还会把个人覆盖
    提交进仓）。表内只呈现 env **变量名**，覆盖语义留在消费点。
    """
    from orchd.constants import ORCHD_CLAIM_STALE_SECS_ENV, ORCHD_LEASE_TTL_SECS_ENV
    from orchd.constants import ORCHD_REVIEW_STALE_SECS_ENV
    from orchd.ledger.lease import (
        LEASE_KIND_IMPLEMENT,
        LEASE_KIND_REVIEW,
        LEASE_STATE_ACTIVE,
        LEASE_STATE_RELEASED,
        LEASE_STATE_STALE,
        STALE_REASON_CLAIM_AGE,
        STALE_REASON_HEARTBEAT_EXPIRED,
        STALE_REASON_REVIEW_AGE,
    )
    from orchd.policy.limits import LIMITS

    ttl = LIMITS["lease.ttl_s"]
    claim_stale = LIMITS["claim.stale_s"].default
    review_stale = LIMITS["review.stale_s"].default
    lines = [
        "| 阈值 | 注册表默认 | 环境变量 | 判据 |",
        "|------|------|------|------|",
        f"| 心跳 TTL | {ttl.default:g}{ttl.unit} | `{ORCHD_LEASE_TTL_SECS_ENV}` | "
        f"心跳年龄 ≥ TTL ⇒ `{LEASE_STATE_STALE}`（`{STALE_REASON_HEARTBEAT_EXPIRED}`） |",
        f"| 实现兜底 | {claim_stale:g}s | `{ORCHD_CLAIM_STALE_SECS_ENV}` | "
        f"runtime 不可读 ⇒ 认领年龄兜底（`{STALE_REASON_CLAIM_AGE}`） |",
        f"| 审查兜底 | {review_stale:g}s | `{ORCHD_REVIEW_STALE_SECS_ENV}` | "
        f"runtime 不可读 ⇒ 审查认领年龄兜底（`{STALE_REASON_REVIEW_AGE}`） |",
        "",
        f"- 租约状态：`{LEASE_STATE_ACTIVE}` / `{LEASE_STATE_STALE}` / `{LEASE_STATE_RELEASED}`；"
        f"种类：`{LEASE_KIND_IMPLEMENT}` / `{LEASE_KIND_REVIEW}`。",
        "- 上表恒为注册表默认，本块 env 无关：环境变量只经 `policy.limits.get` 作用于"
        "消费点（判活/释放时读取生效值），宿主与引擎仓因此拿到同一份文本。",
        "- 心跳写入路径：**任一成功写事件**（`_touch_session_last_seen`）把"
        " `heartbeat_at` 与 `last_seen` 同步推进；显式 `session heartbeat` 同字段续租。",
        "- 审查侧另写 `review_heartbeat_at`（只由 `review --heartbeat` 写入），"
        "实现写事件不得替审查租约续命。",
        "- `last_seen` 不参与判活：它还被只读命令（`status` / `session current`）刷新；"
        "租约取认领时刻与显式心跳字段（`heartbeat_at` / `review_heartbeat_at`）的最大值。",
        f"- TTL 环境变量非法（不可解析 / 非正 / 空）静默回退注册表默认 {ttl.default:g}{ttl.unit}"
        "（与 `policy._env_value` 同口径），policy 叶域不留痕。",
        f"- `releasable`：active 会话下仅 `{STALE_REASON_HEARTBEAT_EXPIRED}` 可释放；"
        "runtime 不可读时按兜底年龄判可释放。",
        "- 证据：`tests/test_claim_lease.py`、`tests/test_lease_heartbeat_auto.py`、"
        "`tests/test_policy_limits.py`、"
        "`tests/contract/test_generated_docs.py::"
        "test_freshness_host_rule_blocks_are_env_independent`。",
    ]
    return "\n" + "\n".join(lines) + "\n"


def gen_snapshot_surface_policy_json() -> str:
    """快照面宿主策略模板（整文件）：由 surface 注册表现算。"""
    from orchd.surfaces import load_surfaces

    specs = load_surfaces(ROOT)
    selected = {
        name: spec for name, spec in specs.items()
        if spec.delta_dir or spec.materialize or name == "dependency_graph"
    }
    surfaces: dict[str, dict[str, str]] = {}
    for name in sorted(selected):
        spec = selected[name]
        entry: dict[str, str] = {"mode": spec.mode, "path": spec.path}
        if spec.generator:
            entry["generator"] = spec.generator
        if spec.delta_dir:
            entry["delta_dir"] = spec.delta_dir
        if spec.materialize:
            entry["materialize"] = spec.materialize
        surfaces[name] = entry
    payload = {
        "schema_version": 1,
        "description": (
            "宿主快照面默认策略模板。复制到 .orchd/shared/surfaces.json 即显式锁定快照/"
            "增量面的引擎默认口径；未列出的面继续使用引擎内置默认"
            "（orchd/surfaces.py::load_surfaces 合并语义），因此可只保留本机需要覆盖的面。"
            "delta_dir 是任务侧唯一允许写的增量目录，materialize 是 merge 点的物化入口。"
        ),
        "surfaces": surfaces,
    }
    return json.dumps(payload, ensure_ascii=False, indent=2) + "\n"


def gen_drift_matrix_md() -> str:
    """契约漂移矩阵（整文件生成物）：真源 ``docs_manifest.DRIFT_MATRIX``。"""
    from orchd.docs_manifest import DRIFT_MATRIX
    lines = list(cast("list[str]", DRIFT_MATRIX["head_lines"]))
    lines.append("| 漂移域 | 真源 | 断言 | 门禁 |")
    lines.append(cast(str, DRIFT_MATRIX["sep"]))
    for row in cast("tuple[dict[str, str], ...]", DRIFT_MATRIX["rows"]):
        lines.append(
            f"| {row['domain']} | {row['source']} | {row['assertions']} "
            f"| {row['gates']} |"
        )
    lines.extend(cast("list[str]", DRIFT_MATRIX["tail_lines"]))
    return "\n".join(lines) + "\n"


def _walk_schema_fields(
    node: object, path: str, rows: list, xkeys: set
) -> None:
    """递归收集可达 property：properties 逐层、$defs 命名域、items 元素。

    rows 追加 ``(路径, property 节点, 是否 required)``；xkeys 汇总途经节点的
    全部 ``x-*`` 注解键（产物列由其动态出列，AC「每个 x-* 有对应列」）。
    """
    if not isinstance(node, dict):
        return
    props = node.get("properties")
    if isinstance(props, dict):
        required = set(node.get("required") or [])
        for name, prop in props.items():
            child = f"{path}.{name}" if path else name
            rows.append((child, prop, name in required))
            for key in prop:
                if key.startswith("x-"):
                    xkeys.add(key)
            _walk_schema_fields(prop, child, rows, xkeys)
    for defs_key in ("$defs", "definitions"):
        defs = node.get(defs_key)
        if isinstance(defs, dict):
            for name, sub in defs.items():
                _walk_schema_fields(
                    sub, f"{path}#{name}" if path else f"#{name}", rows, xkeys
                )
    items = node.get("items")
    if isinstance(items, dict):
        _walk_schema_fields(items, f"{path}[]", rows, xkeys)


def _md_cell(value: object) -> str:
    """markdown 表格单元格：标量直出，容器 JSON 紧凑；竖线与换行转义。"""
    if value is None:
        return "-"
    if isinstance(value, bool):
        return "true" if value else "false"
    if isinstance(value, (list, dict)):
        value = json.dumps(value, ensure_ascii=False, separators=(",", ":"))
    text = str(value).replace("|", "\\|").replace("\n", " ")
    return text or "-"


def gen_fields_md() -> str:
    """schema 全量字段表（A2 物化）：路径 / 类型 / required / enum / default /
    描述 + 全部 x-* 注解列。真源唯一 = ``schema/_master.schema.json``。"""
    schema = json.loads(
        (_resource_root() / "schema" / "_master.schema.json").read_text(
            encoding="utf-8"
        )
    )
    rows: list = []
    xkeys: set = set()
    _walk_schema_fields(schema, "", rows, xkeys)
    xcols = sorted(xkeys)
    lines = [
        "# 字段表（生成物，勿手改）",
        "",
        f"- 真源唯一 = `schema/_master.schema.json`；可达 property {len(rows)} 处"
        "（properties / $defs / items 递归）",
        "- `x-amendable: true` = amend 声明域白名单"
        "（`orchd/schema_policy.py::amendable_fields` 同源）；"
        "`x-terminal-attachable: true` = 终态可附加字段集",
        "- 重新生成：`python scripts/gen_contract_docs.py --write docs/_generated`",
        "",
        "| 字段路径 | 类型 | required | enum | default | 描述 |"
        + "".join(f" {key} |" for key in xcols),
        "|---|---|---|---|---|---|" + "---|" * len(xcols),
    ]
    for path, prop, required in rows:
        if "$ref" in prop:
            typ = "$ref:" + str(prop["$ref"]).split("/")[-1]
        elif "enum" in prop:
            typ = "enum"
        elif "oneOf" in prop:
            typ = "oneOf"
        elif "anyOf" in prop:
            typ = "anyOf"
        else:
            typ = prop.get("type") or "-"
        cells = [
            f"`{path}`",
            _md_cell(typ),
            "required" if required else "optional",
            _md_cell(prop.get("enum")),
            _md_cell(prop.get("default")),
            _md_cell(prop.get("description")),
        ] + [_md_cell(prop.get(key)) for key in xcols]
        lines.append("| " + " | ".join(cells) + " |")
    lines.append("")
    return "\n".join(lines)


def gen_events_md() -> str:
    from orchd.contracts.events import CONTRACTS

    lines = ["# 事件表（生成物，勿手改）", ""]
    for etype in sorted(CONTRACTS):
        contract = CONTRACTS[etype]
        required = sorted(contract["required"])
        optional = sorted(contract["optional"])
        lines.append(f"## {etype}")
        lines.append("")
        lines.append(f"- required: {', '.join(required) or '（无）'}")
        lines.append(f"- optional: {', '.join(optional) or '（无）'}")
        lines.append("")
    return "\n".join(lines)


def gen_statemachine_md() -> str:
    from orchd.contracts.events import TRANSITION_TABLE

    lines = ["# 状态表（生成物，勿手改）", ""]
    for etype in sorted(TRANSITION_TABLE):
        entry = TRANSITION_TABLE[etype]
        allowed = sorted(entry["allowed_from"]) or ["（不受约束）"]
        target = entry["target"] or "（条件分支/无变更）"
        lines.append(f"## {etype}")
        lines.append("")
        lines.append(f"- allowed_from: {', '.join(allowed)}")
        lines.append(f"- target: {target}")
        lines.append("")
    return "\n".join(lines)


# ── 效率对照报表（P8，task-efficiency-metrics-report）────────────────────────
# 报表**只读 facts**：当前值一律来自 `orchd/facts.py::build_facts` 的 `metrics` 派生投影
# （L0 唯一事实生产入口），**不存在手工填写字段**；目标值与达标判定由下方常量表（阈值定义）
# 驱动。结构锁：报表行键集合 == `facts["metrics"]` 键集合（**集合相等**，双向）——facts 新增
# 指标而本表缺阈值时生成器显式报错（fail-closed），由
# `tests/contract/test_efficiency_report.py` 断言，堵「facts 加了指标、报表静默缺列」。

#: 指标对照表（`facts.metrics` 键 → 目标值定义）；元组顺序即报表行序。
#: ``comparator``：``max`` = 当前值 ≤ ``limit`` 达标；``min`` = 当前值 ≥ ``limit`` 达标。
EFFICIENCY_TARGETS: tuple[dict[str, object], ...] = (
    {"key": "amend", "label": "单卡 amend 次数", "target": "≤ 2", "comparator": "max",
     "limit": 2.0, "unit": "次",
     "source": "设计 §7：每卡 amend ≤ 2 次（AMEND 事件数）"},
    {"key": "done_attempts", "label": "单卡 done 重试", "target": "≤ 1", "comparator": "max",
     "limit": 1.0, "unit": "次",
     "source": "设计 §7：done 目标 1 次（DONE 事件 attempt_count 最大值）"},
    {"key": "review_bounces", "label": "单卡审查打回", "target": "≤ 1", "comparator": "max",
     "limit": 1.0, "unit": "次",
     "source": "设计 §7：每卡审查打回 ≤ 1 次（verdict=CHANGES_REQUESTED）"},
    {"key": "verify_s", "label": "verify 耗时", "target": "≤ 120", "comparator": "max",
     "limit": 120.0, "unit": "s",
     "source": "verify 命令 120s 硬上限（最后一次 DONE 的 verify.elapsed_seconds）"},
    {"key": "output_bytes", "label": "账本事件载荷", "target": "≤ 262144", "comparator": "max",
     "limit": 262144.0, "unit": "B",
     "source": "设计 §7「对话内大对象数 0」的可判定代理：事件 JSON 总量 ≤ 256 KiB"},
)

#: 批次决策结论行的机器可读键（散文不参与判定；AC3 只认这两行）。
PHASE_GATE_KEY = "phase_gate"
PHASE_GATE_UNMET_KEY = "phase_gate_unmet"

#: phase_gate 判定的 summary 统计口径（真源；``scripts/efficiency_report.py
#: --statistic`` 可覆盖，合法取值即本元组）。默认 ``max`` = 「最差单卡」口径——
#: 目标值全部是单卡语义（设计 §7），对 max 达标才允许放行下一 phase。
PHASE_GATE_STATISTIC = "max"
GATE_STATISTICS = ("mean", "median", "p90", "max")


def _scope_block(facts: dict) -> dict:
    """``facts["metrics_scope"]``（形状非法 → 空字典，调用方按缺省处理）。"""
    scope = facts.get("metrics_scope") if isinstance(facts, dict) else None
    return scope if isinstance(scope, dict) else {}


def _scope_summary(facts: dict) -> dict | None:
    """``metrics_scope.summary``（存在且形状合法才返回；否则 ``None``）。"""
    summary = _scope_block(facts).get("summary")
    return summary if isinstance(summary, dict) else None


def _summary_value(summary: dict, key: str, statistic: str) -> float | None:
    """``summary[key][statistic]`` 的可判定数值（缺值/非数值 → ``None``，不猜）。"""
    entry = summary.get(key)
    if not isinstance(entry, dict):
        return None
    value = entry.get(statistic)
    if value is None or isinstance(value, bool) or not isinstance(value, (int, float)):
        return None
    return float(value)


def _format_value(value: object, unit: str) -> str:
    """当前值渲染：整数去小数位、浮点保 1 位；缺值 ``n/a``（不补 0、不猜）。"""
    if value is None:
        return "n/a"
    if isinstance(value, bool):
        return "true" if value else "false"
    if isinstance(value, (int, float)):
        number = float(value)
        text = str(int(number)) if number == int(number) else f"{number:.1f}"
        return f"{text} {unit}".strip()
    return _md_cell(value)


def _judge(entry: dict[str, object], value: object) -> str:
    """达标判定：``PASS`` / ``FAIL`` / ``n/a``（缺值不可判定，不计入未达标清单）。"""
    if value is None or isinstance(value, bool) or not isinstance(value, (int, float)):
        return "n/a"
    limit = float(entry["limit"])  # type: ignore[arg-type]
    ok = value <= limit if entry["comparator"] == "max" else value >= limit
    return "PASS" if ok else "FAIL"


def efficiency_rows(facts: dict, statistic: str = PHASE_GATE_STATISTIC) -> list[dict]:
    """由 facts 渲染对照行（当前值 / 目标值 / 达标）；键集与 ``facts["metrics"]`` 双向相等。

    当前值口径（task-metrics-per-card）：facts 带 ``metrics_scope.summary`` 时取
    ``summary[statistic]``（按卡归一化判定值，默认 max = 最差单卡）；否则回退
    ``facts["metrics"]`` 原值（无 metrics_scope 的合成/兼容输入）。两类取值都来自
    facts 派生投影，零手填。

    Raises:
        ValueError: facts 缺 ``metrics``；或指标键集合与 :data:`EFFICIENCY_TARGETS` 不相等
            （facts 新增指标缺阈值 / 目标表存在事实不存在的指标）。
    """
    metrics = facts.get("metrics") if isinstance(facts, dict) else None
    if not isinstance(metrics, dict):
        raise ValueError(
            "facts 缺少 metrics 对象（报表唯一数据源 = orchd/facts.py::build_facts）"
        )
    declared = [str(entry["key"]) for entry in EFFICIENCY_TARGETS]
    missing = sorted(set(metrics) - set(declared))
    stale = sorted(set(declared) - set(metrics))
    if missing or stale:
        raise ValueError(
            "报表行键集合与 facts.metrics 键集合不一致（AC4 要求集合相等）："
            f"facts 新增但缺阈值={missing}；目标表多余={stale}；"
            "请先补 orchd/docsgen/generators.py::EFFICIENCY_TARGETS"
        )
    summary = _scope_summary(facts)
    rows: list[dict] = []
    for entry in EFFICIENCY_TARGETS:
        key = str(entry["key"])
        value = metrics.get(key)
        if summary is not None:
            value = _summary_value(summary, key, statistic)
        rows.append({
            "key": key,
            "label": str(entry["label"]),
            "current": _format_value(value, str(entry["unit"])),
            "target": str(entry["target"]),
            "status": _judge(entry, value),
            "source": str(entry["source"]),
            "raw": value,
        })
    return rows


def phase_gate(rows: list[dict]) -> tuple[str, list[str]]:
    """批次决策结论（AC3）：任一 ``FAIL`` ⇒ ``PAUSE_NEXT_PHASE``，否则 ``CONTINUE``。

    判定对象 = 入参行的达标列；行的当前值由 :func:`efficiency_rows` 按
    ``metrics_scope.summary[statistic]``（缺省 max）构造，因此本判定**按卡归一化**
    （不再使用全账本总量）——总量列仍可经 ``facts["metrics"]`` / summary 分布表查看。
    """
    unmet = [str(row["key"]) for row in rows if row["status"] == "FAIL"]
    return ("PAUSE_NEXT_PHASE" if unmet else "CONTINUE"), unmet


def _criterion(entry: dict[str, object]) -> str:
    """判据文字（稳定面）：与 :func:`_judge` 同一比较器，不含任何实时值。"""
    op = "≤" if entry["comparator"] == "max" else "≥"
    limit = float(entry["limit"])  # type: ignore[arg-type]
    text = str(int(limit)) if limit == int(limit) else f"{limit:.1f}"
    return f"当前值 {op} {text} ⇒ PASS"


def _summary_cell(value: object) -> str:
    """summary 分布单元格：整数去小数、浮点保 3 位、缺值 ``n/a``。"""
    if value is None or isinstance(value, bool) or not isinstance(value, (int, float)):
        return "n/a"
    number = float(value)
    return str(int(number)) if number == int(number) else f"{number:.3f}"


def _scope_text(facts: dict) -> str:
    """统计范围描述（实时面）：批次 / 单卡 / 全量三态。"""
    scope = _scope_block(facts).get("scope")
    info = scope if isinstance(scope, dict) else {}
    mode = str(info.get("mode") or "")
    if mode == "batch":
        raw_ids = info.get("task_ids")
        ids: list = raw_ids if isinstance(raw_ids, list) else []
        unknown = info.get("unknown_task_ids")
        if not isinstance(unknown, list):
            unknown = []
        text = f"批次（{len(ids)} 卡）"
        if unknown:
            text += f"，其中 {len(unknown)} 卡无账本事件（空行）"
        return text
    top_scope = facts.get("scope")
    task_id = top_scope.get("task_id") if isinstance(top_scope, dict) else None
    return f"单卡 `{task_id}`" if task_id else "全量账本"


def render_efficiency_report(facts: dict, statistic: str = PHASE_GATE_STATISTIC) -> str:
    """渲染**实时**对照报表（当前值 / 目标值 / 达标 + 分布 + 结论行）——运行时输出，不落盘。

    数值随账本增长变化，落盘会破坏 ``docs check`` 的「落盘 == 生成器输出」全等判据；
    生成物只保留稳定面，见 :func:`render_efficiency_doc`。

    当前值与 ``phase_gate`` 判定均按 ``metrics_scope.summary[statistic]``（缺省 max =
    最差单卡）取值，不再使用全账本总量；总量与跨卡分布分别在
    ``facts["metrics"]`` 与第 2 节分布表呈现。
    """
    rows = efficiency_rows(facts, statistic=statistic)
    gate, unmet = phase_gate(rows)
    scope_block = _scope_block(facts)
    raw_scope = scope_block.get("scope")
    scope_info: dict = raw_scope if isinstance(raw_scope, dict) else {}
    summary = scope_block.get("summary")
    if not isinstance(summary, dict):
        summary = None
    per_task = scope_block.get("per_task")
    if not isinstance(per_task, dict):
        per_task = None
    metric_keys = [str(entry["key"]) for entry in EFFICIENCY_TARGETS]

    def _stat_of(key: str, stat: str) -> object:
        entry = summary.get(key) if summary else None
        return entry.get(stat) if isinstance(entry, dict) else None
    lines = [
        "# 效率对照报表（实时快照，时点数据）",
        "",
        "> 数据源：`orchd/facts.py::build_facts` 的 `metrics` / `metrics_scope` 派生投影"
        "（L0 唯一事实生产入口，报表不含任何手工填写的当前值）。",
        "> 目标值 = `orchd/docsgen/generators.py::EFFICIENCY_TARGETS` 常量表（阈值定义）；"
        "达标 = 当前值 vs 目标值。",
        f"> 统计范围：{_scope_text(facts)}；判定口径：`summary.{statistic}`"
        "（默认 max = 最差单卡，`--statistic` 可配置 mean / median / p90）。",
        "> 行键集合 == `facts.metrics` 键集合（集合相等，AC4）；当前值不再使用全账本总量。",
        "> 本文件是**运行时快照**（数值随账本变化），不入库当生成物；"
        "稳定面生成物见 `docs/_generated/efficiency-report.md`。",
        "",
        "## 1. 对照表（当前值 / 目标值 / 达标与否）",
        "",
        "| 指标（facts.metrics 键） | 当前值 | 目标值 | 达标 | 口径 |",
        "|---|---|---|---|---|",
    ]
    for row in rows:
        lines.append(
            f"| `{row['key']}` | {row['current']} | {row['target']} "
            f"| {row['status']} | {row['label']}：{_md_cell(row['source'])} |"
        )
    if summary is not None:
        lines += [
            "",
            "## 2. 跨卡分布（metrics_scope.summary）",
            "",
            "| 统计 | " + " | ".join(f"`{key}`" for key in metric_keys) + " |",
            "|---|" + "---|" * len(metric_keys),
        ]
        for stat in ("mean", "median", "p90", "max", "count"):
            lines.append(
                f"| {stat} | "
                + " | ".join(_summary_cell(_stat_of(key, stat)) for key in metric_keys)
                + " |"
            )
        lines += [
            "",
            "> `count` = 该指标有可判定值的卡数；缺值卡（如无 DONE verify 记录）跳过，"
            "不伪造 0。",
        ]
    if per_task is not None and scope_info.get("task_ids") is not None:
        lines += [
            "",
            "## 3. 逐卡明细（metrics_scope.per_task）",
            "",
            "| 任务 | " + " | ".join(metric_keys) + " |",
            "|---|" + "---|" * len(metric_keys),
        ]
        for task_key in scope_info["task_ids"]:
            task_row = per_task.get(str(task_key))
            cells = " | ".join(
                _format_value(task_row.get(key), "") if isinstance(task_row, dict) else "n/a"
                for key in metric_keys
            )
            lines.append(f"| {task_key} | {cells} |")
    lines += [
        "",
        "## 4. 批次决策结论（机器可读，供批次决策引用）",
        "",
        f"{PHASE_GATE_KEY}: {gate}",
        f"{PHASE_GATE_UNMET_KEY}: {', '.join(unmet) if unmet else '-'}",
        "",
        f"> 判据：任一指标在 `summary.{statistic}` 口径下 `FAIL`（未达目标值）⇒ "
        "`PAUSE_NEXT_PHASE`（**未达标则暂停下一 phase**，先查根因再继续堆功能，设计 §7）；"
        "全部 `PASS` ⇒ `CONTINUE`。",
        "> `n/a` = 事实缺值（如空批次 / 无 DONE verify 记录）：不可判定，不计入未达标清单。",
        "",
    ]
    return "\n".join(lines)


def render_efficiency_doc(facts: dict) -> str:
    """渲染**幂等**生成物正文：只落结构 / 目标值 / 判据 / 口径 + 结论行格式。

    动态面（当前值 / 达标 / ``phase_gate`` 取值）一律不落盘——它们随账本增长变化，
    落盘会让 ``docs check`` 的全等判据随时漂移；实时报表由
    ``scripts/efficiency_report.py`` 在运行时输出（AC1 / AC3 能力不丢）。

    Raises:
        ValueError: 指标键集合与 :data:`EFFICIENCY_TARGETS` 不相等（AC4 fail-closed；
            此处只做键集合校验，不落任何数值）。
    """
    rows = efficiency_rows(facts)  # 键集合同等校验 + 稳定列（label / target / source）
    by_key = {str(row["key"]): row for row in rows}
    raw_scope = facts.get("scope")
    scope: dict = raw_scope if isinstance(raw_scope, dict) else {}
    task_id = scope.get("task_id")
    scope_text = f"单卡 `{task_id}`" if task_id else "全量账本"
    lines = [
        "# 效率对照报表（生成物，勿手改）",
        "",
        "> 本文件只登记**稳定面**：指标键 / 目标值 / 判据 / 口径与结论行格式；动态值"
        "（当前值 / 达标与否 / phase_gate 取值）不落盘——它们随账本增长变化。",
        "> 实时报表：`python scripts/efficiency_report.py`（`--json` 为机器读）。",
        "> 目标值与判据真源：`orchd/docsgen/generators.py::EFFICIENCY_TARGETS`；"
        "实时值唯一数据源：`orchd/facts.py::build_facts` 的 `metrics` / `metrics_scope`"
        "（零手填字段）。",
        f"> 统计范围：{scope_text}；本表行键集合 == `facts.metrics` 键集合（集合相等，AC4）。",
        "> 重新生成：`python .orchd/__main__.py docs write --changed "
        "orchd/docsgen/generators.py`。",
        "",
        "## 1. 指标与目标（稳定面）",
        "",
        "| 指标（facts.metrics 键） | 指标 | 目标值 | 判据 | 口径 |",
        "|---|---|---|---|---|",
    ]
    for entry in EFFICIENCY_TARGETS:
        row = by_key[str(entry["key"])]
        limit = float(entry["limit"])  # type: ignore[arg-type]
        bound = str(int(limit)) if limit == int(limit) else f"{limit:.1f}"
        symbol = "≤" if entry["comparator"] == "max" else "≥"
        lines.append(
            f"| `{row['key']}` | {_md_cell(row['label'])} | {row['target']} "
            f"| 当前值 {symbol} {bound} ⇒ 达标 | {_md_cell(row['source'])} |"
        )
    lines += [
        "",
        "## 2. 统计范围与判定口径（稳定面）",
        "",
        "目标值全部是**单卡语义**（设计 §7）；判定面按卡归一化，不再使用全账本总量：",
        "",
        "- `facts.metrics`：范围合计（全账本 / 单卡 / 批次的总量，兼容面，仅展示不判定）。",
        "- `facts.metrics_scope`：批次判定面 —— `scope`（mode / task_id / task_ids / "
        "unknown_task_ids）、`per_task`（逐卡五项）、`summary`（跨卡 mean / median / p90 / "
        "max，缺值卡跳过、无值显式 `n/a` 不伪造 0）。",
        f"- 判定口径：`summary.{PHASE_GATE_STATISTIC}`（默认 max = 最差单卡；"
        "合法取值 mean / median / p90 / max）。",
        "- 批次范围选择（`scripts/efficiency_report.py`）：`--batch <source>`（任务注册表 "
        "source 精确匹配，含未开卡）、`--since <iso>`（首个事件 ≥ 该时刻的任务）、"
        "`--last <n>`（最近事件倒序取前 n 卡）；三者可组合，与 `--task-id` 互斥；"
        "空集 / 未知任务输出空行与显式 scope，不伪造 0。",
        "",
        "## 3. 批次决策结论行格式（运行时输出，不落盘）",
        "",
        "实时报表末尾输出两行机器可读结论（供批次决策引用）；下列缩进示例**不是**本文件的"
        "结论，改由 `scripts/efficiency_report.py` 在运行时给出：",
        "",
        "```",
        f"  {PHASE_GATE_KEY}: CONTINUE | PAUSE_NEXT_PHASE",
        f"  {PHASE_GATE_UNMET_KEY}: <未达标指标键，逗号分隔；全达标为 ->",
        "```",
        "",
        "> 判定规则：任一指标在 `summary.<statistic>` 口径下未达标（当前值未达目标值）⇒ "
        "`PAUSE_NEXT_PHASE`（**未达标则暂停下一 phase**，先查根因再继续堆功能，设计 §7）；"
        "全部达标 ⇒ `CONTINUE`。`n/a` = 事实缺值（如空批次 / 无 DONE verify 记录）："
        "不可判定，不计入未达标清单。",
        "",
    ]
    return "\n".join(lines)


def gen_efficiency_report_md() -> str:
    """效率对照报表生成物（幂等）：只落稳定面，实时值走 ``scripts/efficiency_report.py``。"""
    from orchd import facts as facts_mod

    return render_efficiency_doc(
        facts_mod.build_facts(ROOT / ".orchd", project_root=ROOT)
    )

def gen_limits_md() -> str:
    """策略阈值表（正文生成块）：真源 = :data:`orchd.policy.LIMITS`。

    块体与 ``policy show --markdown`` 同源（:func:`orchd.policy.render_markdown`），
    因此「文档里的阈值表」「命令输出」「注册表」三者恒等；
    ``tests/test_policy_limits.py`` 比对落盘块与注册表渲染（只断言内存渲染会漏掉
    落盘漂移）。块体约定同 :func:`gen_command_table_md`：以换行开头结尾。
    """
    from orchd import policy

    lines = [
        "> 生成物，勿手改：本表由 `orchd/policy/limits.py` 的 `LIMITS` 注册表单源生成，"
        "块外正文逐字节不动。",
        "> 重新生成：`python .orchd/__main__.py docs write --changed orchd/policy/limits.py`；",
        "> 同源命令输出：`python .orchd/__main__.py policy show --markdown`；"
        "自校验：`python .orchd/__main__.py policy check`。",
        "",
        policy.render_markdown(),
        "",
        "列口径：**默认** = 当前代码默认值（逐字搬移现状）；**硬上限** = 任务级 / 环境变量"
        "显式调高也不得越过的上界；**需 waiver** = 放宽须走豁免通道；"
        "**文档锚点** = 该阈值语义正文的出处（`policy check` 校验文件存在）。",
        "",
    ]
    return "\n" + "\n".join(lines)


GENERATORS = {
    "error-codes.md": gen_error_codes_md,
    "commands.md": gen_commands_md,
    "fields.md": gen_fields_md,
    "events.md": gen_events_md,
    "statemachine.md": gen_statemachine_md,
    "dependency-graph.md": gen_dependency_graph_md,
    "efficiency-report.md": gen_efficiency_report_md,
}


def write_docs(out_dir: str | pathlib.Path) -> list[str]:
    """把全部登记产物写到 ``out_dir``：逐产物原子写，单产物失败不中断其余。

    每份产物独立走 ``orchd.surface_writer.write_text_surface``（LF/尾换行契约 +
    内容未变不写），落盘复用 ``orchd.ledger._write_text_atomic``（tmp + fsync +
    原子替换），因此崩溃窗口不会留下半截文件、生成物行尾恒为 LF。
    某份产物生成或写盘失败不阻断后续产物：先写完全部可写的，再把失败聚合为
    ``RuntimeError`` 抛出（调用方据此非零退出，而不是静默丢产物）。
    """
    out = pathlib.Path(out_dir)
    out.mkdir(parents=True, exist_ok=True)
    written: list[str] = []
    errors: list[str] = []
    for filename, func in GENERATORS.items():
        try:
            text = func()
            write_text_surface(out / filename, text, writer=_write_text_atomic)
        except Exception as exc:  # noqa: BLE001 - 单产物失败不中断其余
            errors.append(f"{filename}: {type(exc).__name__}: {exc}")
            continue
        written.append(filename)
    if errors:
        raise RuntimeError("write_docs 部分产物失败: " + "; ".join(errors))
    return written


def main(argv: list[str]) -> int:
    if len(argv) != 3 or argv[1] != "--write":
        print("usage: gen_contract_docs.py --write <out_dir>", file=sys.stderr)
        return 2
    write_docs(argv[2])
    return 0
