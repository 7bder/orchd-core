"""orchd/features/manifest.py — 特性清单单一真源（task-feature-manifest）。

登记引擎的**特性面**：每个特性声明它覆盖的 orchd 顶层模块、CLI 顶层命令、宿主产物
路径与宿主行为（full / degraded / unsupported）；不属于任何宿主特性的引擎内部件以
``ENGINE_ONLY_MODULES`` / ``ENGINE_ONLY_COMMANDS`` 显式声明。两项门禁语义：

- **全覆盖**：``check`` 要求每个 orchd 顶层模块与 CLI 顶层命令映射到某特性或
  engine_only 声明——新增未登记模块/命令即失败（AC1）；反向的 stale 声明
  （清单里的名字已不在现网）同样失败，防清单漂移成死账。
- **加法式演进**：manifest 带版本字段（:data:`FEATURE_MANIFEST_VERSION`，正整数），
  新增特性/字段只增不改语义；结构自检见 :func:`validate_manifest`。

模块宇宙口径：orchd 包**顶层**可导入单元（含 ``__main__``，不含 ``__init__``），
与 ``orchd.subdomain_census`` 的两级决策单元同粒度；命令宇宙 = ``orchd.cli.manifest``
登记的顶层命令。两侧宇宙均支持注入（测试造未登记名字用），缺省取现网真值。
"""

from __future__ import annotations

from dataclasses import dataclass, asdict
from pathlib import Path
from typing import Sequence

import orchd

__all__ = (
    "ENGINE_ONLY_COMMANDS",
    "ENGINE_ONLY_MODULES",
    "FEATURES",
    "FEATURE_MANIFEST_VERSION",
    "Feature",
    "HOST_BEHAVIORS",
    "check",
    "discover_modules",
    "list_payload",
    "validate_manifest",
)

#: manifest schema 版本（加法式演进：新增字段/特性递增，不回填语义）。
FEATURE_MANIFEST_VERSION = 1

#: 宿主行为三档（H3 口径对齐 package_closure 三档能力判定）。
HOST_BEHAVIORS = ("full", "degraded", "unsupported")

_ID_CHARS_OK = set("abcdefghijklmnopqrstuvwxyz0123456789-")


@dataclass(frozen=True)
class Feature:
    """单条特性声明。

    Attributes:
        id: 稳定特性 id（kebab-case，``features list`` 输出与下游引用的锚点）。
        title: 人读标题。
        engine_modules: 覆盖的 orchd **顶层**模块/子包名（与模块宇宙同粒度）。
        cli_commands: 覆盖的 CLI 顶层命令名。一个命令可被多个特性声明（如
            ``done`` 同时是生命周期事件与审查交接触发点）；全覆盖只要求
            「每个命令 ≥ 1 条特性或 engine_only」，不要求唯一。
        host_artifacts: 宿主产物路径（相对宿主 ``.orchd/``，目录以 ``/`` 结尾）。
        host_behavior: 三档之一（:data:`HOST_BEHAVIORS`）。
        host_reason: degraded / unsupported 时必填的原因。
        host_alternative: degraded / unsupported 时必填的替代命令。
        acceptance: 验收用例指引（测试文件 glob / 门禁命令）。
    """

    id: str
    title: str
    engine_modules: tuple[str, ...] = ()
    cli_commands: tuple[str, ...] = ()
    host_artifacts: tuple[str, ...] = ()
    host_behavior: str = "full"
    host_reason: str = ""
    host_alternative: str = ""
    acceptance: tuple[str, ...] = ()


#: 特性清单——按引擎能力域分组，id 对齐 SKILL.md 纪律里的既有特性类词表
#（verify / review-lineage / identity / snapshot / handoff / changelog / migration /
# guards / docs），其余为按命令面登记的能力特性。
FEATURES: tuple[Feature, ...] = (
    Feature(
        id="task-lifecycle",
        title="任务分发闭环（request→claim→实现→done→review）与就绪池",
        engine_modules=("pool", "onboard", "packages", "registry", "registry_file",
                        "declare", "nogit", "facts", "report"),
        cli_commands=("request", "claim", "done", "pool", "status", "show", "retract",
                      "force-status", "merge-ack", "context-digest", "facts"),
        host_artifacts=("templates/", "schema/", "rules/session.md", "rules/git.md",
                        "docs/user-manual.md"),
        host_behavior="full",
        acceptance=("tests/test_pool.py", "tests/test_done.py",
                    "tests/test_worktree*.py",
                    "tests/contract/test_package_manifests.py"),
    ),
    Feature(
        id="review-lineage",
        title="两阶段审查（spec→code）与审查者 lineage 硬门（E016）",
        engine_modules=("review",),
        cli_commands=("review",),
        host_artifacts=("rules/review.md", "templates/spec-reviewer.md",
                        "templates/code-reviewer.md"),
        host_behavior="full",
        acceptance=("tests/test_review*.py",),
    ),
    Feature(
        id="handoff",
        title="done→review 审查交接（reviewer 会话 mint 与 review_handoff 交接）",
        engine_modules=(),
        cli_commands=("done",),
        host_artifacts=(),
        host_behavior="full",
        acceptance=("tests/test_review*.py", "tests/test_done.py"),
    ),
    Feature(
        id="identity",
        title="会话身份与指纹（session_token 派生、TTL、宿主对话码复合身份）",
        engine_modules=(),
        cli_commands=("session",),
        host_artifacts=("rules/session.md",),
        host_behavior="full",
        acceptance=("tests/test_session*.py",),
    ),
    Feature(
        id="verify",
        title="验证预算与门禁（定向 verify、全量基线、里程碑判据、子域普查守卫）",
        engine_modules=("verify", "milestone", "gate", "shared_entries",
                        "subdomain_census", "subpackage_guard"),
        cli_commands=("check", "milestone-check", "full-regression", "ci-record"),
        host_artifacts=("rules/verify.md",),
        host_behavior="degraded",
        host_reason="full-regression / ci-record 需引擎仓 tests/ 基线与远端 CI 证据面，宿主缺输入",
        host_alternative="doctor",
        acceptance=("tests/test_verify*.py", "tests/test_milestone*.py",
                    "tests/test_subdomain_census.py", "tests/test_subpackage_entry_guard.py"),
    ),
    Feature(
        id="snapshot",
        title="快照与声明增量（init 生成 / amend 补登 / validate 校验 / bootstrap 分解套件）",
        engine_modules=("split", "schema_policy", "spec"),
        cli_commands=("init", "amend", "validate", "bootstrap"),
        host_artifacts=("schema/", "templates/", "docs/decomposition-guide.md",
                        "skill-bootstrap.md"),
        host_behavior="full",
        acceptance=("tests/test_cli_init.py", "tests/test_spec_pkg.py",
                    "tests/test_split*.py"),
    ),
    Feature(
        id="changelog",
        title="共享落地面与 changelog 片段（fragments 交付 / assemble 汇总）",
        engine_modules=("surfaces", "surface_assembly", "surface_writer",
                        "surfaces_delta", "surfaces_delta_materialize"),
        cli_commands=("surfaces",),
        host_artifacts=("rules/surfaces.md",),
        host_behavior="full",
        acceptance=("tests/test_surfaces*.py", "tests/test_surface_assembly.py"),
    ),
    Feature(
        id="migration",
        title="定义归档、存储回滚与旧 lessons 搬迁",
        engine_modules=("migrate", "definition_archive"),
        cli_commands=("storage-rollback", "storage-recutover",
                      "ledger-compact", "master-archive", "layout-migrate"),
        host_artifacts=("schema/",),
        host_behavior="degraded",
        host_reason=("layout-migrate 面向多 worktree 容器布局（引擎仓并行开发），"
                     "宿主单树布局无需迁移"),
        host_alternative="master-archive",
        acceptance=("tests/test_storage*.py",),
    ),
    Feature(
        id="guards",
        title="宿主 guard 配置、只读检查与基线内核（init/check/update）",
        engine_modules=("guards", "coverage_baseline", "stable_refs"),
        cli_commands=("guards",),
        host_artifacts=("shared/guards.json", "rules/"),
        host_behavior="full",
        acceptance=("tests/test_host_guard_config.py", "tests/test_host_guard_baseline.py"),
    ),
    Feature(
        id="docs",
        title="契约文档产物清单与生成（docsgen、产物门禁、真源→镜像漂移闭环）",
        engine_modules=("docsgen", "docs_manifest", "contract_docs", "drift_closure"),
        cli_commands=("docs",),
        host_artifacts=("docs/decomposition-guide.md", "docs/user-manual.md",
                        "docs/runtime-spec.md"),
        host_behavior="full",
        acceptance=("tests/test_docs*.py", "tests/test_docs_manifest.py",
                    "tests/test_drift_closure.py"),
    ),
    Feature(
        id="deps-graph",
        title="依赖图真源（deps.json 五表、方向门禁、生成视图）",
        engine_modules=("deps",),
        cli_commands=("deps",),
        host_artifacts=("shared/deps.json", "docs/_generated/dependency-graph.md"),
        host_behavior="full",
        acceptance=("tests/test_deps_guards.py",
                    "tests/contract/test_dependency_direction.py"),
    ),
    Feature(
        id="design-bind",
        title="设计绑定（设计卡交付物、卡级 note/exception、引用绑定校验）",
        engine_modules=("design",),
        cli_commands=("design",),
        host_artifacts=(),
        host_behavior="degraded",
        host_reason="设计卡面（design/）属 engine-only 分发档，宿主根无 design/ 规划输入",
        host_alternative="idea propose",
        acceptance=("tests/test_design*.py",),
    ),
    Feature(
        id="draft-compile",
        title="任务卡草案诊断/编译（draft check 只读 / draft compile 内存编译）",
        engine_modules=("draft",),
        cli_commands=("draft",),
        host_artifacts=("proposals/",),
        host_behavior="full",
        acceptance=("tests/test_cli_contract.py", "tests/contract/test_intake_protocol.py"),
    ),
    Feature(
        id="policy-limits",
        title="策略阈值单一真源（policy show/check、放宽审批账 waive/waivers）",
        engine_modules=("policy",),
        cli_commands=("policy",),
        host_artifacts=(),
        host_behavior="full",
        acceptance=("tests/test_policy_limits.py",),
    ),
    Feature(
        id="ideas-ledger",
        title="IDEAS 台账（灵感 propose/confirm/close、ideas 盘点、roadmap 落地）",
        engine_modules=("ideas",),
        cli_commands=("idea", "ideas", "ideas-archive", "roadmap-land"),
        host_artifacts=("IDEAS.md",),
        host_behavior="full",
        acceptance=("tests/test_cli_ideas.py",),
    ),
    Feature(
        id="intake-pipeline",
        title="摄入管线（协议 v2：注册/分解/对账，仅用户指定触发）",
        engine_modules=("intake",),
        cli_commands=("intake",),
        host_artifacts=("rules/intake.md",),
        host_behavior="full",
        acceptance=("tests/test_intake*.py",),
    ),
    Feature(
        id="package-closure",
        title="分发闭包与宿主等价（C-CLOSURE 静态推导、三类缺口、仓角色判定）",
        engine_modules=("package_closure", "repo_role"),
        cli_commands=("package",),
        host_artifacts=("shared/package-plan.json",),
        host_behavior="full",
        acceptance=("tests/contract/test_host_parity.py",
                    "tests/contract/test_package_manifests.py",
                    "tests/test_repo_role.py"),
    ),
    Feature(
        id="release-channel",
        title="发版受管通道（release plan/run/status，PyPI 弃用走 tag 触发）",
        engine_modules=(),
        cli_commands=("release",),
        host_artifacts=(),
        host_behavior="unsupported",
        host_reason="发版通道需 release/ 包与 scripts/ 同步面（engine-only 档），宿主不随包分发",
        host_alternative="package closure --check",
        acceptance=("tests/test_release*.py",),
    ),
    Feature(
        id="line-sync",
        title="跨线回移通道（分线模型、线上下文、line-sync 回移）",
        engine_modules=("line", "line_ctx", "line_sync"),
        cli_commands=("line-sync",),
        host_artifacts=(),
        host_behavior="degraded",
        host_reason="跨线回移面向引擎仓多线并行开发，宿主单线无回移面",
        host_alternative="sync",
        acceptance=("tests/test_line*.py", "tests/test_line_sync*.py"),
    ),
    Feature(
        id="ledger-sync",
        title="账本跨设备同步（git 远端拉推、压缩、冲突对账）",
        engine_modules=("ledger_sync",),
        cli_commands=("sync",),
        host_artifacts=(),
        host_behavior="full",
        acceptance=("tests/test_ledger_sync*.py",),
    ),
    Feature(
        id="lesson-loop",
        title="经验回灌（lesson add/report/resolve、审查经验闭环）",
        engine_modules=("lessons",),
        cli_commands=("lesson",),
        host_artifacts=("skill-lesson.md",),
        host_behavior="full",
        acceptance=("tests/test_lessons*.py",),
    ),
    Feature(
        id="ops-recovery",
        title="诊断与恢复（doctor 完整性检测、watchdog 巡检、受管 git 写代理）",
        engine_modules=("doctor", "gitops", "gitops_ops", "worktree"),
        cli_commands=("doctor", "watchdog", "restore", "git", "ledger"),
        host_artifacts=("rules/recovery.md",),
        host_behavior="full",
        acceptance=("tests/test_doctor*.py", "tests/test_worktree*.py",
                    "tests/test_gitops*.py"),
    ),
    Feature(
        id="feature-manifest",
        title="特性清单真源（features list 稳定 id 全量声明 / features check 全覆盖门禁）",
        engine_modules=("features",),
        cli_commands=("features",),
        host_artifacts=(),
        host_behavior="full",
        acceptance=("tests/test_feature_manifest.py",),
    ),
)

#: engine_only 模块声明：引擎内部件，非宿主可操作特性（name → 理由）。
ENGINE_ONLY_MODULES: dict[str, str] = {
    "surface_role": "落地面角色默认值（宿主 opt-in 面判定），被 surfaces/diagnose/merge 消费",
    "__main__": "CLI 入口壳（python -m orchd），承载层",
    "cli": "CLI 路由框架（parser/envelope/skeleton/identity 等承载层）；子命令各自映射特性",
    "constants": "全局常量真源（环境变量名/上限），内部基座",
    "contracts": "纯数据契约（事件/状态常量），无独立行为面",
    "errors": "错误码与异常类型，内部基座",
    "guide": "引导文本域（guidance step 词表），引擎自指引",
    "ledger": "事件账本内核，被 task-lifecycle 等特性消费的基座",
    "lockfile": "文件锁原语（ExclusiveFileLock），内部基座",
    "names": "运行时资产名/目录名真源，内部基座",
    "parallel_face": "共享核心面与子域并行面，并发基座",
    "pysource": ("Python 源码读取原语（BOM/PEP 263 coding cookie），"
                 "deps/census/包契约扫描链共用基座"),
    "storage": "存储后端（file/sqlite），账本持久化基座",
    "subproc": "子进程封装，内部基座", "metrics": "派生度量内核（input_digest/compute），内部基座",
    "red_items": "红测项扫描（repo 内 pytest 收集），仅被 doctor/ops 诊断消费",
    "register_telemetry": "注册期遥测采样（本地计数器），无宿主可操作面",
    "shared_entries_coverage": "shared_entries 拆出的 plan 覆盖率计算叶域，内部基座",
    "surfaces_entries": "surfaces 拆出的条目/路径身份叶域，内部基座",
    "surfaces_fragments": "surfaces 拆出的片段渲染/校验/写盘叶域，内部基座",
    "surfaces_refresh": "surfaces 拆出的 SurfaceSpec 与刷新条目叶域，内部基座",
    "surfaces_validate": "surfaces 拆出的注册表加载/校验叶域，内部基座",
}

#: engine_only 命令声明：非宿主可操作特性的命令（name → 理由）。当前全部顶层
#: 命令均可映射到特性，登记面保留用于未来引擎仓专属命令。
ENGINE_ONLY_COMMANDS: dict[str, str] = {}


def _module_name_ok(name: str) -> bool:
    return name == "__main__" or (name.isidentifier() and not name.startswith("_"))


def _command_name_ok(name: str) -> bool:
    return bool(name) and name.replace("-", "").isalnum() and not name[0].isdigit()


def validate_manifest() -> list[str]:
    """manifest 结构自检（加法式演进的守门）。

    Returns:
        违规描述列表；空列表 = 结构合法。
    """
    issues: list[str] = []
    if not isinstance(FEATURE_MANIFEST_VERSION, int) or FEATURE_MANIFEST_VERSION < 1:
        issues.append(f"FEATURE_MANIFEST_VERSION 必须为正整数：{FEATURE_MANIFEST_VERSION!r}")
    seen_ids: set[str] = set()
    for feature in FEATURES:
        fid = feature.id
        if not fid or any(ch not in _ID_CHARS_OK for ch in fid):
            issues.append(f"{fid}: 特性 id 必须为 kebab-case（[a-z0-9-]）")
        if fid in seen_ids:
            issues.append(f"{fid}: 特性 id 重复")
        seen_ids.add(fid)
        if feature.host_behavior not in HOST_BEHAVIORS:
            issues.append(f"{fid}: host_behavior 必须取 {HOST_BEHAVIORS}，"
                          f"得 {feature.host_behavior!r}")
        if feature.host_behavior in ("degraded", "unsupported"):
            if not feature.host_reason:
                issues.append(f"{fid}: degraded/unsupported 必须给 host_reason")
            if not feature.host_alternative:
                issues.append(f"{fid}: degraded/unsupported 必须给 host_alternative")
        for module in feature.engine_modules:
            if not _module_name_ok(module):
                issues.append(f"{fid}: engine_modules 含非法顶层模块名 {module!r}")
        for command in feature.cli_commands:
            if not _command_name_ok(command):
                issues.append(f"{fid}: cli_commands 含非法命令名 {command!r}")
    for name in ENGINE_ONLY_MODULES:
        if not _module_name_ok(name):
            issues.append(f"ENGINE_ONLY_MODULES 含非法顶层模块名 {name!r}")
    for name in ENGINE_ONLY_COMMANDS:
        if not _command_name_ok(name):
            issues.append(f"ENGINE_ONLY_COMMANDS 含非法命令名 {name!r}")
    return issues


def discover_modules(root: Path | None = None) -> tuple[str, ...]:
    """现网模块宇宙：orchd 包顶层可导入单元（含 ``__main__``，不含 ``__init__``）。

    Args:
        root: orchd 包目录覆写（测试注入用）；缺省取当前解释器加载的 orchd 包。

    Returns:
        排序后的顶层单元名。
    """
    base = Path(root) if root is not None else Path(orchd.__file__).resolve().parent
    units: set[str] = set()
    for path in base.iterdir():
        if path.name in ("__init__.py", "__pycache__"):
            continue
        if path.is_dir() and (path / "__init__.py").is_file():
            units.add(path.name)
        elif path.is_file() and path.suffix == ".py":
            units.add(path.stem)
    return tuple(sorted(units))
def _live_command_names() -> tuple[str, ...]:
    """现网命令宇宙：cli.manifest 登记的顶层命令（延迟导入破环）。"""
    from orchd.cli.manifest import command_names
    return command_names()
def _coverage_issues(live: Sequence[str], mapped: Sequence[str],
                     engine_only: Sequence[str]) -> tuple[list[str], list[str]]:
    """双向对账：未登记（宇宙有名、清单无映射）与 stale（清单有名、宇宙已无）。"""
    live_set, mapped_set, only_set = set(live), set(mapped), set(engine_only)
    unmapped = sorted(live_set - mapped_set - only_set)
    unknown = sorted((mapped_set | only_set) - live_set)
    return unmapped, unknown
def check(modules: Sequence[str] | None = None,
          commands: Sequence[str] | None = None) -> dict:
    """特性清单全覆盖门禁（``features check`` 与未来 validate 面共用的纯函数）。
    Args:
        modules: 模块宇宙注入（测试造「新增未登记模块」用）；缺省取现网发现值。
        commands: 命令宇宙注入；缺省取 ``orchd.cli.manifest`` 登记表。
    Returns:
        ``{"ok", "manifest_version", "counts", "declared_degraded", "unmapped_modules",
        "unknown_modules", "unmapped_commands", "unknown_commands", "schema_issues"}``；
        ``ok=False`` 时任一缺口非空（新增未登记 = unmapped_*，清单 stale = unknown_*，
        结构违规 = schema_issues）；``declared_degraded`` 透出非 full 特性的
        原因与替代命令（门禁面可见性，不参与 ok 判定）。
    """
    live_modules = tuple(discover_modules()) if modules is None else tuple(modules)
    live_commands = tuple(_live_command_names()) if commands is None else tuple(commands)
    mapped_modules = tuple(m for f in FEATURES for m in f.engine_modules)
    mapped_commands = tuple(c for f in FEATURES for c in f.cli_commands)
    schema_issues = validate_manifest()
    unmapped_modules, unknown_modules = _coverage_issues(
        live_modules, mapped_modules, tuple(ENGINE_ONLY_MODULES))
    unmapped_commands, unknown_commands = _coverage_issues(
        live_commands, mapped_commands, tuple(ENGINE_ONLY_COMMANDS))
    # degraded/unsupported 的原因与替代命令在门禁面显式透出（task-host-parity-contract
    # AC2 的 status 可见性口径）：宿主不必翻清单源码即可知道哪些特性不可全量用、
    # 为什么、拿什么替代。
    declared_degraded = [
        {"id": feature.id, "host_behavior": feature.host_behavior,
         "host_reason": feature.host_reason, "host_alternative": feature.host_alternative}
        for feature in FEATURES if feature.host_behavior != "full"
    ]
    # engine-red-noise-closeout C3（设计 §7）：缺口须给「缺哪项 / 在哪登记 / 跑哪条
    # sync」的可操作报错，避免下一轮再靠人肉排查（与原返回字段并存，纯加法零回归）。
    remediation: list[str] = []
    for name in unmapped_modules:
        remediation.append(
            f"模块 {name} 未登记：加入 FEATURES[].engine_modules（宿主可操作特性）"
            f"或 ENGINE_ONLY_MODULES（引擎内部件并写理由），然后跑 "
            f"`python .orchd/__main__.py features check` 复核")
    for name in unmapped_commands:
        remediation.append(
            f"命令 {name} 未登记：加入 FEATURES[].cli_commands 或 ENGINE_ONLY_COMMANDS，"
            f"然后跑 `python .orchd/__main__.py features check` 复核")
    for name in unknown_modules + unknown_commands:
        remediation.append(
            f"声明 {name} 已 stale（现网不存在）：从 FEATURES/ENGINE_ONLY 移除或补回实现，"
            f"然后跑 `python .orchd/__main__.py features check` 复核")
    for issue in schema_issues:
        remediation.append(f"清单结构违规：{issue}；修正 FEATURES 声明后重跑 features check")
    return {
        "ok": not (unmapped_modules or unknown_modules or unmapped_commands
                   or unknown_commands or schema_issues),
        "remediation": remediation,
        "manifest_version": FEATURE_MANIFEST_VERSION,
        "counts": {
            "modules": len(live_modules),
            "commands": len(live_commands),
            "features": len(FEATURES),
            "engine_only_modules": len(ENGINE_ONLY_MODULES),
            "engine_only_commands": len(ENGINE_ONLY_COMMANDS),
        },
        "declared_degraded": declared_degraded,
        "unmapped_modules": unmapped_modules,
        "unknown_modules": unknown_modules,
        "unmapped_commands": unmapped_commands,
        "unknown_commands": unknown_commands,
        "schema_issues": schema_issues,
    }
def list_payload() -> dict:
    """``features list`` 载荷：稳定 id 全量特性 + engine_only 声明。"""
    return {
        "manifest_version": FEATURE_MANIFEST_VERSION,
        "features": [asdict(feature) for feature in FEATURES],
        "engine_only": {
            "modules": dict(ENGINE_ONLY_MODULES),
            "commands": dict(ENGINE_ONLY_COMMANDS),
        },
    }
