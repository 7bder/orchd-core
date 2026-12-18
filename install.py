#!/usr/bin/env python3
"""orchd 安装器：把 orchd-core 源码组装进宿主项目 .orchd/（纯标准库）。

发布模型 v3（task-121-installer）：orchd-core 是源码仓库，宿主项目通过本安装器
把 orchd-core 的引擎与资源"安装"到自身 .orchd/，形成自包含工作空间。

设计约束：
- 纯 Python 标准库（os / re / shutil / subprocess / argparse / json），无任何第三方依赖；
- 资源根 = 本脚本所在目录的父目录（orchd-core 源码根）；
- 安装器自身不依赖 orchd 引擎，也不依赖 .orchd/，可跨平台（Windows/macOS/Linux）运行；
- 首次安装：完整组装 .orchd/（vendored 引擎 + schema/templates/rules/docs + SKILL +
  零根入口 + 打包配置 + shared/proposals/IDEAS.md 工作区骨架 + 宿主根 ROADMAP.md），
  并按布局生成 .orchd/.gitignore 忽略契约（flat / container 等价），清 __pycache__；
  注意 ROADMAP.md 落宿主项目根（唯一源，不在 .orchd/）；
- 已存在时：无 --update/--force → 非零退出并明确提示；--update 就地升级（保留宿主
  shared/、_master.json、IDEAS/ROADMAP、ledger/checkpoint、session 锁）；
  --force 覆盖安装（重建 .orchd/，覆盖全部）；
- 任务 schema：1.7 只接受 v3；宿主 ``_master.json`` 缺席或 v3 正常，v1/v2 或非法
  版本在任何写盘之前非零拒绝且不改写宿主 master（不自动迁移、不补 definition_archive）；
- --agent：仅输出最终 JSON（installed/mode/host/orchd_dir/next），无交互提示。
- --client-pointers：默认关闭；开启时才写宿主根四个 agent 客户端一行指针文件
  （C-CLIENT-POINTERS@1），关闭时宿主根不新增任何文件。
- --cleanup：安装成功后删除克隆源目录（orchd-core/），实现无痕安装（仅当脚本位于
  克隆根且目录名为 orchd-core 时删除，主项目布局安全跳过）。

用法：
    python release/install.py <host> [--update] [--force] [--agent]
        [--client-pointers] [--cleanup]
"""
from __future__ import annotations

import argparse
import ast
import hashlib
import json
import os
import re
import shutil
import stat
import subprocess
import sys
from datetime import datetime, timezone
from pathlib import Path

# 最低支持 Python（与 pyproject requires-python 同步）：安装器与引擎均要求 >= 3.11。
# 安装路径不经由 pip（文档主路径为 `python orchd-core/install.py .`），requires-python
# 不约束此处 ⇒ 入口显式守卫，低于下限时给明确提示而非深层 SyntaxError
# （task-python311-floor-convergence-fix，L3）。
_MIN_PYTHON = (3, 11)


def _require_min_python(version_info: tuple[int, int, int] | None = None) -> None:
    """低于支持下限时向 stderr 输出中文提示并非零退出（安装路径无 pip 红线兜底）。

    为可单测，版本取 ``version_info`` 形参（默认 ``sys.version_info``）；安装器入口
    ``main()`` 不传参即按真实运行时版本守卫。
    """
    if version_info is None:
        version_info = sys.version_info
    if version_info < _MIN_PYTHON:
        sys.stderr.write(
            f"orchd 需要 Python >= {_MIN_PYTHON[0]}.{_MIN_PYTHON[1]}，"
            f"当前为 {version_info[0]}.{version_info[1]}。"
            "请升级 Python 后重试（安装器与引擎均要求 >= 3.11）。\n"
        )
        sys.exit(2)


# 资源根：本脚本所在目录的父目录（orchd-core 源码根）。
# 自适应两种布局：主项目内脚本位于 release/ 子目录（资源根在 parent.parent），
# 发布到 orchd-core 后脚本位于根目录（扁平布局，资源根即 parent）。
_SELF_DIR = Path(__file__).resolve().parent
RESOURCE_ROOT = _SELF_DIR if (_SELF_DIR / "orchd").is_dir() else _SELF_DIR.parent

# 组装进 .orchd/ 的内容清单
# （与 scripts/sync_orchd_core.sh / scripts/verify_release_self_contained.py 对齐）
ENGINE_DIR = RESOURCE_ROOT / "orchd"

# ── planned 集合单一真源（task-distribution-plan-truth，设计 §4.1）──────────────
# 唯一真源 = ``.orchd/shared/package-plan.json``：安装器只按该计划组装，宿主实际
# 收到的文件面 = 计划面。下面常量 **DEPRECATED（fallback-only）**：仅当计划文件缺失/
# 损坏/缺键时兜底，**勿再手工维护**——新增分发文件一律改 package-plan.json（一致性由
# ``tests/contract/test_release_self_contained.py`` 锁定，改一处即红）。
PACKAGE_PLAN_RELPATH = Path(".orchd") / "shared" / "package-plan.json"
#: planned 真源在宿主 ``.orchd/`` 下的相对路径（随包分发，供宿主闭包检查）。
PACKAGE_PLAN_SHARED_RELPATH = "shared/package-plan.json"
#: orchd-core 发布布局：同步脚本把**同一真源**归置到 core 根（core 根不重建
#: ``.orchd/``——v3 源码布局约束），安装器按此回落读取，不产生第二份维护面。
PACKAGE_PLAN_RELEASE_FILENAME = "package-plan.json"
# DEPRECATED（fallback-only）：真源见 PACKAGE_PLAN_RELPATH。
RESOURCE_DIRS = [("schema", "schema"), ("templates", "templates"), ("skill/rules", "rules")]
# DEPRECATED（fallback-only）：真源见 PACKAGE_PLAN_RELPATH。
RESOURCE_FILES = [
    ("docs", "decomposition-guide.md"),
    ("docs", "user-manual.md"),
    ("docs", "runtime-spec.md"),
    # task-host-inheritance-closeout-20261114：宿主继承矩阵文档随分发计划下发
    # （plan resource_files 与 deprecated 常量同批对齐，锁在 test_release_self_contained）。
    ("docs", "host-inheritance.md"),
]
# 运行时资源（非宿主继承文档，不进 package-plan 分档）：merge 物化必须在任务
# worktree 执行（E018），故 census 生成器须随发行版就位；同步脚本 CORE_FILES
# 必须同名登记，两侧由 test_release_self_contained / test_host_parity 锁定。
RUNTIME_FILES = [("scripts/file_census.py", "scripts/file_census.py")]
# DEPRECATED（fallback-only）：预生成契约文档快照（task-docsgen-gate）——安装器把六份
# 产物放进 <host>/.orchd/docs/_generated/，宿主 docs check 只读校验，不依赖运行时生成。
GENERATED_DOC_FILES = (
    "error-codes.md",
    "commands.md",
    "fields.md",
    "events.md",
    "statemachine.md",
    "dependency-graph.md",
)
# DEPRECATED（fallback-only）：真源见 PACKAGE_PLAN_RELPATH。
PACKAGING_FILES = ["pyproject.toml", "MANIFEST.in", "LICENSE", ".gitignore"]
# 外置 SKILL 文档（task-distribution-plan-truth）：shipped ``SKILL.md`` 第 15/91 行
# 相对链接指向它们，必须随 SKILL.md 落 ``.orchd/`` 同级，否则宿主首步引导即死链。
# DEPRECATED（fallback-only）：真源见 PACKAGE_PLAN_RELPATH。
SKILL_FILES = ["skill-bootstrap.md", "skill-lesson.md"]
# 安装器生成的工作区文档（宿主用户数据，--update 保留；不计入 shipped 所有权清单）。
# DEPRECATED（fallback-only）：真源见 PACKAGE_PLAN_RELPATH。
WORKSPACE_DOC_FILES = ["IDEAS.md"]
# SKILL / 零根入口归置 .orchd/（task-12-workspace-docs）；兼容 orchd-core skill/ 与旧根布局
SKILL_CANDIDATES = [
    RESOURCE_ROOT / "skill" / "SKILL.md",   # orchd-core 发布版 skill/ 子目录
    RESOURCE_ROOT / ".orchd" / "SKILL.md",  # 主项目布局
    RESOURCE_ROOT / "SKILL.md",             # 旧扁平布局
]
LAUNCHER_CANDIDATES = [RESOURCE_ROOT / ".orchd" / "__main__.py", RESOURCE_ROOT / "__main__.py"]

#: 默认设计分级策略（design §5.7 / 宿主继承 §11.2）。
#: 安装时**仅在宿主缺失** ``.orchd/shared/design.json`` 时落盘；``--update`` 保留宿主
#: 已有策略（宿主可改 design_dir / legacy_roots / naming / enforce）；``--force`` 属
#: 显式销毁语义，会重建 ``.orchd/`` 并把策略重置为默认值。
#: 安装器刻意保持纯标准库（不反向 import 引擎包），故此处内嵌副本；与
#: ``orchd.design.policy.DEFAULT_POLICY`` 的等价性由
#: ``tests/contract/test_design_host_inheritance.py`` 锁定（改一处必须同步另一处）。
DESIGN_POLICY_RELPATH = "shared/design.json"
DEFAULT_DESIGN_POLICY: dict = {
    "schema": "orchd.design-policy/1",
    "design_dir": "design",
    "legacy_roots": ["docs"],
    "naming": "{design_id}.md",
    "allow_legacy_adopt": True,
    "enforce": "hard",
    "tiers": {
        "L1": {"max_files": 2, "max_modules": 1, "forbid_high_risk": True},
        "L2": {"max_files": 8, "max_modules": 2, "forbid_high_risk": True},
        "L3": {"min_files": 9, "min_modules": 3, "any_high_risk": True,
               "cross_package": True},
    },
    "high_risk_flags": [
        "state_machine",
        "cli_contract",
        "lock_protocol",
        "migration",
        "data_loss",
        "security",
        "host_contract",
        "public_api",
        "generated_surface",
    ],
    "review": {
        "L1": ["code_review"],
        "L2": ["design_check", "owner_confirm"],
        "L3": ["design_check", "independent_design_review"],
    },
    "gates": {"register": "hard", "claim": "hard", "review": "hard",
              "done": "hard", "release": "hard"},
}


def _warn(message: str) -> None:
    """安装器非阻断告警（走 stderr；stdout 只留 ``--agent`` 的 JSON）。"""
    try:
        print(f"orchd ▸ [plan] {message}", file=sys.stderr)
    except OSError:
        pass


def _fallback_plan() -> dict:
    """由 deprecated 常量构造兜底计划（与 package-plan.json 同形，缺键时逐键兜底）。"""
    return {
        "schema_version": 1,
        "resource_dirs": [{"src": src, "dst": dst} for src, dst in RESOURCE_DIRS],
        "resource_files": [
            {"src": f"{sub}/{name}", "dst": f"docs/{name}"}
            for sub, name in RESOURCE_FILES
        ],
        "generated_doc_files": list(GENERATED_DOC_FILES),
        "packaging_files": list(PACKAGING_FILES),
        "skill_files": list(SKILL_FILES),
        "workspace_docs": list(WORKSPACE_DOC_FILES),
    }


def load_package_plan(root: Path | None = None) -> dict:
    """读 planned 单一真源；缺失/不可读/缺键时该部分回退 deprecated 常量（显式告警）。

    源布局候选：主项目 ``.orchd/shared/package-plan.json``（唯一真源）→ orchd-core
    发布布局根内 ``package-plan.json``（同步脚本归置的同一份，core 根不建 ``.orchd/``）。
    """
    base = RESOURCE_ROOT if root is None else Path(root)
    candidates = [base / PACKAGE_PLAN_RELPATH, base / PACKAGE_PLAN_RELEASE_FILENAME]
    path = next((candidate for candidate in candidates if candidate.is_file()), candidates[0])
    plan = _fallback_plan()
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError) as exc:
        _warn(f"package-plan 不可读，回退 deprecated 常量：{path}（{exc}）")
        return plan
    if not isinstance(data, dict):
        _warn(f"package-plan 非 JSON 对象，回退 deprecated 常量：{path}")
        return plan
    missing = [key for key in plan if not data.get(key)]
    if missing:
        _warn(f"package-plan 缺键 {missing}，这些键回退 deprecated 常量：{path}")
    plan.update({key: data[key] for key in plan if data.get(key)})
    _validate_package_plan(plan)
    return plan


def _plan_entries(plan: dict, key: str) -> list[tuple[str, str]]:
    """``[{src, dst}]`` → ``[(src, dst)]``（资源目录与单文件共用一种登记形态）。"""
    return [(str(entry["src"]), str(entry["dst"])) for entry in plan.get(key) or []]


def _safe_relative(value: str) -> Path:
    """Return a relative plan path or refuse absolute/UNC/drive/upward forms."""
    raw = value.replace("\\", "/")
    if (not raw or raw.startswith("/") or Path(value).is_absolute()
            or (len(raw) >= 2 and raw[1] == ":")
            or ".." in raw.split("/")):
        raise RuntimeError(f"安装计划包含不安全相对路径：{value!r}")
    return Path(raw)


def _validate_package_plan(plan: dict) -> None:
    """Validate every src/dst before an install or update writes anything."""
    root = RESOURCE_ROOT.resolve()
    for key in ("resource_dirs", "resource_files"):
        for src_name, dst_name in _plan_entries(plan, key):
            _safe_relative(src_name)
            _safe_relative(dst_name)
            source = (RESOURCE_ROOT / src_name).resolve()
            if not source.is_relative_to(root):
                raise RuntimeError(f"安装计划源路径越出发布资源：{src_name!r}")


def _plan_names(plan: dict, key: str) -> list[str]:
    """``[name]`` 形态的计划段（打包配置 / 生成物 / 外置 SKILL / 工作区文档）。"""
    return [str(name) for name in plan.get(key) or []]


def _find_first_skill(name: str) -> Path:
    """外置 SKILL 文档源：orchd-core(``skill/``) / 主项目(``.orchd/``) / 旧扁平(根)。"""
    return _find_first([
        RESOURCE_ROOT / "skill" / name,
        RESOURCE_ROOT / ".orchd" / name,
        RESOURCE_ROOT / name,
    ])

# 宿主用户数据（--update 时 .orchd/ 内保留，不覆盖）
# 注：ROADMAP.md 已落宿主项目根（不在 .orchd/），故 .orchd/ 用户数据集合不再含它。
_USER_PATHS = {
    "shared", "proposals", "_master.json", "IDEAS.md",
    "IDEAS-archive.md", "_ledger.jsonl", "_checkpoint.json", ".session.lock",
}

# 安装清单（task-installer-shipped-ownership）：记录安装器写入的 shipped 文件
# sha256，供 --update 判断宿主是否改过。位于 .orchd/ 直接条目，被生成的
# .orchd/.gitignore 的 `/*` 覆盖——不入宿主 git。
INSTALL_MANIFEST = ".install-manifest.json"

# shipped 文件所有权（task-installer-shipped-ownership）：
# - engine/rules/templates/SKILL/__main__/schema/docs 由安装器管理，--update 会覆盖；
#   宿主定制放 shared/（不覆盖）。
# - hooks（.githooks/）不随包：安装器只配置 core.hooksPath，不写 hook 内容。

# .orchd/.gitignore 契约（task-installer-layout-placement）：安装器按宿主布局生成。
# 源码根 .gitignore 的规则按「本文件位于 git 根」编写（.orchd/* + 豁免集），被
# PACKAGING_FILES 原样拷入 .orchd/ 后，模式相对 .orchd/ 解析 → `.orchd/*` 变成
# `.orchd/.orchd/*` 全部失效（container 布局下 .orchd/ROADMAP.md 被 roadmap-land
# 误提交入库即此因，IDEAS/ROADMAP/SKILL 的忽略契约整体断裂）。
# 故安装后覆写为**布局无关的相对规则**：忽略 .orchd/ 直接条目（/*），豁免需入库的
# 工作区文档与共享上下文。实测（git 2.x / flat + container 双布局）：ROADMAP 与
# 运行时被忽略，IDEAS / SKILL / shared / rules / _master.json / __main__.py 可入库。
_ORCHD_GITIGNORE = """\
# orchd 安装器生成（task-installer-layout-placement）：模式一律相对 .orchd/ 解析，
# 与宿主布局（flat / container）无关——勿按「位于 git 根」的写法改写。
# 契约：IDEAS / SKILL（含外置 skill-*.md） / shared / _master.json / rules 入库；
# ROADMAP 与运行时不入库。
/*
!/.gitignore
!/_master.json
!/shared/
!/IDEAS.md
!/IDEAS-archive.md
!/SKILL.md
!/skill-bootstrap.md
!/skill-lesson.md
!/__main__.py
!/rules/
!/VERSION
"""

# 工作区文档模板（安装即就位，免去宿主人工补建；已存在则不动，保护宿主内容）
_IDEAS_TEMPLATE = """\
# IDEAS

> 灵感池：讨论产生的灵感先由 `orchd idea propose` 记入 study（论证中），
> 人工 `orchd idea confirm` 后才进入摄入队列（pending）。
"""

_ROADMAP_TEMPLATE = """\
# ROADMAP

> 未来版本规划（宿主资产，纳入 git；ROADMAP 唯一源 = 宿主项目根，引擎不读 .orchd/ 内副本）：
> 新版本先 `orchd roadmap-land <版本>` 落地为 IDEAS study 条目（待用户 confirm 升 pending），
> 再走摄入注册为任务。
"""

# 宿主三文件骨架（task-installer-host-docs-skeleton）：CHANGELOG（已完成记录）与
# docs/system-design.md（架构与关键技术）随安装就位；已存在则不动，不做 git add
# （入库决定权在宿主，沿用 ROADMAP 既定口径：仅提示确认）。
_CHANGELOG_TEMPLATE = """\
# Changelog

All notable changes to this project will be documented in this file.

The format is based on [Keep a Changelog](https://keepachangelog.com/en/1.1.0/).

## [Unreleased]
"""

_SYSTEM_DESIGN_TEMPLATE = """\
# SystemDesign

> 系统架构与关键技术描述（宿主资产，纳入 git）。

## 架构总览

## 关键技术

## 决策记录
"""

_MODE_LABEL = {"install": "安装", "update": "升级", "force": "覆盖安装"}

# AGENTS.md 入口指针（安装器维护）：供"不扫隐藏目录、无 orchd skill"的
# 新 agent 在宿主根直接发现引擎入口 .orchd/SKILL.md。
# task-v163-host-installer-pointers（T14）：指针由单段散文升级为 7 行**契约卡**，
# 并改为 marker 区段就地升级——旧版单行指针条目不得重复追加，区段外内容零改写。
_AGENTS_START_MARKER = "<!-- orchd:"
_AGENTS_END_MARKER = "<!-- /orchd -->"
_AGENTS_POINTER = "\n".join((
    "<!-- orchd: agent 入口指针（由 orchd 安装器维护；保留该标记以免重复追加） -->",
    "1. 进场先跑 `python .orchd/__main__.py status`，按返回的 `guidance` / "
    "`next_action` 执行，不自己判断阶段。",
    "2. 任务流：`request` → `claim --confirm` → 实现/提交 → `done` → `review`；"
    "不绕过 claim，不手写 git 写操作。",
    "3. 只读 `guidance.read` 点名的规则文件（入口协议 `.orchd/SKILL.md`）；"
    "stdout 是 JSON，stderr 是给人看的。",
    "4. 六条红线：不破坏 git、不越界改文件、不伪造身份/自审、不提交前中断、"
    "不手改运行时状态、不绕过门禁。",
    "5. `E033` → `session start --adopt`；`exit_type` 不是 `exec-command` 时"
    "按提示停/等/报，不猜。",
    "6. 审查须由本会话 spawn 的独立 subagent 执行：`done` 的 `review_handoff` "
    "已含审查会话与 `prompt`，原样转交，缺交接即停报。",
    "7. 身份三条禁止：自铸 session token 自用、手设 `ORCHD_SESSION_ID`、"
    "复用他人 token；**无 subagent 能力即中断**（`retract` 后停止上报）。",
    "<!-- /orchd -->",
)) + "\n"

# 客户端指针契约 C-CLIENT-POINTERS@1（task-v163-host-installer-pointers，T14）。
# 四个常见 agent 客户端入口文件，内容 = 仓库根同名样例的**LF 规范形态**（逐字节）。
# 默认关闭：仅 --client-pointers 开启时落盘；关闭时宿主根不新增任何文件。
# 换行固定为 LF（write_bytes 写契约字节），避免 Windows 文本模式把 `\n` 翻成 CRLF
# 破坏"逐字节一致"；git autocrlf 的工作树 CRLF 形态由 git 决定，安装器不参与。
_CLIENT_POINTER_LINE = "先读 `.orchd/SKILL.md`（协议入口），按其中的 `guidance` 执行。\n"
_CLIENT_POINTER_SPECS: tuple[tuple[str, str], ...] = (
    ("CLAUDE.md", "@AGENTS.md\n\n" + _CLIENT_POINTER_LINE),
    ("GEMINI.md", _CLIENT_POINTER_LINE),
    (".github/copilot-instructions.md", _CLIENT_POINTER_LINE),
    (
        ".cursor/rules/orchd.mdc",
        "---\ndescription: orchd 协议入口（always apply）\nalwaysApply: true\n---\n\n"
        + _CLIENT_POINTER_LINE,
    ),
)


def _enable_utf8_stdio() -> None:
    """Windows 控制台按 GBK 解码 UTF-8 中文会乱码，强制 stdio 重配为 UTF-8。

    task-installer-hygiene（F5）：此前仅重配 stdout，stderr 的中文
    （inventory 提示 / roadmap 处置 / ERROR 行）仍乱码——双流同配
    （参照 orchd/cli/skeleton.py 双流模式）。
    """
    for stream in (sys.stdout, sys.stderr):
        try:
            stream.reconfigure(encoding="utf-8", errors="replace")
        except (AttributeError, ValueError, OSError):
            pass


def _shorten_list(items: list[str], limit: int = 10) -> str:
    """长清单截断为 top-N + 省略计数（task-installer-hygiene，F5）。

    参照 orchd/doctor.py [:10] + "..." 模式：人类可读输出只给前 N 个，
    全量数组仍保留在结构化返回里可审计——刷屏与可审计兼得。
    """
    if len(items) <= limit:
        return ", ".join(items)
    return ", ".join(items[:limit]) + f"...（等共 {len(items)} 个，全量见返回数组）"


def _find_first(candidates: list[Path]) -> Path:
    for p in candidates:
        if p.is_file():
            return p
    raise FileNotFoundError(f"缺失资源: {candidates[0]}")


def _resolve(src_name: str) -> Path:
    """解析资源源路径，兼容主项目(.orchd/rules)、orchd-core(skill/rules)与旧扁平(rules/)三种形态。"""
    p = RESOURCE_ROOT / src_name
    if src_name == "skill/rules":
        if not p.is_dir():
            p = RESOURCE_ROOT / ".orchd" / "rules"
        if not p.is_dir():
            p = RESOURCE_ROOT / "rules"
    return p


def _sync_tree(src: Path, dst: Path) -> None:
    """按计划面同步目录（task-installer-overwrite-safety）。

    旧的 ``_copy_tree`` 是「dst 存在即 rmtree 再整树拷贝」，宿主在 ``.orchd/rules``
    / ``templates`` / ``schema`` 里自建的文件会被静默删除且无备份、无报告。改为
    逐文件同步：

    - 源目录里的文件逐个写入（内容相同则跳过，避免无谓改写）；
    - 目录内**计划外**文件（宿主自加）原样保留；
    - ``__pycache__`` / ``*.pyc`` 不参与（可再生产物，并行门禁清理时会半路消失）。

    **只写不删**（task-installer-stale-prune）：本函数不再承担删除职责。旧实现在
    这里按 ``rel in planned and rel not in shipped`` 删除，但 ``planned`` 来自本次
    ``package-plan``、``shipped`` 来自同一份源，同版本同源使该条件只能命中「计划
    声明但源缺失」的破损分发；「上版有、本版从计划与源一并移除」恒假，陈旧文件
    永不清理。删除统一由 :func:`_prune_stale_shipped` 以上一版安装清单为基线执行。

    Args:
        src: 分发源目录。
        dst: 目标目录。
    """
    if not src.is_dir():
        return
    dst.mkdir(parents=True, exist_ok=True)
    source_root = src.resolve()
    target_root = dst.resolve()
    for path in src.rglob("*"):
        if not path.is_file() or "__pycache__" in path.parts or path.suffix == ".pyc":
            continue
        resolved_source = path.resolve()
        if not resolved_source.is_relative_to(source_root):
            raise RuntimeError(f"安装资源经符号链接越出发布目录：{path}")
        target = dst / path.relative_to(src)
        if not target.resolve().is_relative_to(target_root):
            raise RuntimeError(f"安装目标经符号链接越出目标目录：{target}")
        target.parent.mkdir(parents=True, exist_ok=True)
        if target.is_file() and target.read_bytes() == path.read_bytes():
            continue
        shutil.copy2(path, target)


def _clean_pycache(root: Path) -> None:
    for pyc in root.rglob("__pycache__"):
        shutil.rmtree(pyc, ignore_errors=True)


def _git_available(host: Path) -> bool:
    """宿主 git 是否可用（与旧 ``_git_ls_files`` 返回 None 的语义对齐）。

    判据本身不再读 git 索引，但需保留「非 git 宿主跳过盘点」的既有返回契约
    （``{"checked": False, "reason": "not_a_git_repo"}``），避免下游对
    inventory 结果形状的依赖被无声改变。
    """
    try:
        proc = subprocess.run(
            ["git", "-C", str(host), "rev-parse", "--git-dir"],
            capture_output=True, text=True, encoding="utf-8", errors="replace",
            timeout=10,
        )
    except (OSError, subprocess.SubprocessError):
        return False
    return proc.returncode == 0


def _check_engine_inventory(host: Path, orchd: Path) -> dict:
    """引擎资产自足性断言（task-installer-inventory-selfcontained）。

    历史（task-vendored-engine-integrity）：1.4.5 时 ``.orchd/.gitignore``（``/*`` +
    豁免集，不含 ``orchd/``）让升级新增的引擎文件落盘即被忽略，而 claim 建 worktree
    走 ``git worktree add`` 只带已跟踪文件 → 新 worktree 缺文件 → done 稳定 E999。
    当时的处置是断言「盘上引擎文件必须全部入库」。

    前提早已失效（task-installer-inventory-selfcontained）：worktree 生命周期改为
    整目录传播 ``orchd`` / ``schema`` / ``templates`` / ``scripts``（见
    ``orchd/worktree/lifecycle/engine.py`` 的 ``_WORKTREE_ASSET_DIRS`` 与
    create/reuse/recreate 三条路径），引擎是否入 git 与任务能否跑起来无关。
    旧判据在此前提下恒真报 393 条，且 container 分支要求 ``git add -f``——正好
    覆盖本仓自立的忽略契约，与同一函数 flat 分支的「切勿强行入库」自相矛盾。

    判据改为「claim 传播源自足性」：这四类资产在盘上齐备即可，不再读 git 索引。
    - 非 git 宿主（或 git 不可用）→ ``{"checked": False, "reason": "not_a_git_repo"}``；
    - 齐备 → ``{"checked": True, "missing": []}``；
    - 缺件 → ``warning=engine_assets_missing`` + ``missing``（不阻断：安装器此刻
      已写完盘，抛错只会得到与磁盘矛盾的 ``installed: false``）。
    """
    if not _git_available(host):
        return {"checked": False, "reason": "not_a_git_repo"}
    missing: list[str] = []
    for rel in ("orchd/__init__.py", "scripts/file_census.py",
                "schema/v3/_master.schema.json"):
        if not (orchd / rel).is_file():
            missing.append(f".orchd/{rel}")
    templates = orchd / "templates"
    if not templates.is_dir() or not any(templates.glob("*-reviewer.md")):
        missing.append(".orchd/templates/*-reviewer.md")
    if not missing:
        return {"checked": True, "missing": []}
    hint = (
        "引擎传播资产不齐，任务 worktree 会缺失运行资源。"
        "请重新执行安装器（orchd install . --update --force）补齐：%s"
        % _shorten_list(missing)
    )
    try:
        print(f"orchd ▸ [inventory] 提示：{hint}", file=sys.stderr)
    except OSError:
        pass
    return {"checked": True, "missing": missing,
            "warning": "engine_assets_missing", "hint": hint}


def _copy_asset(src: Path, dst: Path) -> None:
    """逐文件拷贝资产；源与目标解析为同一文件时跳过（main 自托管布局源==宿主）。

    RESOURCE_ROOT == host 根时，SKILL.md / 外置 skill 文档 / __main__.py /
    shared/package-plan.json 的候选源就是 .orchd/ 下已被写好的同一文件：
    shutil.copy2 对同文件在 Windows 抛 WinError 32、POSIX 抛 SameFileError。
    同路径无需拷贝，直接跳过；不同路径保持原 copy2 语义。
    """
    try:
        if src.resolve() == dst.resolve():
            return
    except OSError:
        pass
    shutil.copy2(src, dst)


def _copy_generated_docs(orchd: Path, plan: dict) -> list[str]:
    """把预生成契约文档快照放进 ``<host>/.orchd/docs/_generated/``（名单见计划）。"""
    src = RESOURCE_ROOT / "docs" / "_generated"
    dst = orchd / "docs" / "_generated"
    dst.mkdir(parents=True, exist_ok=True)
    copied: list[str] = []
    for name in _plan_names(plan, "generated_doc_files"):
        _copy_asset(src / name, dst / name)
        copied.append(name)
    return copied


def _assemble_assets(orchd: Path, plan: dict | None = None) -> None:
    """组装分发资产（首次安装 / --update / --force 共用；内容面 = package-plan）。"""
    plan = load_package_plan() if plan is None else plan
    (orchd / "docs").mkdir(parents=True, exist_ok=True)

    # vendored 只读引擎（按计划面同步：宿主在 .orchd/ 内自加的文件不被删）
    _sync_tree(ENGINE_DIR, orchd / "orchd")
    # census 生成器：merge 物化必须在任务 worktree 执行（E018），生成器须随安装
    # 就位；只装这一个文件，不整目录复制 scripts/（其余为发布侧脚本，宿主不需要）。
    # 运行时资源（census 生成器等）：不整目录复制 scripts/，只按清单逐文件安装。
    # 最小/部分源码布局（测试夹具、源码子集）允许缺件并跳过；发行版完整性由
    # release CORE_FILES 与 scripts/verify_release_self_contained.py 门禁兜底。
    for src_name, dst_name in RUNTIME_FILES:
        src_path = RESOURCE_ROOT / src_name
        if not src_path.is_file():
            continue
        target = orchd / dst_name
        target.parent.mkdir(parents=True, exist_ok=True)
        _copy_asset(src_path, target)
    # schema / templates / rules 资源
    for src_name, dst_name in _plan_entries(plan, "resource_dirs"):
        target = _contained_path(orchd, dst_name)
        if target is None:
            raise RuntimeError(f"安装目标越出 .orchd：{dst_name!r}")
        _sync_tree(_resolve(src_name), target)
    # docs/ 单文档（计划里的 dst 即安装后相对路径）
    for src_name, dst_name in _plan_entries(plan, "resource_files"):
        target = _contained_path(orchd, dst_name)
        if target is None:
            raise RuntimeError(f"安装目标越出 .orchd：{dst_name!r}")
        target.parent.mkdir(parents=True, exist_ok=True)
        _copy_asset(RESOURCE_ROOT / src_name, target)
    # 契约文档预生成快照（宿主 docs check 只读校验）
    _copy_generated_docs(orchd, plan)
    # 打包配置（.gitignore 为源码根形态，随后由 _write_orchd_gitignore 规范为
    # .orchd/ 相对规则——拷贝保持包一致性，覆写修正布局错位）
    for name in _plan_names(plan, "packaging_files"):
        _copy_asset(RESOURCE_ROOT / name, orchd / name)
    # SKILL + 外置 SKILL 文档 + 零根入口。外置文档缺失只告警不中断：安装器要兼容
    # 部分源码布局/测试桩；「必须随包」由发布门（同步脚本 required 校验 + 宿主实跑
    # 闭包门）阻断，不在安装期把旧宿主升级一并打死。
    _copy_asset(_find_first(SKILL_CANDIDATES), orchd / "SKILL.md")
    for name in _plan_names(plan, "skill_files"):
        try:
            source = _find_first_skill(name)
        except FileNotFoundError:
            _warn(f"外置 SKILL 文档缺失，本次跳过（发布门会拦截）：{name}")
            continue
        _copy_asset(source, orchd / name)
    _copy_asset(_find_first(LAUNCHER_CANDIDATES), orchd / "__main__.py")
    # planned 真源随包落宿主 shared/（缺失时降级为不拷贝：老源树无 .orchd/shared 布局）
    plan_source = RESOURCE_ROOT / PACKAGE_PLAN_RELPATH
    if not plan_source.is_file():
        plan_source = RESOURCE_ROOT / PACKAGE_PLAN_RELEASE_FILENAME
    if plan_source.is_file():
        target = orchd / PACKAGE_PLAN_SHARED_RELPATH
        target.parent.mkdir(parents=True, exist_ok=True)
        _copy_asset(plan_source, target)

    _clean_pycache(orchd)
    # 文本资产统一 LF 落盘（task-installer-eol-ownership）：源树/分发副本可能带
    # CRLF，宿主侧与引擎生成物（恒 LF）混排会让「宿主改动」判定失真。
    _normalize_text_eol(orchd, _planned_relpaths(plan))


def _planned_relpaths(plan: dict | None = None) -> list[str]:
    """安装器将写入 ``.orchd/`` 的相对路径全集（内容面来自 package-plan）。

    用于两件事：``--update`` 覆盖前判断哪些 shipped 文件被宿主改过；安装完成后
    写清单记录 sha256。``__pycache__`` 不计入（组装后会被清理）。

    与 ``orchd.package_closure.planned_relpaths`` 是**同口径两份实现**（安装器刻意保持
    仅依赖 stdlib 以便独立分发，不反向 import 引擎包），逐路径等价性由
    ``tests/contract/test_host_parity.py`` 锁定；``extract_md_references`` /
    ``_strip_code_fences`` 同为该契约的发布侧副本，输出等价由同一用例矩阵锁定。
    """
    plan = load_package_plan() if plan is None else plan
    rels: list[str] = []

    def collect(src: Path, prefix: str) -> None:
        if not src.is_dir():
            return
        for path in src.rglob("*"):
            if path.is_file() and "__pycache__" not in path.parts:
                rels.append(f"{prefix}/{path.relative_to(src).as_posix()}")

    collect(ENGINE_DIR, "orchd")
    for src_name, dst_name in _plan_entries(plan, "resource_dirs"):
        collect(_resolve(src_name), dst_name)
    rels.extend(dst for _src, dst in _plan_entries(plan, "resource_files"))
    rels.extend(dst for _src, dst in RUNTIME_FILES)
    rels.extend(f"docs/_generated/{name}" for name in _plan_names(plan, "generated_doc_files"))
    rels.extend(_plan_names(plan, "packaging_files"))
    rels.extend(_plan_names(plan, "skill_files"))
    # planned 真源随包落 ``shared/``（宿主 ``package closure`` 依赖它做三档判定；
    # ``shared/`` 是宿主数据区，``--update`` 只覆盖本文件、保留其余宿主数据）。
    rels.extend(["SKILL.md", "__main__.py", "VERSION", PACKAGE_PLAN_SHARED_RELPATH])
    return sorted(set(rels))


def _closure_baseline_relpaths(plan: dict | None = None) -> list[str]:
    """I5 闭包基线 = planned ∪ 安装器生成的工作区文档（设计 §4.1/§4.2）。

    ``_planned_relpaths`` 是 shipped 所有权清单（``--update`` 按它判定宿主改动）；
    工作区文档（``IDEAS.md`` 等）由骨架生成且 ``--update`` 保留，故不入该清单，
    但 shipped 文档对它们的引用（如 SKILL.md 的 ``IDEAS.md``）仍属分发计划面。
    """
    plan = load_package_plan() if plan is None else plan
    return sorted(
        set(_planned_relpaths(plan)) | set(_plan_names(plan, "workspace_docs"))
    )


# ── 特性清单维度（task-installer-manifest-driven）────────────────────────────
# 安装器按特性清单（orchd/features/manifest.py）汇总宿主产物安装面：full 特性
# 产物必须齐全（缺件报 feature id + 期望路径并整体失败），degraded/unsupported
# 仅汇总透出。清单读取走 **ast 字面量提取**（与 ``_planned_relpaths`` 同策略：
# 安装器不 import 引擎包，等价性由 tests/contract/test_installer_manifest.py
# 与导入形态锁定），宿主行为三档与宿主产物路径以清单声明为唯一真源。

FEATURES_MODULE_RELPATH = Path("orchd") / "features" / "manifest.py"

#: 宿主运行时供给的产物（首次安装后由引擎命令按需生成，不算安装缺件）：
#: guards 配置 / deps 配置由 ``guards init`` / ``deps init`` 生成，
#: proposals 由 draft compile / init 建立。
FEATURE_RUNTIME_PROVIDED: tuple[str, ...] = (
    "shared/guards.json",
    "shared/deps.json",
    "proposals/",
)


def _is_runtime_provided(artifact: str) -> bool:
    """特性产物是否由宿主运行时供给（安装期不要求存在）。"""
    key = artifact.strip().replace("\\", "/")
    for item in FEATURE_RUNTIME_PROVIDED:
        base = item.rstrip("/")
        if key == base or (item.endswith("/") and key.startswith(base + "/")):
            return True
    return False


def _load_feature_manifest(source_root: Path | None = None) -> dict:
    """ast 提取特性清单（不执行模块代码、不 import 引擎包）。

    ``orchd/features/manifest.py`` 的 ``FEATURES`` 元组全部由
    ``Feature(<字面量 kwargs>)`` 调用构成，``FEATURE_MANIFEST_VERSION`` 与
    ``ENGINE_ONLY_MODULES`` 为字面量赋值——ast 定位模块级 Assign 后逐节点
    ``ast.literal_eval``。与 ``orchd.features`` 导入形态的等价性由
    ``tests/contract/test_installer_manifest.py`` 锁定。

    Returns:
        ``{"version": int, "features": [dict...], "engine_only_modules": dict}``；
        源文件缺失或解析失败时 ``features`` 为空列表（安装摘要随之降级为
        ``manifest_available=false``，不静默伪装成「无特性」）。
    """
    root = Path(source_root) if source_root is not None else RESOURCE_ROOT
    module_path = root / FEATURES_MODULE_RELPATH
    empty = {"version": 0, "features": [], "engine_only_modules": {},
             "manifest_available": False, "manifest_path": str(module_path)}
    try:
        tree = ast.parse(module_path.read_text(encoding="utf-8", errors="replace"))
    except (OSError, SyntaxError):
        return empty
    version = 0
    engine_only: dict = {}
    features: list[dict] = []
    fields = {"id", "title", "engine_modules", "cli_commands", "host_artifacts",
              "host_behavior", "host_reason", "host_alternative", "acceptance"}
    try:
        for node in tree.body:
            # 兼容两种形态：FEATURE_MANIFEST_VERSION = 1（Assign）与
            # FEATURES: tuple[Feature, ...] = (...)（AnnAssign 带注解赋值）。
            if isinstance(node, ast.Assign):
                names = {t.id for t in node.targets if isinstance(t, ast.Name)}
            elif isinstance(node, ast.AnnAssign) and isinstance(node.target, ast.Name):
                names = {node.target.id}
            else:
                continue
            if "FEATURE_MANIFEST_VERSION" in names:
                version = int(ast.literal_eval(node.value))
            elif "ENGINE_ONLY_MODULES" in names:
                engine_only = ast.literal_eval(node.value)
            elif "FEATURES" in names and isinstance(node.value, (ast.Tuple, ast.List)):
                for elt in node.value.elts:
                    if not isinstance(elt, ast.Call):
                        continue
                    record = {}
                    for kw in elt.keywords:
                        if kw.arg in fields:
                            record[kw.arg] = ast.literal_eval(kw.value)
                    if record.get("id"):
                        # 与 Feature 数据类缺省值对齐（源码省略的 kwargs 取默认）。
                        record.setdefault("title", "")
                        for tuple_field in ("engine_modules", "cli_commands",
                                            "host_artifacts", "acceptance"):
                            record.setdefault(tuple_field, ())
                        record.setdefault("host_behavior", "full")
                        record.setdefault("host_reason", "")
                        record.setdefault("host_alternative", "")
                        features.append(record)
    except (ValueError, TypeError):
        return empty
    return {"version": version, "features": features,
            "engine_only_modules": engine_only,
            "manifest_available": True, "manifest_path": str(module_path)}


def _artifact_installed(orchd: Path, artifact: str) -> bool:
    """宿主 ``.orchd/`` 内产物是否就位（文件精确存在；目录以非空判定）。"""
    target = orchd / artifact
    if target.is_file():
        return True
    if artifact.endswith("/") and target.is_dir():
        return any(target.iterdir())
    return False


def _feature_install_summary(orchd: Path, source_root: Path | None = None) -> dict:
    """按特性清单汇总宿主产物安装面（安装摘要与 ``.install-manifest.json`` 共源）。

    full 特性的静态产物缺失即 ``ok=false`` 并逐条给出 ``feature id + 期望路径``；
    运行时供给产物（:data:`FEATURE_RUNTIME_PROVIDED`）标记 ``runtime``，不算缺件；
    degraded/unsupported 仅透出声明（其产物本就缺省或有替代命令）。
    """
    manifest = _load_feature_manifest(source_root)
    features: list[dict] = []
    missing: list[dict] = []
    counts = {"full": 0, "degraded": 0, "unsupported": 0}
    for feature in manifest["features"]:
        behavior = str(feature.get("host_behavior") or "full")
        counts[behavior] = counts.get(behavior, 0) + 1
        artifacts: list[dict] = []
        feature_missing: list[str] = []
        for artifact in feature.get("host_artifacts") or []:
            key = str(artifact).strip().replace("\\", "/")
            if _is_runtime_provided(key):
                status = "runtime"
            elif _artifact_installed(orchd, key):
                status = "installed"
            else:
                status = "missing"
                feature_missing.append(key)
                missing.append({"feature": feature["id"], "path": key,
                                "behavior": behavior})
            artifacts.append({"path": key, "status": status})
        features.append({
            "id": feature["id"],
            "title": feature.get("title", ""),
            "host_behavior": behavior,
            "host_reason": feature.get("host_reason", ""),
            "host_alternative": feature.get("host_alternative", ""),
            "artifacts": artifacts,
            "missing": feature_missing,
        })
    return {
        "manifest_available": manifest["manifest_available"],
        "manifest_version": manifest["version"],
        "counts": counts,
        "ok": manifest["manifest_available"] and not missing,
        "missing": missing,
        "features": features,
        "engine_only_modules": manifest["engine_only_modules"],
    }


# ── sync 装配清单不漂移校验（task-installer-manifest-driven）─────────────────
# scripts/sync_orchd_core.sh 的 CORE_FILES / CORE_DIRS / CORE_DOCS 是发行版组装
# 清单；特性清单里每个「随包分发」的宿主产物都必须被它覆盖（运行时供给产物除外，
# 它们由安装器骨架或宿主引擎命令生成）。校验入口 = ``install.py --check-manifest``
# （只读），sync 脚本以 ``--check-manifest`` 转调本实现，测试对两侧同时锁定。

#: 宿主 ``.orchd/`` 相对路径 → orchd-core 源码根相对路径的映射规则
#: （与 sync_orchd_core.sh 的 CORE_* 装配目标一一对应）。
_CORE_REMAP_DIRS = {"rules": "skill/rules"}
_CORE_REMAP_FILES = {
    "skill-bootstrap.md": "skill/skill-bootstrap.md",
    "skill-lesson.md": "skill/skill-lesson.md",
    "SKILL.md": "skill/SKILL.md",
    "shared/package-plan.json": "package-plan.json",
}


def _artifact_to_core_rel(artifact: str) -> str | None:
    """特性产物 → orchd-core 根内期望路径；``None`` = 非随包产物（运行时供给）。"""
    key = artifact.strip().replace("\\", "/")
    if _is_runtime_provided(key) or key == "IDEAS.md":
        # IDEAS.md 由安装器骨架模板生成（--update 保留宿主内容），不随包装配。
        return None
    for prefix, dst in _CORE_REMAP_DIRS.items():
        if key == prefix or key.startswith(prefix + "/"):
            return dst + key[len(prefix):]
    if key in _CORE_REMAP_FILES:
        return _CORE_REMAP_FILES[key]
    if key.startswith(("templates/", "schema/", "docs/")):
        return key
    if "/" not in key:
        # 顶层单文件（如 VERSION）：发行版根同名下发。
        return key
    return None


_ARRAY_RES = {
    "CORE_FILES": re.compile(r"declare -a CORE_FILES=\((.*?)\n\)", re.S),
    "CORE_DIRS": re.compile(r"declare -a CORE_DIRS=\((.*?)\n\)", re.S),
    "CORE_DOCS": re.compile(r"declare -a CORE_DOCS=\((.*?)\n\)", re.S),
}
_ARRAY_ITEM_RE = re.compile(r'"([^"\n]+)"')


def _parse_core_arrays(script_text: str) -> dict[str, list[str]]:
    """从 sync 脚本文本提取三个装配清单（引号项；行内 # 注释天然被引号匹配排除）。"""
    out: dict[str, list[str]] = {}
    for name, pattern in _ARRAY_RES.items():
        match = pattern.search(script_text)
        out[name] = _ARRAY_ITEM_RE.findall(match.group(1)) if match else []
    return out


def _engine_version_for_report() -> str:
    """引擎版本（清单报告追溯用；1.7 优先读发行源 VERSION 收据）。

    依次尝试源码根/``.orchd`` 的 VERSION 收据 → pip 元数据 → dev 标记，不抛异常。
    """
    for candidate in (RESOURCE_ROOT / "VERSION", RESOURCE_ROOT / ".orchd" / "VERSION"):
        try:
            text = candidate.read_text(encoding="utf-8").strip()
        except OSError:
            continue
        if text:
            return text
    return "0.0.0.dev0"


def _check_core_manifest(script_path: Path | None = None) -> dict:
    """装配清单 vs 特性清单不漂移校验（只读，``--check-manifest``）。

    Returns:
        ``{"ok", "script", "arrays": {...}, "covered": [...], "uncovered": [
        {"feature", "artifact", "expected_core_path"}...], "manifest_version"}``；
        uncovered 非空即 ``ok=false``（新增特性产物未进装配清单）。
    """
    path = Path(script_path) if script_path is not None \
        else RESOURCE_ROOT / "scripts" / "sync_orchd_core.sh"
    manifest = _load_feature_manifest()
    arrays = _parse_core_arrays(path.read_text(encoding="utf-8", errors="replace"))
    covered_files: set[str] = set()
    covered_dirs: list[str] = []
    for item in arrays["CORE_FILES"]:
        dst = item.split(":")[-1] if ":" in item else item
        covered_files.add(dst.strip())
    for item in arrays["CORE_DIRS"]:
        dst = item.split(":")[-1] if ":" in item else item
        covered_dirs.append(dst.strip().rstrip("/"))
    for item in arrays["CORE_DOCS"]:
        covered_files.add(item.strip())
    uncovered: list[dict] = []
    covered: list[dict] = []
    for feature in manifest["features"]:
        for artifact in feature.get("host_artifacts") or []:
            key = str(artifact).strip().replace("\\", "/")
            core_rel = _artifact_to_core_rel(key)
            if core_rel is None:
                continue
            if core_rel.endswith("/") or key.endswith("/"):
                base = core_rel.rstrip("/")
                is_covered = any(prefix == base or base.startswith(prefix + "/")
                                 for prefix in covered_dirs)
            else:
                is_covered = core_rel in covered_files or any(
                    core_rel.startswith(prefix + "/") for prefix in covered_dirs)
            entry = {"feature": feature["id"], "artifact": key,
                     "expected_core_path": core_rel}
            (covered if is_covered else uncovered).append(entry)
    return {
        "ok": manifest["manifest_available"] and not uncovered,
        "script": str(path),
        "engine_version": _engine_version_for_report(),
        "manifest_available": manifest["manifest_available"],
        "manifest_version": manifest["version"],
        "arrays": {name: len(items) for name, items in arrays.items()},
        "covered": covered,
        "uncovered": uncovered,
    }


#: ``.md`` 引用提取契约（设计 §4.2）：markdown 链接 + 正文裸提及两形态。
_MD_LINK_RE = re.compile(r"(?<!!)\[[^\]]*\]\(\s*([^)\s]+?)\s*\)")
_MD_BARE_RE = re.compile(r"(?<![\w/])([A-Za-z0-9._-]+(?:/[A-Za-z0-9._-]+)*\.md)\b")
_MD_FENCE_RE = re.compile(r"^\s*(`{3,}|~{3,})")
#: §4.2 排除形态：外链与纯锚点不计引用。
_MD_EXTERNAL_PREFIXES = ("http://", "https://", "mailto:", "//", "#")


def _strip_code_fences(text: str) -> str:
    """去掉代码围栏内区段（§4.2 排除项：围栏里的示例路径不计引用）。"""
    kept: list[str] = []
    fence: str | None = None
    for line in text.splitlines():
        match = _MD_FENCE_RE.match(line)
        if match:
            marker = match.group(1)[0]
            if fence is None:
                fence = marker
                continue
            if fence == marker:
                fence = None
                continue
        if fence is None:
            kept.append(line)
    return "\n".join(kept)


def extract_md_references(text: str) -> list[tuple[str, str]]:
    """按 §4.2 提取 ``.md`` 引用：``[(形态, 原始引用)]``，形态 ∈ {``link``, ``bare``}。

    裸提及在**摘掉链接语法与外链残片后**的正文上提取：同一 token 既是链接目标又被
    正文提到时不重复计入，外链 URL 的尾段（``example.com/a.md``）也不会被误计。
    """
    body = _strip_code_fences(text)
    refs = [("link", m.group(1)) for m in _MD_LINK_RE.finditer(body)]
    bare_body = re.sub(r"!?\[[^\]]*\]\([^)]*\)", " ", body)
    bare_body = re.sub(r"(?:https?|ftp)://\S+", " ", bare_body)
    refs += [("bare", m.group(1)) for m in _MD_BARE_RE.finditer(bare_body)]
    return [
        (form, ref)
        for form, ref in refs
        if not ref.startswith(_MD_EXTERNAL_PREFIXES)
    ]


def md_reference_closure(
    tree_root: Path, files: list[str], baseline: set[str],
) -> dict:
    """shipped ``.md`` 相对引用闭包 ⊆ planned（设计 §4.2 / I5）。

    - 基址 = **文件自身所在目录**（§4.2 基址规则；如 ``SKILL.md`` 的
      ``skill-bootstrap.md`` → 同目录 ``skill-bootstrap.md``）；
    - ``link`` 形态：目标必须存在，缺失即死链（无豁免）；
    - ``bare`` 形态：仅当 token 解析为树内**已存在**文件时才计为引用（§4.2 条件形态），
      未命中只计数不判红（prose 噪声）；
    - 目标逃出 ``tree_root``（``../`` 越界到宿主/仓库根）→ ``external``，不计入闭包；
    - 命中树内的目标必须在 ``baseline``（planned）内，否则 ``unplanned``。
    """
    root = Path(tree_root).resolve()
    allowed = {str(p).replace("\\", "/").removeprefix("./") for p in baseline}
    dead: list[dict] = []
    unplanned: list[dict] = []
    external: list[dict] = []
    unresolved_bare = 0
    resolved = 0
    for rel in files:
        path = root / rel
        for form, ref in extract_md_references(path.read_text(encoding="utf-8")):
            target = path.parent / ref.split("#", 1)[0]
            try:
                target_rel = target.resolve().relative_to(root).as_posix()
            except (ValueError, OSError):
                external.append({"file": rel, "form": form, "ref": ref})
                continue
            if not target.is_file():
                if form == "link":
                    dead.append({"file": rel, "ref": ref, "target": target_rel})
                else:
                    unresolved_bare += 1
                continue
            resolved += 1
            if target_rel not in allowed:
                unplanned.append({"file": rel, "ref": ref, "target": target_rel})
    return {
        "ok": not dead and not unplanned,
        "files": len(files),
        "resolved": resolved,
        "dead": dead,
        "unplanned": unplanned,
        "external": external,
        "unresolved_bare": unresolved_bare,
    }


def _sha256_bytes(data: bytes) -> str:
    return hashlib.sha256(data).hexdigest()


#: 文本资产扩展名白名单（task-installer-eol-ownership）：安装器把这类资产按 LF
#: 落盘，且所有权判定用「EOL 归一后的内容摘要」，避免源树 CRLF 与宿主 LF 互判为
#: 宿主改动（实测 5 份 docs/_generated/*.md 逐行一致、仅行尾不同却被备份）。
_TEXT_EOL_SUFFIXES = frozenset({
    ".py", ".md", ".markdown", ".json", ".sh", ".in", ".toml", ".txt",
    ".yml", ".yaml", ".cfg", ".ini",
})


def _is_text_relpath(name: str) -> bool:
    """按文件名判定是否文本资产（白名单 + 无扩展名 + 点文件）。"""
    base = name.replace("\\", "/").rsplit("/", 1)[-1].lower()
    if base in (".gitignore", ".gitattributes", ".editorconfig"):
        return True
    suffix = Path(base).suffix
    if suffix in _TEXT_EOL_SUFFIXES:
        return True
    return suffix == ""


def _normalize_eol_bytes(data: bytes) -> bytes:
    """CRLF / 裸 CR → LF（幂等；BOM 与其余字节原样保留）。"""
    return data.replace(b"\r\n", b"\n").replace(b"\r", b"\n")


def _sha256_file(path: Path) -> str:
    """内容摘要：文本资产先做 EOL 归一，二进制按原字节。

    存量宿主（上一版安装器按源字节 copy2 落 CRLF）首次 ``--update`` 时，登记值
    （旧版原始字节哈希）与新算法不同 → 本函数升级后按归一值重算，``previous``
    仍为旧原始哈希，故首跑可能记一次改动；从第二跑起稳定。语义为「内容是否被
    宿主改过」，行尾不属于内容。
    """
    data = path.read_bytes()
    if _is_text_relpath(path.name) and b"\x00" not in data:
        data = _normalize_eol_bytes(data)
    return hashlib.sha256(data).hexdigest()


def _write_text_lf(path: Path, text: str) -> None:
    """写 UTF-8 文本并强制 LF 行尾（Windows 的 newline 翻译不得掺入 CR）。

    安装器自产的回执（``.install-manifest.json``）、骨架（IDEAS.md / CHANGELOG.md 等）
    与首次生成的保留数据（``shared/*.json``）必须与分发源同口径落 LF：宿主
    ``--update`` 的改动判定以内容摘要为准，行尾漂移会让「宿主未改」失真、备份失真。
    """
    with path.open("w", encoding="utf-8", newline="\n") as handle:
        handle.write(text)


def _normalize_text_eol(orchd: Path, relpaths: list[str]) -> int:
    """把 ``.orchd`` 内计划面文本资产统一重写为 LF（仅在含 CR 时写盘）。

    Returns:
        实际重写的文件数（幂等：二次运行恒 0）。
    """
    rewritten = 0
    for rel in relpaths:
        target = orchd / rel
        if not target.is_file() or not _is_text_relpath(rel):
            continue
        try:
            raw = target.read_bytes()
        except OSError:
            continue
        # 与 _sha256_file 同口径：文本后缀但含 NUL 的文件按二进制处理，不归一。
        if b"\x00" in raw or b"\r" not in raw:
            continue
        target.write_bytes(_normalize_eol_bytes(raw))
        rewritten += 1
    return rewritten


def _shipped_source_for(rel: str, plan: dict | None = None) -> Path | None:
    """安装后相对路径 → 分发源文件（用于「内容等于源即视为宿主未改」判定）。

    与 ``_assemble_assets`` 的落盘映射逐类对应；返回 None 表示该文件由安装器
    生成（如 ``VERSION``），没有可比对的源。
    """
    plan = load_package_plan() if plan is None else plan
    rel = rel.replace("\\", "/")
    if rel.startswith("orchd/"):
        return ENGINE_DIR / rel[len("orchd/"):]
    generated_prefix = "docs/_generated/"
    if rel.startswith(generated_prefix):
        return RESOURCE_ROOT / "docs" / "_generated" / rel[len(generated_prefix):]
    for src_name, dst_name in _plan_entries(plan, "resource_dirs"):
        if rel.startswith(dst_name + "/"):
            return _resolve(src_name) / rel[len(dst_name) + 1:]
    for src_name, dst_name in _plan_entries(plan, "resource_files"):
        if rel == dst_name:
            return RESOURCE_ROOT / src_name
    for src_name, dst_name in RUNTIME_FILES:
        if rel == dst_name:
            return RESOURCE_ROOT / src_name
    if rel in _plan_names(plan, "packaging_files"):
        return RESOURCE_ROOT / rel
    if rel in _plan_names(plan, "skill_files"):
        return _find_first_skill(rel)
    if rel == "SKILL.md":
        return _find_first(SKILL_CANDIDATES)
    if rel == "__main__.py":
        return _find_first(LAUNCHER_CANDIDATES)
    if rel == PACKAGE_PLAN_SHARED_RELPATH:
        src = RESOURCE_ROOT / PACKAGE_PLAN_RELPATH
        return src if src.is_file() else RESOURCE_ROOT / PACKAGE_PLAN_RELEASE_FILENAME
    return None


def _read_manifest_payload(orchd: Path) -> dict:
    """读上一次安装的清单全文；缺失/损坏/非对象视为空清单。"""
    path = orchd / INSTALL_MANIFEST
    if not path.is_file():
        return {}
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError):
        return {}
    return data if isinstance(data, dict) else {}


def _read_manifest(orchd: Path) -> dict[str, str]:
    """读上一次安装记录的 ``{相对路径: sha256}``；缺失/损坏视为无基线。"""
    files = _read_manifest_payload(orchd).get("files")
    return files if isinstance(files, dict) else {}


def _read_host_files(orchd: Path) -> dict[str, str]:
    """读清单里 **宿主根** 安装器自有文件的指纹（``host_files``）。

    task-v163-host-installer-pointers（T14）：仅记录安装器写过且内容等于契约的
    客户端指针文件（created/exists/updated），``kept_host_modified`` 不登记——
    否则下一轮会把宿主内容误判成"上轮安装写的"而覆盖。旧清单（无该键）→ ``{}``
    （无基线 = 保守不覆盖），与 ``_read_manifest`` 的旧宿主语义一致。
    """
    host_files = _read_manifest_payload(orchd).get("host_files")
    return host_files if isinstance(host_files, dict) else {}


def _write_manifest(
    orchd: Path, relpaths: list[str], host_files: dict[str, str] | None = None,
    features: dict | None = None, carry_over: dict[str, str] | None = None,
) -> None:
    """写安装清单：``files``（.orchd/ 内 shipped）+ ``host_files``（宿主根自有）。

    ``host_files`` 为**本轮结束时的最终指纹**（只含安装器自有文件），供下一轮
    ``--update`` 判定宿主是否改动过客户端指针；``features`` 为特性维度安装摘要
    （task-installer-manifest-driven，与安装输出共源，宿主状态可读）。

    ``carry_over`` 是本轮清理失败、**保留在册**的路径及其上版登记值
    （task-installer-prune-failure-path）：不登记就会在下一轮失去归属证据、永久
    脱管，并被 ``_host_extra_files`` 误判成宿主自加。登记值刻意沿用**上版** sha
    而非当前文件哈希——文件里的内容是宿主改过的版本，用旧值才能让下一轮继续
    判定「改过、需先备份」，宁可多一份备份副本也不裸删。
    """
    files = {
        rel: _sha256_file(orchd / rel)
        for rel in relpaths
        if (orchd / rel).is_file()
    }
    for rel, digest in (carry_over or {}).items():
        files.setdefault(rel, digest)
    payload = {
        "schema_version": 2,
        "generated_at": datetime.now(timezone.utc).isoformat(),
        "files": files,
        "host_files": dict(sorted((host_files or {}).items())),
    }
    if features is not None:
        payload["features"] = features
    _write_text_lf(
        orchd / INSTALL_MANIFEST,
        json.dumps(payload, ensure_ascii=False, indent=2) + "\n")


def _contained_path(orchd: Path, rel: str) -> Path | None:
    """把清单键解析为 ``.orchd`` 内的路径；越界或非法键返回 ``None``。

    task-installer-stale-prune（code 审查 B1）：``previous`` 的键来自宿主可写的
    ``.install-manifest.json``，是**不可信输入**，不能当相对路径直接拼接。这里拒绝
    绝对路径、Windows 盘符、UNC、含 ``..`` 段的键，并要求解析结果仍位于 ``orchd``
    之下——否则一份被污染的清单就能把删除或备份的手伸到 ``.orchd`` 之外（实测可删
    宿主文件，并让 ``_prune_empty_parents`` 抛 ``ValueError`` 把更新中断在半完成态）。
    """
    if not rel:
        return None
    raw = rel.replace("\\", "/")
    if raw.startswith("/") or Path(rel).is_absolute():
        return None
    if ".." in raw.split("/"):
        return None
    if len(raw) >= 2 and raw[1] == ":":
        return None
    try:
        root = orchd.resolve()
        resolved = (orchd / raw).resolve()
    except OSError:
        return None
    if not resolved.is_relative_to(root):
        return None
    return orchd / raw


def _backup_dir_for(orchd: Path) -> Path:
    """本轮备份目录（同一秒内重复安装不覆盖既有备份：冲突时追加序号）。"""
    root = orchd / ".doctor-backup"
    stamp = datetime.now(timezone.utc).strftime("%Y%m%dT%H%M%SZ")
    base = root / f"install-{stamp}"
    if not base.exists():
        return base
    index = 2
    while True:
        candidate = root / f"install-{stamp}-{index}"
        if not candidate.exists():
            return candidate
        index += 1


def _backup_to(
    orchd: Path, backup_dir: Path, rels: list[str],
    errors: list[str] | None = None,
) -> None:
    """把 ``rels`` 复制进备份目录。

    ``errors`` 为 ``None`` 时备份失败直接抛 ``OSError``——覆盖前保护是 fail-closed
    语义，备份没落盘就绝不能继续覆盖。给出列表时改为逐条收集失败路径并继续，
    供「删前备份」使用：单个文件备份失败只应跳过它自己的删除，不该让整轮
    ``--update`` 停在半完成态（task-installer-prune-failure-path）。
    """
    for rel in rels:
        src = _contained_path(orchd, rel)
        if src is None or not src.is_file():
            continue
        target = backup_dir / rel
        try:
            target.parent.mkdir(parents=True, exist_ok=True)
            shutil.copy2(src, target)
        except OSError:
            if errors is None:
                raise
            errors.append(rel)


def _backup_modified_shipped(
    orchd: Path, relpaths: list[str], previous: dict[str, str],
) -> tuple[list[str], list[str], str | None]:
    """覆盖前把宿主改过的 shipped 文件备份到 ``.orchd/.doctor-backup/install-<UTC>/``。

    只认清单里登记过、且当前 sha256 与登记值不同的文件；无清单（首次安装或从
    旧版本升级的第一跑）不误判为「宿主改过」，只建立基线。

    task-installer-eol-ownership 收紧两类假阳性：
    - ``docs/_generated/*`` 是引擎生成物（恒 LF，docs sync 会重写）→ 不进候选；
    - 文本内容与分发源 EOL 归一后一致 → 视为宿主未改（覆盖 CRLF 存量基线迁移）。

    task-installer-overwrite-safety 新增同名冲突识别（``conflicts``）：宿主在
    计划路径上自建过文件（清单无基线）而本次分发开始覆盖它——这类文件同样先
    备份，避免「宿主资产被无声改写」。

    Returns:
        ``(modified, conflicts, backup_dir)``；两者皆空时 backup_dir 为 None。
    """
    plan = None
    modified: list[str] = []
    conflicts: list[str] = []
    for rel in relpaths:
        if rel.startswith("docs/_generated/"):
            continue
        current = orchd / rel
        if not current.is_file():
            continue
        if plan is None:
            plan = load_package_plan()
        try:
            source = _shipped_source_for(rel, plan)
        except FileNotFoundError:
            source = None
        if previous.get(rel) is None:
            if source is not None and source.is_file() and (
                    _sha256_file(source) != _sha256_file(current)):
                conflicts.append(rel)
            continue
        if _sha256_file(current) == previous[rel]:
            continue
        if source is not None and source.is_file() and (
                _sha256_file(source) == _sha256_file(current)):
            continue
        modified.append(rel)
    if not modified and not conflicts:
        return [], [], None
    backup_dir = _backup_dir_for(orchd)
    _backup_to(orchd, backup_dir, sorted(set(modified) | set(conflicts)))
    return sorted(modified), sorted(conflicts), str(backup_dir)


def _host_extra_files(
    orchd: Path, planned: list[str] | set[str], plan: dict | None = None,
) -> list[str]:
    """计划面目录内、但不属于安装器计划的宿主自加文件（``.orchd`` 相对路径）。

    只扫计划面覆盖的目录（引擎包 + ``resource_dirs`` + ``docs/_generated``）：
    ``shared/`` / ``proposals/`` 等宿主数据区本就不在计划内，不在报告范围。
    """
    plan = load_package_plan() if plan is None else plan
    planned_set = set(planned)
    prefixes = {"orchd", "docs/_generated"}
    prefixes |= {dst for _src, dst in _plan_entries(plan, "resource_dirs")}
    extras: list[str] = []
    for prefix in sorted(prefixes):
        root = orchd / prefix
        if not root.is_dir():
            continue
        for path in root.rglob("*"):
            if not path.is_file() or "__pycache__" in path.parts:
                continue
            rel = f"{prefix}/{path.relative_to(root).as_posix()}"
            if rel not in planned_set:
                extras.append(rel)
    return sorted(extras)


# 宿主数据区：即使旧清单误登也绝不参与陈旧清理（task-installer-stale-prune）。
_HOST_DATA_PREFIXES: tuple[str, ...] = ("shared/",)


def _stale_shipped_relpaths(
    orchd: Path, planned: list[str], previous: dict[str, str],
) -> list[str]:
    """上一版安装器写过、本版计划不再包含的分发文件（``.orchd`` 相对路径）。

    ``previous`` 是上一版 ``.install-manifest.json`` 的 ``files`` 键——它是「归属」
    的唯一证据：只有它登记过的路径才能被认定是安装器所有物。故无基线（首次安装、
    清单缺失或损坏）时直接返回空，**绝不按目录内容猜测**，宿主自建文件因此永不
    进入删除候选。

    **不能用本次 ``package-plan`` 做范围闸**（spec 审查首轮 AC1 blocking）：「下架」
    恰好意味着该路径已移出新计划，按新计划推导的闸门会把待删文件自己排除掉；单
    文件型计划面（``resource_files`` 的单篇文档、``skill_files``、
    ``packaging_files``、RUNTIME_FILES）正是这样被漏掉的。因此这里只做两件事：排除
    宿主数据区（``_HOST_DATA_PREFIXES``），以及要求文件仍存在。
    """
    if not previous:
        return []
    stale: list[str] = []
    for rel in sorted(set(previous) - set(planned)):
        if rel.startswith(_HOST_DATA_PREFIXES):
            continue
        path = _contained_path(orchd, rel)
        if path is None or not path.is_file():
            continue
        stale.append(rel)
    return stale


def _prune_empty_parents(orchd: Path, files: list[Path]) -> list[str]:
    """删除文件后自底向上回收空目录（不越过 ``.orchd`` 根）。"""
    removed: list[str] = []
    parents = sorted({p.parent for p in files}, key=lambda p: len(p.parts), reverse=True)
    for start in parents:
        current = start
        while current != orchd and current.is_dir() and not any(current.iterdir()):
            try:
                rel = current.relative_to(orchd).as_posix()
            except ValueError:
                # 不在 .orchd 之下（越界路径）：绝不回收，更不能抛出去打断安装。
                break
            try:
                current.rmdir()
            except OSError:
                break
            removed.append(rel)
            current = current.parent
    return sorted(set(removed))


def _prune_stale_shipped(
    orchd: Path, stale: list[str], previous: dict[str, str],
    backup_dir: Path | None = None,
) -> dict:
    """删除陈旧分发文件；宿主改过的先备份再删（task-installer-stale-prune）。

    Returns:
        ``deleted`` 直接删除的路径；``backed_up_deleted`` 内容与上版登记 sha256
        不一致、先备份再删除的路径；``failed`` 未能清理而保留原文件的路径（删除
        失败如句柄占用，或删前备份失败）；``no_baseline`` 无上版清单（此时零
        删除）；``dirs_removed`` 删除后回收的空目录；``backup_dir`` 本轮备份目录
        （至少有一条真正落盘时才设）；``skipped`` 非 ``--update`` 模式下说明
        「未执行清理」的原因（``install`` / ``force``），``None`` 表示本轮确实
        执行了差集。
    """
    report: dict = {"deleted": [], "backed_up_deleted": [], "failed": [],
                    "no_baseline": not previous, "dirs_removed": [],
                    "backup_dir": None, "skipped": None}
    if not stale:
        return report
    modified: list[str] = []
    plain: list[str] = []
    for rel in stale:
        # 纵深防御：``stale`` 可能由调用方直接给出，这里再校验一次包含性。
        path = _contained_path(orchd, rel)
        if path is None or not path.is_file():
            continue
        recorded = previous.get(rel)
        try:
            changed = recorded is not None and _sha256_file(path) != recorded
        except OSError:
            # 读不到内容就无法证明「没改」：归到备份侧，宁可多一份副本也不裸删
            # （spec 审查 advisory）。
            changed = True
        (modified if changed else plain).append(rel)
    backup_errors: list[str] = []
    if modified:
        backup_dir = backup_dir or _backup_dir_for(orchd)
        # 删前备份只收集失败、不冒泡：单文件备份失败不阻断整轮更新（见 _backup_to）。
        _backup_to(orchd, backup_dir, modified, errors=backup_errors)
        if len(backup_errors) < len(modified):
            report["backup_dir"] = str(backup_dir)
    unbacked = set(backup_errors)
    touched: list[Path] = []
    for rel in plain:
        path = _contained_path(orchd, rel)
        if path is None:
            continue
        try:
            path.unlink()
        except OSError:
            # 句柄占用等失败必须留痕：吞掉会让文件既不在报告里、下轮又脱管。
            report["failed"].append(rel)
            continue
        touched.append(path)
        report["deleted"].append(rel)
    for rel in modified:
        if rel in unbacked:
            # 备份没落盘就不删：宿主改动只存在这一份，删了不可恢复。
            report["failed"].append(rel)
            continue
        path = _contained_path(orchd, rel)
        if path is None:
            continue
        try:
            path.unlink()
        except OSError:
            report["failed"].append(rel)
            continue
        touched.append(path)
        report["backed_up_deleted"].append(rel)
    report["dirs_removed"] = _prune_empty_parents(orchd, touched)
    return report


def _next_step_text(orchd: Path, mode: str) -> str:
    """安装下一步指引（task-intake-hint-phase）：按 ``_master.json`` 是否存在分流，
    与 ``orchd/guide.py::first_time_guide(has_master)`` 同语义——新项目走
    bootstrap → init，老项目（update 后 master 仍在）走 status / validate 正路。

    注：安装器独立运行、无 orchd 依赖，故为语义同源（非代码同源），由
    ``tests/test_intake_hint_phase.py`` 双边断言锁死一致（改一端即红）。
    """
    if (orchd / "_master.json").exists():
        base = ("python .orchd/__main__.py status 查看项目状态（或 validate 校验），"
                "随后 request/claim 领取任务")
    else:
        base = ("python .orchd/__main__.py bootstrap → init 初始化快照后开始使用"
                "（与 guidance first_time 卡片 steps 顺序一致）")
    # task-deps-host-gate：安装器不预置 deps.json，只提示宿主按需生成；
    # deps guard 在 guards.json 中默认 off，显式 warn/hard 才参与 done 门禁。
    # task-guards-init：安装器不预置 guards.json（避免替宿主做安全决策），
    # 只把最小可用配置的生成入口写进 hint。
    return base + (
        "；依赖真源可选：python .orchd/__main__.py deps init --root <宿主包目录>"
        "（安装器不写 deps.json；需要依赖门禁时在 .orchd/shared/guards.json"
        " 显式开启 deps 的 warn/hard，默认 off）"
        "；宿主 guard 可选：python .orchd/__main__.py guards init"
        "（生成 docs/deps/census 最小配置，默认 warn；不生成则全部 off）"
    )


def _check_host_schema(orchd: Path) -> dict:
    """只读检查宿主 ``.orchd/_master.json`` 的 schema_version（1.7 只接受 v3）。

    release/install.py 在宿主侧独立运行（**不得 import orchd 包**），且 1.7 明确
    不自动迁移旧任务格式：本函数**不写盘**，``_master.json`` 逐字节不变。返回
    ``{status, path, from, to, latest, changed}``，status ∈
    ``{"absent", "up_to_date", "unsupported", "invalid"}``：
    - 无 master（``absent``）或 ``schema_version == 3``（``up_to_date``）→ 正常；
    - 整数但非 3（v1/v2/未来版本）→ ``unsupported``；
    - 缺失、非整数（含 bool/字符串）、不可读或非对象 → ``invalid``。
    非正常状态由 ``_install`` 在写宿主数据之前转成 RuntimeError（非零退出）。
    """
    master = orchd / "_master.json"
    latest = 3
    base = {"path": str(master), "latest": latest, "changed": False}
    if not master.is_file():
        return {**base, "status": "absent", "from": None, "to": None}
    try:
        data = json.loads(master.read_text(encoding="utf-8"))
    except (OSError, ValueError) as exc:
        return {**base, "status": "invalid", "from": None, "to": None,
                "error": f"master 不可读：{exc}"}
    if not isinstance(data, dict):
        return {**base, "status": "invalid", "from": None, "to": None,
                "error": "master 顶层不是 JSON 对象"}
    if "schema_version" not in data:
        return {**base, "status": "invalid", "from": None, "to": None,
                "error": "master 缺少 schema_version"}
    current = data.get("schema_version")
    if not isinstance(current, int) or isinstance(current, bool):
        return {**base, "status": "invalid", "from": current, "to": None,
                "error": f"schema_version 非整数：{current!r}"}
    if current == latest:
        return {**base, "status": "up_to_date", "from": current, "to": current}
    return {**base, "status": "unsupported", "from": current, "to": latest,
            "error": f"schema_version={current} 不受支持（只接受 {latest}）"}


def _install(
    host: Path, update: bool, force: bool, client_pointers: bool = False,
) -> dict:
    """按目标状态执行安装，返回结果字典。

    ``client_pointers`` 默认关闭（``--client-pointers`` 显式开启）：关闭时宿主根
    不新增任何客户端指针文件，也不创建其父目录。
    """
    orchd = host / ".orchd"
    # 1.7 只接受 v3：在任何写盘（备份 / 资产组装 / 骨架 / 清单）之前只读检查宿主
    # master；旧版本或非法版本直接拒绝，绝不改写宿主 _master.json。
    schema_check = _check_host_schema(orchd)
    if schema_check["status"] in ("unsupported", "invalid"):
        detail = schema_check.get("error") or (
            f"schema_version={schema_check.get('from')!r}")
        raise RuntimeError(
            f"宿主 .orchd/_master.json 不可用：{detail}。"
            "1.7 只接受 v3；旧数据应停服归档并用 v3 初始化。"
            "安装器不会迁移或改写旧 master，.orchd/_master.json 保持原样未改动。"
        )
    modified: list[str] = []
    overwritten_host_files: list[str] = []
    host_extra_files: list[str] = []
    # 上版清单（仅 --update 分支填充）；清单写入阶段要用它给清理失败的路径续登旧 sha。
    previous: dict[str, str] = {}
    stale_pruned: dict = {"deleted": [], "backed_up_deleted": [], "failed": [],
                          "no_baseline": False, "dirs_removed": [],
                          "backup_dir": None, "skipped": "install"}
    backup_dir: str | None = None
    # 上轮客户端指针基线：--force 为显式重建语义，不沿用旧基线（不覆盖宿主改动）。
    previous_host_files = {} if force else _read_host_files(orchd)

    if orchd.exists():
        if not update and not force:
            raise RuntimeError(
                "已安装，可用 --update 升级（保留宿主数据）或 --force 覆盖安装"
            )
        if force:
            # 覆盖安装：重建 .orchd/（覆盖全部，含用户数据；--force 为显式销毁语义）
            shutil.rmtree(orchd)
            _assemble_assets(orchd)
            stale_pruned["skipped"] = "force"
            mode = "force"
        else:
            # 就地升级：先按上次清单备份宿主改过的 shipped 文件，再同步分发资产，
            # 最后以上次清单为基线清理本版已下架的陈旧文件（task-installer-stale-prune）。
            planned = _planned_relpaths()
            previous = _read_manifest(orchd)
            modified, overwritten_host_files, backup_dir = _backup_modified_shipped(
                orchd, planned, previous)
            stale = _stale_shipped_relpaths(orchd, planned, previous)
            stale_set = set(stale)
            host_extra_files = [rel for rel in _host_extra_files(orchd, planned)
                                if rel not in stale_set]
            _assemble_assets(orchd)
            stale_pruned = _prune_stale_shipped(
                orchd, stale, previous,
                Path(backup_dir) if backup_dir else None)
            if stale_pruned["backup_dir"]:
                backup_dir = stale_pruned["backup_dir"]
            mode = "update"
    else:
        _assemble_assets(orchd)
        mode = "install"

    # 骨架与忽略契约在三种模式下统一补齐（幂等：宿主已有内容不覆盖）
    # 注意：ROADMAP.md 落到宿主项目根（host/），IDEAS.md 仍在 .orchd/
    # roadmap 为 ROADMAP 处置记录（旧布局迁移 / 保留 / 模板）——结构化透出，无静默分支
    skeleton, roadmap = _mk_skeleton(orchd, host)
    surfaces_policy = _ensure_snapshot_surface_policy(orchd)
    gitignore = _write_orchd_gitignore(orchd)
    version = _write_engine_version(orchd)
    # AGENTS.md 契约卡与客户端指针先落盘，清单最后写（host_files 记最终指纹）。
    agents_entry = _ensure_agents_entry(host)
    if client_pointers:
        client_pointer_result = _ensure_client_pointers(host, previous_host_files)
        host_files = _client_pointer_fingerprints(
            host, client_pointer_result["files"])
    else:
        client_pointer_result = {"enabled": False, "files": {}}
        # 关闭不丢基线：下次开启 --client-pointers 仍能判定契约升级/宿主改动。
        host_files = dict(previous_host_files)
    # 清单必须最后写：.gitignore / VERSION 在此前刚被覆写，哈希以最终形态为准。
    # 特性维度摘要在骨架/资源全部就位后计算（IDEAS.md 等骨架产物已存在），
    # 与安装输出同源落进 .install-manifest.json（宿主 status 可读）。
    features_summary = _feature_install_summary(orchd)
    # 清理失败的陈旧文件继续留在册（沿用上版登记 sha）：不续登就失去归属证据，
    # 下一轮既不会被重试，还会被 _host_extra_files 误判成宿主自加。
    retained = {
        rel: previous[rel]
        for rel in (stale_pruned.get("failed") or [])
        if rel in previous
    }
    _write_manifest(orchd, _planned_relpaths(), host_files, features_summary,
                    carry_over=retained)
    hooks_path = _ensure_repo_hooks(host)
    # 入库完整性断言（task-vendored-engine-integrity）：三种模式统一执行——
    # 新装即有差集同样是未来的 worktree 断点，不限于 --update。
    inventory = _check_engine_inventory(host, orchd)

    return {
        "installed": True,
        "mode": mode,
        "host": str(host),
        "orchd_dir": str(orchd),
        "agents_entry": agents_entry,
        "client_pointers": client_pointer_result,
        "hooks_path": hooks_path,
        "skeleton": skeleton,
        "roadmap": roadmap,
        "schema": schema_check,
        "surfaces_policy": surfaces_policy,
        "gitignore": gitignore,
        "version": version,
        "inventory": inventory,
        "features": features_summary,
        "modified_shipped_files": modified,
        "host_extra_files": host_extra_files,
        "overwritten_host_files": overwritten_host_files,
        "stale_pruned": stale_pruned,
        "backup_dir": backup_dir,
        "next": _next_step_text(orchd, mode),
    }


SNAPSHOT_POLICY_HOST = Path("shared") / "surfaces.json"


def _ensure_snapshot_surface_policy(orchd: Path) -> dict:
    """宿主 ``surfaces.json`` 只建角色默认空注册表，不再注入引擎三面。

    宿主（非引擎仓）默认不启用 ``file_census`` / ``deps`` / ``dependency_graph``：
    新建文件写空 ``surfaces`` 即角色默认集合；需要时由宿主显式声明该面。
    已有文件一个字节都不重写（host-owned，``--update`` 幂等）。
    """
    target = orchd / SNAPSHOT_POLICY_HOST
    if target.is_file():
        return {"status": "exists", "path": SNAPSHOT_POLICY_HOST.as_posix()}
    payload = {
        "schema_version": 1,
        "description": (
            "宿主落地面覆盖表。空 surfaces 表示沿用角色默认集合；宿主默认不启用 "
            "file_census/deps/dependency_graph，需要时在此显式声明。"
        ),
        "surfaces": {},
    }
    _write_text_lf(target, json.dumps(payload, ensure_ascii=False, indent=2) + "\n")
    return {"status": "created", "path": SNAPSHOT_POLICY_HOST.as_posix()}


def _mk_skeleton(orchd: Path, host: Path) -> tuple[dict, dict]:
    """创建工作区骨架（shared/ + proposals/ + 工作区文档模板），幂等不覆盖宿主内容。

    task-roadmap-installer-root-placement：ROADMAP.md 由安装器直建到**宿主项目根**
    （``host/``，ROADMAP 是宿主资产、唯一源，见
    ``orchd/ledger.py::resolve_roadmap_path``——与布局无关，flat 即仓库根、container
    即 ``<容器>/main/``）；IDEAS.md 仍建在 ``.orchd/`` 工作区文档根（引擎判定不变）。
    安装后 ``.orchd/`` 下**不生成** ROADMAP.md。已存在则不动——``--update`` 不覆盖宿主
    已写内容（``--force`` 因重建 ``.orchd/`` 而重新生成 .orchd/ 内模板，宿主根 ROADMAP
    同样受 ``exists`` 守护）。

    task-installer-legacy-roadmap-nonmask（第三轮审查 NEW3-2）：宿主根无文件时**不再
    无条件写空模板**——旧布局 ``.orchd/ROADMAP.md`` 存在时按 :func:`_roadmap_disposition`
    迁移其内容（宿主真实规划不再被空模板静默遮蔽），处置结果结构化返回，无静默分支。

    Returns:
        ``(docs, roadmap)``：``docs`` 形如
        ``{"IDEAS.md": "created"|"exists", "ROADMAP.md": <roadmap 的 status>,
        "CHANGELOG.md": ..., "docs/system-design.md": ...}``；
        ``roadmap`` 为结构化处置记录（``status``/``action``/``path``/``legacy``/``hint``），
        由 :func:`install` 透出为返回值同名字段，供 ``--agent`` 消费。
    """
    (orchd / "shared").mkdir(exist_ok=True)
    (orchd / "proposals").mkdir(exist_ok=True)
    docs = {}
    # 默认设计分级策略（task-design-host / design §11.2）：宿主数据面文件，
    # 仅在缺失时写入；--update 保留宿主自定义策略，绝不覆盖。
    target = orchd / "shared" / "design.json"
    if target.exists():
        docs[DESIGN_POLICY_RELPATH] = "exists"
    else:
        _write_text_lf(
            target, json.dumps(DEFAULT_DESIGN_POLICY, ensure_ascii=False, indent=2) + "\n")
        docs[DESIGN_POLICY_RELPATH] = "created"
    # IDEAS.md：工作区文档根（.orchd/，引擎判定不变）
    target = orchd / "IDEAS.md"
    if target.exists():
        docs["IDEAS.md"] = "exists"
    else:
        _write_text_lf(target, _IDEAS_TEMPLATE)
        docs["IDEAS.md"] = "created"
    # ROADMAP.md：宿主项目根（唯一源，不在 .orchd/）——含旧布局处置决策
    roadmap_status, roadmap_record = _roadmap_disposition(host)
    docs["ROADMAP.md"] = roadmap_status
    # CHANGELOG.md：宿主项目根（已完成内容记录，纳入 git；只建骨架，已存在不动，
    # 不做 git add——入库决定权在宿主，沿用 ROADMAP 既定口径）。
    target = host / "CHANGELOG.md"
    if target.exists():
        docs["CHANGELOG.md"] = "exists"
    else:
        _write_text_lf(target, _CHANGELOG_TEMPLATE)
        docs["CHANGELOG.md"] = "created"
    # docs/system-design.md：宿主 docs/ 目录（架构与关键技术描述，纳入 git）。
    docs_dir = host / "docs"
    target = docs_dir / "system-design.md"
    if target.exists():
        docs["docs/system-design.md"] = "exists"
    else:
        docs_dir.mkdir(parents=True, exist_ok=True)
        _write_text_lf(target, _SYSTEM_DESIGN_TEMPLATE)
        docs["docs/system-design.md"] = "created"
    return docs, roadmap_record


# 旧布局 ROADMAP 副本相对宿主根的路径（唯一源在宿主根，见 orchd/ledger.py）
_LEGACY_ROADMAP_SUBPATH = (".orchd", "ROADMAP.md")


def _log_roadmap_disposition(record: dict) -> None:
    """结构化 stderr 留痕（异常静默不阻断安装，与引擎侧 ``_log_legacy_roadmap`` 同型）。"""
    try:
        print(
            f"orchd ▸ [roadmap] {json.dumps(record, ensure_ascii=False)}",
            file=sys.stderr,
        )
    except Exception:
        pass


def _roadmap_disposition(host: Path) -> tuple[str, dict]:
    """决定宿主根 ROADMAP.md 的落位动作，并把处置过程结构化（禁静默分支）。

    task-installer-legacy-roadmap-nonmask（NEW3-2）定稿口径：**迁移**，不再写空模板。
    修复前 = 宿主根无文件时无条件写 :data:`_ROADMAP_TEMPLATE`；而旧布局
    ``.orchd/ROADMAP.md`` 可能是宿主真实规划，且 ``resolve_roadmap_path`` 不读旧位置
    （唯一源 = 宿主项目根）→ 真实规划被空模板**静默遮蔽**；叠加引擎侧旧判据
    （``legacy.exists() and not root.exists()``）被根文件存在性抑制，连留痕都会消失。

    分支（全部结构化返回 + 留痕，无静默路径）：
    - 宿主根已有文件 → ``exists``：内容零改动；旧副本仍在则额外标 ``legacy_copy_present``
      并留痕（不静默放过残留副本）；
    - 宿主根无文件 + 有旧副本 → ``migrated_from_legacy``：**字节级原样搬运**（不改写、
      不合并、不做模板化），宿主规划零丢失；
    - 宿主根无文件 + 旧副本不可读 → ``skipped_legacy_present``：**宁可不写也不遮蔽**，
      报错并要求人工确认；
    - 宿主根无文件 + 无旧副本 → ``created``：沿用模板（全新宿主，行为不变）。

    Returns:
        ``(status, record)``：status ∈ {``created``, ``migrated_from_legacy``,
        ``exists``, ``skipped_legacy_present``}。
    """
    target = host / "ROADMAP.md"
    legacy = host.joinpath(*_LEGACY_ROADMAP_SUBPATH)
    has_legacy = legacy.is_file()
    record: dict = {
        "path": str(target),
        "legacy": str(legacy) if has_legacy else None,
    }
    if target.exists():
        record["status"] = "exists"
        record["action"] = "kept_host_content"
        if has_legacy:
            # 不覆盖宿主根（既有语义），但残留旧副本必须可见（AC2：禁静默）
            record["action"] = "legacy_copy_present"
            record["hint"] = (
                "宿主根 ROADMAP.md 为唯一源、未被覆盖；.orchd/ROADMAP.md 为旧布局副本，"
                "确认根文件内容完整后可删除该副本"
            )
            _log_roadmap_disposition(record)
        return "exists", record
    if not has_legacy:
        _write_text_lf(target, _ROADMAP_TEMPLATE)
        record["status"] = "created"
        record["action"] = "template_written"
        return "created", record
    try:
        payload = legacy.read_bytes()
    except OSError as exc:
        record["status"] = "skipped_legacy_present"
        record["action"] = "legacy_unreadable"
        record["error"] = str(exc)
        record["hint"] = (
            "旧布局 .orchd/ROADMAP.md 不可读：不写空模板（避免遮蔽宿主规划），"
            "请人工确认其内容后移到宿主项目根"
        )
        _log_roadmap_disposition(record)
        return "skipped_legacy_present", record
    # 字节级搬运：不做模板化改写 / 换行归一 / 内容合并，宿主规划原样成为唯一源
    target.write_bytes(payload)
    record["status"] = "migrated_from_legacy"
    record["action"] = "migrated_to_host_root"
    record["bytes"] = len(payload)
    record["hint"] = (
        "旧布局 ROADMAP 已按字节搬为唯一源（内容零改写）；请确认后 "
        "git add ROADMAP.md 入库（ROADMAP 属宿主资产）"
    )
    _log_roadmap_disposition(record)
    return "migrated_from_legacy", record


def _resolve_engine_version() -> str:
    """解析引擎源码版本（1.7 单一版本源：发行源 VERSION 优先）。

    回退顺序（best-effort，永不抛异常）：RESOURCE_ROOT/VERSION（单一可写版本源）→
    已安装分发元数据 → 源码 git tag（``git describe --tags --always`` 诊断回退）→
    ``0.0.0.dev0``。调用方落盘为 ``.orchd/VERSION``（安装收据）。
    """
    try:
        text = (RESOURCE_ROOT / "VERSION").read_text(encoding="utf-8").strip()
        if text:
            return text
    except OSError:
        pass
    try:
        import importlib.metadata as _md

        return _md.version("orchd")
    except Exception:
        pass
    try:
        proc = subprocess.run(
            ["git", "-C", str(RESOURCE_ROOT), "describe", "--tags", "--always"],
            capture_output=True, text=True, encoding="utf-8", errors="replace",
            timeout=15,
        )
        tag = (proc.stdout or "").strip()
        if proc.returncode == 0 and tag:
            return tag
    except Exception:
        pass
    return "0.0.0.dev0"


def _write_engine_version(orchd: Path) -> str:
    """落盘 ``.orchd/VERSION``（幂等覆写：版本收据恒为本次安装源版本）。

    Returns:
        本次解析到的版本字符串（同 ``_resolve_engine_version``）。
    """
    version = _resolve_engine_version()
    try:
        _write_text_lf(orchd / "VERSION", version + "\n")
    except OSError:
        pass
    return version


def _write_orchd_gitignore(orchd: Path) -> str:
    """把 .orchd/.gitignore 规范为**布局无关的相对规则**（幂等）。

    源码根 .gitignore 由 :data:`PACKAGING_FILES` 拷入 .orchd/（包一致性：发行源同步
    与 release 冒烟均按该文件存在校验），但其规则按「位于 git 根」编写，在 .orchd/
    内解析全部失效（错位契约）。此处覆写为相对规则，使同一套契约在 flat 与
    container 两种布局下等价生效——不改写宿主自有的 git 根 .gitignore（零侵入）。

    Returns:
        ``"written"`` 本次写入；``"exists"`` 已为规范形态（幂等不重写）。
    """
    target = orchd / ".gitignore"
    if target.exists():
        try:
            if target.read_text(encoding="utf-8") == _ORCHD_GITIGNORE:
                return "exists"
        except OSError:
            pass
    _write_text_lf(target, _ORCHD_GITIGNORE)
    return "written"


def _ensure_agents_entry(host: Path) -> str:
    """确保宿主根 AGENTS.md 含 orchd 入口**契约卡**（marker 区段就地升级）。

    task-v163-host-installer-pointers（T14）：旧版是"整段散文 + 存在即跳过"，
    导致指针升级永远到不了宿主。现按 marker 区段处理，全程**字节级**读写
    （``read_bytes`` / ``write_bytes``，不经文本模式换行翻译），保证区段外内容
    byte-identical。

    Returns:
        - ``created``：无 AGENTS.md，直接写入契约卡；
        - ``appended``：有文件无开始标记，末尾追加一次（保留宿主已有内容）；
        - ``updated``：旧 marker 区段被替换为 7 行契约卡；
        - ``exists``：区段已是当前契约卡，不写文件；
        - ``malformed_marker``：有开始标记但缺结束标记（或次序颠倒）→ **不改写**
          文件，交由人工修复。
    """
    agents = host / "AGENTS.md"
    card = _AGENTS_POINTER.encode("utf-8")
    start_marker = _AGENTS_START_MARKER.encode("utf-8")
    end_marker = _AGENTS_END_MARKER.encode("utf-8")
    if not agents.exists():
        agents.write_bytes(card)
        return "created"
    data = agents.read_bytes()
    start = data.find(start_marker)
    if start < 0:
        # 追加点保持完整行边界：宿主末行不留半截（区段外字节只增加、不改写）。
        if data and not data.endswith(b"\n"):
            separator = b"\n\n"
        elif data.endswith(b"\n\n"):
            separator = b""
        elif data:
            separator = b"\n"
        else:
            separator = b""
        agents.write_bytes(data + separator + card)
        return "appended"
    end = data.find(end_marker, start)
    if end < 0:
        return "malformed_marker"
    section_end = end + len(end_marker)
    # 区段含结束标记所在行的行尾（CRLF/LF）：就地升级不累积空行，也不吞宿主后文。
    if data[section_end:section_end + 2] == b"\r\n":
        section_end += 2
    elif data[section_end:section_end + 1] == b"\n":
        section_end += 1
    # 换行归一后比较内容：宿主文件由 git autocrlf 检出的 CRLF 区段同样视为"已是新版"
    # （不改写文件、不制造混合换行）。
    if data[start:section_end].replace(b"\r\n", b"\n") == card:
        return "exists"
    agents.write_bytes(data[:start] + card + data[section_end:])
    return "updated"


def _ensure_client_pointers(host: Path, previous: dict[str, str]) -> dict:
    """写四个客户端一行指针文件（C-CLIENT-POINTERS@1），默认不调用（见 --client-pointers）。

    所有权判定（``previous`` = 上轮清单 ``host_files``，即安装器自有文件指纹）：

    - 文件不存在 → 写入契约字节，``created``；
    - 内容即契约 → ``exists``（不写文件）；
    - 内容不同 + 上轮指纹与当前一致 → 上轮安装所写、宿主未改（契约升级）→ 重写，
      ``updated``；
    - 内容不同 + 无基线 / 指纹不符 → 宿主自行维护 → **保持原样**，
      ``kept_host_modified``（绝不覆盖宿主内容）。

    父目录按需创建（``.github/`` / ``.cursor/rules/``），仅在真正写文件时创建。
    """
    files: dict[str, str] = {}
    for rel, content in _CLIENT_POINTER_SPECS:
        path = host / rel
        payload = content.encode("utf-8")
        if not path.is_file():
            path.parent.mkdir(parents=True, exist_ok=True)
            path.write_bytes(payload)
            files[rel] = "created"
            continue
        actual = path.read_bytes()
        if actual == payload:
            files[rel] = "exists"
            continue
        recorded = previous.get(rel)
        if recorded is not None and _sha256_bytes(actual) == recorded:
            path.write_bytes(payload)
            files[rel] = "updated"
        else:
            files[rel] = "kept_host_modified"
    return {"enabled": True, "files": files}


def _client_pointer_fingerprints(host: Path, statuses: dict[str, str]) -> dict[str, str]:
    """本轮可进入 ``host_files`` 基线的指纹：仅安装器自有（内容必等于契约）的文件。

    ``kept_host_modified`` 不登记——登记会把宿主内容变成下一轮的"我方基线"，
    从而在 ``--update`` 时误覆盖宿主改动。
    """
    owned = {"created", "exists", "updated"}
    out: dict[str, str] = {}
    for rel, status in statuses.items():
        if status in owned and (host / rel).is_file():
            out[rel] = _sha256_file(host / rel)
    return out


# ------------------------------------------------------------------
# 仓库自带 hooks 的启用（task-decl-hooks-autoset）
# ------------------------------------------------------------------
# core.hooksPath 是**本地仓库配置**，不随 git clone 传播：新 clone 检出后仓库内
# .githooks/（pre-push 发版同步保护等）不生效，质量门禁形同虚设。安装流程据此
# 自动把它打开。决策表与 orchd/gitops/hook._ensure_hooks_path **同语义**（该函数是
# 引擎侧实现，供 claim 期 hook 安装复用）——安装器为纯标准库且不依赖 orchd 引擎
# （设计约束），故此处独立实现；两处若调整须同步。
_REPO_HOOKS_DIR = ".githooks"


def _git_config_get(host: Path, key: str) -> str | None:
    """读取 host 仓库的 git 配置值（未设置 / git 不可用 → None）。"""
    try:
        proc = subprocess.run(
            ["git", "-C", str(host), "config", "--get", key],
            capture_output=True, text=True, encoding="utf-8", errors="replace",
        )
    except (OSError, subprocess.SubprocessError):
        return None
    if proc.returncode != 0:
        return None
    return (proc.stdout or "").strip() or None


def _is_absolute_hooks_path(value: str) -> bool:
    """hooksPath 是否为绝对路径（跨平台：POSIX 绝对或 Windows 盘符形态）。"""
    return Path(value).is_absolute() or bool(re.match(r"^[A-Za-z]:[/\\]", value))


def _ensure_repo_hooks(host: Path) -> dict:
    """确保宿主仓库自带的 ``.githooks/`` 被启用（幂等；不覆盖用户自定义 hooksPath）。

    写入值必须是**绝对路径**（与 ``orchd/gitops/hook._ensure_hooks_path`` 同语义）：
    git 把相对 ``core.hooksPath`` 按**当前工作树顶层**解析，``git worktree add`` 出的
    链接工作树里没有 ``.githooks/`` 时 git 静默跳过 hook（fail-open），仓库级
    ``pre-push`` 与 claim 期 L3 强制层在任务工作树内双双失效。实测（git 2.55）：
    相对值 → 主工作树执行 / 链接工作树不执行；绝对值 → 两者都执行。

    决策表（与 ``orchd/gitops/hook._ensure_hooks_path`` 同语义，永不抛异常）：

    - 非 git 仓库 → ``reason="not_a_git_repo"``，不动；
    - 仓库内无 ``.githooks/`` → ``reason="hooks_dir_missing"``，不动；
    - ``core.hooksPath`` 未设置 / 空 → 设为**绝对**目标目录，``reason="set"``；
    - 已指向同一目录且为绝对值 → 幂等不写，``reason="already_set"``；
    - 已指向同一目录但为相对值 → 升级为绝对值，``reason="upgraded_to_absolute"``；
    - 已为绝对值但目录不存在、末级名就是 ``.githooks``（仓库被移动/改名）→
      改写为当前绝对目标，``reason="reinstalled_stale"``；
    - 指向其他路径（用户显式自定义，如 ``.husky``）→ **不改写**，
      ``reason="custom_hooks_path"`` 并附 ``hint`` 提示手动改法。
    """
    try:
        if not (host / ".git").exists():
            return {"configured": False, "reason": "not_a_git_repo"}
        target = host / _REPO_HOOKS_DIR
        if not target.is_dir():
            return {"configured": False, "reason": "hooks_dir_missing",
                    "hooks_dir": _REPO_HOOKS_DIR}
        current = _git_config_get(host, "core.hooksPath")
        absolute_target = target.resolve().as_posix()

        def _write(value: str) -> tuple[bool, str]:
            proc = subprocess.run(
                ["git", "-C", str(host), "config", "core.hooksPath", value],
                capture_output=True, text=True, encoding="utf-8", errors="replace",
            )
            return proc.returncode == 0, (proc.stderr or "").strip()

        if current is None:
            ok, err = _write(absolute_target)
            if not ok:
                return {"configured": False, "reason": "config_failed", "error": err}
            return {"configured": True, "reason": "set", "hooks_path": absolute_target}
        resolved = (Path(current) if _is_absolute_hooks_path(current)
                    else host / current)
        try:
            same = resolved.resolve() == target.resolve()
        except OSError:
            same = False
        if same:
            if _is_absolute_hooks_path(current):
                return {"configured": False, "reason": "already_set",
                        "hooks_path": current}
            # 相对等价值：目录对、可达性错 → 只改形态不改指向
            ok, err = _write(absolute_target)
            if not ok:
                return {"configured": False, "reason": "config_failed", "error": err}
            return {"configured": True, "reason": "upgraded_to_absolute",
                    "hooks_path": absolute_target, "previous": current}
        if (_is_absolute_hooks_path(current)
                and not Path(current).is_dir()
                and Path(current).name == _REPO_HOOKS_DIR):
            ok, err = _write(absolute_target)
            if not ok:
                return {"configured": False, "reason": "config_failed", "error": err}
            return {"configured": True, "reason": "reinstalled_stale",
                    "hooks_path": absolute_target, "previous": current}
        return {
            "configured": False,
            "reason": "custom_hooks_path",
            "hooks_path": current,
            "expected": absolute_target,
            "hint": (
                f"core.hooksPath 已自定义为 {current}（非仓库自带 {_REPO_HOOKS_DIR}）："
                f"保持不动、未改写；如需改为仓库自带 hooks，执行 "
                f"git config core.hooksPath {absolute_target}"
            ),
        }
    except (OSError, subprocess.SubprocessError) as exc:
        return {"configured": False, "reason": "error", "error": str(exc)}


def _force_rmtree(path: Path) -> None:
    """跨平台删除目录；Windows 上先清只读属性（git 对象文件只读会阻止 rmtree）。"""
    if sys.platform == "win32":
        for root, dirs, files in os.walk(path, topdown=False):
            for name in files + dirs:
                try:
                    os.chmod(os.path.join(root, name), stat.S_IWRITE)
                except OSError:
                    pass
    shutil.rmtree(path)


def _cleanup_source() -> str:
    """--cleanup：安装成功后删除克隆源目录（orchd-core/），实现无痕安装。

    安全保护：仅当脚本位于克隆根（扁平布局，_SELF_DIR == RESOURCE_ROOT）且
    目录名为 orchd-core 时删除；主项目布局（release/install.py）或目录名
    不符时安全跳过，防止误删主项目源码。
    """
    if _SELF_DIR != RESOURCE_ROOT or RESOURCE_ROOT.name != "orchd-core":
        return "skipped"
    try:
        _force_rmtree(RESOURCE_ROOT)
        return "removed"
    except OSError:
        return "failed"


def main(argv: list[str] | None = None) -> int:
    _require_min_python()
    _enable_utf8_stdio()

    parser = argparse.ArgumentParser(
        prog="release/install.py",
        description="把 orchd-core 源码安装进宿主项目 .orchd/（纯标准库，v3 发布模型）",
    )
    parser.add_argument("host", nargs="?", default=None,
                        help="宿主项目目录（安装目标；--check-manifest 模式不需要）")
    parser.add_argument("--check-manifest", action="store_true",
                        help="只读校验 sync_orchd_core.sh 装配清单与特性清单不漂移"
                             "（新增特性产物未进装配清单即非零退出；输出 JSON 报告）")
    parser.add_argument("--update", action="store_true",
                        help="已存在时就地升级（保留宿主 shared/、_master.json、台账与运行时文件）")
    parser.add_argument("--force", action="store_true",
                        help="已存在时覆盖安装（重建 .orchd/，覆盖全部）")
    parser.add_argument("--agent", action="store_true",
                        help="非交互：仅输出最终 JSON（installed/mode/host/orchd_dir/"
                             "agents_entry/client_pointers/next）")
    parser.add_argument("--client-pointers", action="store_true",
                        help="写宿主根四个 agent 客户端指针文件（C-CLIENT-POINTERS@1；"
                             "默认关闭，关闭时宿主根不新增任何文件）")
    parser.add_argument("--cleanup", action="store_true",
                        help="安装成功后删除克隆源目录（orchd-core/），实现无痕安装")
    args = parser.parse_args(argv)

    if args.check_manifest:
        report = _check_core_manifest()
        print(json.dumps(report, ensure_ascii=False, indent=2))
        return 0 if report["ok"] else 1
    if not args.host:
        parser.error("缺少宿主项目目录（或改用 --check-manifest 只读校验）")

    try:
        result = _install(
            Path(args.host), args.update, args.force, args.client_pointers)
        if args.cleanup:
            result["cleanup"] = _cleanup_source()
    except Exception as exc:  # noqa: BLE001 - 统一收敛为错误输出
        if args.agent:
            print(json.dumps(
                {"installed": False, "error": {"message": str(exc)}},
                ensure_ascii=False, indent=2,
            ))
        else:
            print(f"[ERROR] {exc}", file=sys.stderr)
        return 1

    if args.agent:
        print(json.dumps(result, ensure_ascii=False, indent=2))
    else:
        label = _MODE_LABEL[result["mode"]]
        print(f"[OK] orchd 已{label}到 {result['orchd_dir']}")
        hooks = result.get("hooks_path") or {}
        if hooks.get("reason") == "set":
            print(f"    已启用仓库自带 hooks：core.hooksPath={hooks.get('hooks_path')}")
        elif hooks.get("reason") == "custom_hooks_path":
            print(f"    提示：{hooks.get('hint')}")
        if result.get("agents_entry") == "malformed_marker":
            print("    提示：AGENTS.md 的 orchd 标记区段不完整（缺 <!-- /orchd -->），"
                  "未改写文件；请人工修复后重跑")
        features_summary = result.get("features") or {}
        for item in features_summary.get("missing") or []:
            print(f"    缺件：feature={item['feature']} 期望路径="
                  f"{item['path']}（behavior={item['behavior']}）")
        degraded = [f["id"] for f in features_summary.get("features", [])
                    if f["host_behavior"] != "full"]
        if degraded:
            print(f"    特性行为汇总：degraded/unsupported = {_shorten_list(degraded)}")
        pointers = result.get("client_pointers") or {}
        if pointers.get("enabled"):
            kept = [rel for rel, status in pointers.get("files", {}).items()
                    if status == "kept_host_modified"]
            if kept:
                print(f"    提示：客户端指针保持宿主原样（未覆盖）：{_shorten_list(kept)}")
        # task-installer-overwrite-safety：人读模式不再是「静默覆盖」——宿主改动过的
        # shipped 文件被覆盖时，必须回显改动规模与备份目录（--agent 下仍走 JSON 字段）。
        modified = result.get("modified_shipped_files") or []
        overwritten = result.get("overwritten_host_files") or []
        if modified or overwritten:
            print(f"    提示：已覆盖宿主改动过的分发文件 {len(modified)} 个"
                  f"（旧版已备份到 {result.get('backup_dir')}）")
            if modified:
                print(f"    改动文件：{_shorten_list(modified)}")
            if overwritten:
                print(f"    同名冲突（宿主自建、本次已被分发版覆盖）："
                      f"{_shorten_list(overwritten)}")
        extras = result.get("host_extra_files") or []
        if extras:
            print(f"    提示：保留宿主自加文件 {len(extras)} 个（不属于分发计划，未改动）："
                  f"{_shorten_list(extras)}")
        # task-installer-stale-prune：本版已下架的分发文件清理结果必须回显，
        # 否则宿主无从知道哪些旧文件被删、是否备份。
        stale_report = result.get("stale_pruned") or {}
        stale_deleted = stale_report.get("deleted") or []
        stale_backed = stale_report.get("backed_up_deleted") or []
        if stale_deleted or stale_backed:
            print(f"    清理陈旧分发文件 {len(stale_deleted) + len(stale_backed)} 个"
                  f"（宿主改动过的 {len(stale_backed)} 个已备份）")
            if stale_deleted:
                print(f"    已删除：{_shorten_list(stale_deleted)}")
            if stale_backed:
                print(f"    改动后删除（备份见 {stale_report.get('backup_dir')}）："
                      f"{_shorten_list(stale_backed)}")
        elif stale_report.get("no_baseline"):
            print("    提示：无上一版安装清单，跳过陈旧文件清理（零删除）")
        stale_failed = stale_report.get("failed") or []
        if stale_failed:
            print(f"    警告：{len(stale_failed)} 个陈旧文件删除失败（已保留原文件）："
                  f"{_shorten_list(stale_failed)}")
        print(f"    下一步：{result['next']}")
    # 特性维度缺件 = 安装不完整（full 特性产物缺失）：安装本体已完成（清单/骨架
    # 均已落盘，可 --update 重试），但以非零退出向调用方暴露清单漂移。
    if not (result.get("features") or {}).get("ok", True):
        return 1
    return 0


if __name__ == "__main__":
    sys.exit(main())
