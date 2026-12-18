"""scripts/file_census.py — 文件/函数体量普查与尺寸棘轮（W7-Z2）。

把设计稿 §3.4 的临时 census 脚本固化为仓内工具，并加上**棘轮**语义：文件/总量只许降不许升，
超阈值函数只报告（不阻断）。
设计意图（`file-split-program` 第四波 C1–C7 已拆掉七个千行级模块，若不设棘轮，下一个千行
文件只是时间问题）：让「再次长回 1000+ 行」在 CI 与本地都**必然变红**，而不是靠事后普查发现。

口径：

- **文件级**：`len(src.splitlines())`（与 §3.4 的 `count("\\n") + (末尾无换行 ? 1 : 0)` 等价）。
- **函数级**：`end_lineno - lineno + 1`（含装饰器与 docstring，`ast` 口径）。
- **类级**：同函数级口径（本工具只统计、不设门禁——类体量由函数级间接约束）。
- 扫描根固定为 :data:`ROOTS`（`orchd/` `tests/` `scripts/`），排除 `__pycache__`。

棘轮判据（`--check`：文件级/总量级破坏即非零退出；函数级只报告）：

1. 已登记文件：当前行数 **≤** 基线值（只降不升）。
2. 未登记文件：当前行数 **≤** ``policy.file_max``（新增文件不得一落地就是巨无霸）。
3. 基线条目对应文件必须**仍存在**（删文件后忘收基线 ⇒ 判红，防基线虚胖）。
4. 超阈值函数**只报告不阻断**（task-census-ratchet-func-warn）：见 `function_warnings`。
5. 棘轮根内 ``.py`` **总行数只降不升**（task-total-budget-ratchet）：堵「净增代码无总量
   预算」缺口——把一个 600 行文件拆成两个 400 行文件（总量不变）不红，净增代码必红。
   totals 只登记棘轮根（``orchd/`` ``scripts/``，与判据①同口径，``tests/`` 加用例豁免）。
   **宽容面（如实声明）**：``census`` / 基线缺 ``totals`` 键时判据⑤跳过（旧基线兼容）；
   真实基线由 ``tests/test_file_census_ratchet.py`` 的 schema/实值双向测试钉住其存在与一致。

用法::

    python scripts/file_census.py                # Top 表（人读）
    python scripts/file_census.py --json         # 机器读（stdout 为 JSON）
    python scripts/file_census.py --check        # 棘轮校验（CI 用；本地由 pytest 守卫覆盖）

``--check`` 的输入是**基线 ∪ ``.orchd/shared/census.d/*.json`` 增量**（设计
``design/shared-surface-snapshot-design.md`` §4.3）：任务分支只新增一个增量文件登记本任务
新增（或删除）的文件，不再整文件重写 ``file-census-baseline.json``（generated 面，merge 点
物化）。增量只能登记**新**文件；调高既有文件配额仍只能走 ``--write --force-raise``。坏增量
以结构化问题报出并返回 2，不抛裸栈。
    python scripts/file_census.py --write        # 收基线（默认只许降/新增，调高需 --force-raise）
    python scripts/file_census.py --write --force-raise   # 调高既有配额（须在 PR 说明理由）

``--write`` 是唯一写基线的入口，**默认拒绝调高既有条目**（只允许收紧已有配额、登记新文件）：
该工具防的正是「体量悄悄长回去」，若 ``--write`` 能无声涨配额，棘轮等于没有。确需调高时
显式带 ``--force-raise``，让 diff 里出现这个字样可被审。CI 只跑 ``--check``（有守卫断言
ci.yml 不得出现 ``--write``）。
"""

from __future__ import annotations

import argparse
import json
import sys
from pathlib import Path
from collections.abc import Mapping, Sequence
from typing import Any

_ROOT = Path(__file__).resolve().parent.parent
if str(_ROOT) not in sys.path:  # 直接 ``python scripts/file_census.py`` 时自举仓根
    sys.path.insert(0, str(_ROOT))

from orchd.guards import census as _census  # noqa: E402  (须先自举 sys.path)

ROOTS = _census.DEFAULT_ROOTS
BASELINE_REL = _census.DEFAULT_BASELINE_REL
SCHEMA_VERSION = _census.SCHEMA_VERSION
FILE_MAX = _census.DEFAULT_FILE_MAX
FUNCTION_MAX = _census.DEFAULT_FUNCTION_MAX
CLASS_MAX = _census.DEFAULT_CLASS_MAX

# 棘轮（存量只降不升）只施加于**生产代码**：`tests/` 的体量增长是「加用例」的自然结果，
# 对它设只降不升会逼着每次加断言都去拆测试文件，成本高于收益；而本卡要防的复发（W6
# 拆掉七个千行级引擎模块）全部发生在 `orchd/`。`tests/` 仍被普查（`--top` 可见），且
# **新增文件 ≤ file_max** 这一条对全部 roots 生效（新写一个巨无霸测试文件同样拦）。
RATCHET_ROOTS = _census.DEFAULT_RATCHET_ROOTS

# 引擎仓策略：本脚本固定用上述常量；宿主侧同一套判据由
# ``orchd.guards.census`` 按 ``.orchd/shared/guards.json`` 选项驱动。
_ENGINE_POLICY = _census.ENGINE_POLICY


def repo_root() -> Path:
    """仓根：本文件在 ``<root>/scripts/`` 下。"""
    return Path(__file__).resolve().parent.parent


def _rel(path: Path, root: Path) -> str:
    return path.relative_to(root).as_posix()


def _root_totals(files: dict[str, int]) -> dict[str, int]:
    """棘轮根内 ``.py`` 总行数（判据⑤的量）：按 ``rel`` 前缀归根求和。"""
    return _census.root_totals(files, RATCHET_ROOTS)


def scan(root: Path) -> dict[str, Any]:
    """扫描 :data:`ROOTS` 下的 ``.py``，返回文件/函数/类三级体量。

    实现与宿主 ``census`` guard 共用 :func:`orchd.guards.census.scan_python`；
    本函数只固定引擎仓策略（:data:`ROOTS` / :data:`RATCHET_ROOTS` / 阈值常量）。
    """
    return _census.scan_python(root, _ENGINE_POLICY)


def build_baseline(census: dict[str, Any]) -> dict[str, Any]:
    """生成基线（与宿主 guard 共用 :func:`orchd.guards.census.build_baseline`）。"""
    return _census.build_baseline(census, _ENGINE_POLICY)


def load_baseline(path: Path) -> dict[str, Any]:
    return _census.load_baseline_file(path)


def dump_baseline(baseline: dict[str, Any], path: Path) -> None:
    _census.dump_baseline_file(baseline, path)


_NOISE_BAND = _census.DEFAULT_CENSUS_NOISE_LINES


def _in_ratchet(rel: str) -> bool:
    """``rel`` 是否落在棘轮根内（``orchd/`` / ``scripts/``）；函数键按 ``路径::名`` 取路径。"""
    return _census.in_ratchet(rel, RATCHET_ROOTS)


def check(census: dict[str, Any], baseline: dict[str, Any]) -> list[str]:
    """棘轮校验，返回违规项（空表示通过）。判据见模块 docstring。"""
    return _census.check_census(census, baseline, ratchet_roots=RATCHET_ROOTS)


def function_warnings(census: dict[str, Any], baseline: dict[str, Any]) -> list[str]:
    """函数级超限只报告：列出棘轮根内所有超过 function_max 的函数。"""
    return _census.function_warnings(census, baseline, ratchet_roots=RATCHET_ROOTS)

def _top(rows: dict[str, int], limit: int) -> list[tuple[int, str]]:
    return sorted(((v, k) for k, v in rows.items()), reverse=True)[:limit]


def _print_report(census: dict[str, Any], top: int) -> None:
    files = census["files"]
    functions = census["functions"]
    classes = census["classes"]
    print(f"== files > {FILE_MAX} lines ==")
    for lines, rel in _top({k: v for k, v in files.items() if v > FILE_MAX}, top):
        print(f"{lines:6d}  {rel}")
    print(f"== functions > {FUNCTION_MAX} lines ==")
    for lines, key in _top({k: v for k, v in functions.items() if v > FUNCTION_MAX}, top):
        print(f"{lines:6d}  {key}")
    print(f"== classes > {CLASS_MAX} lines ==")
    for lines, key in _top({k: v for k, v in classes.items() if v > CLASS_MAX}, top):
        print(f"{lines:6d}  {key}")
    print(
        f"== totals == files {len(files)} / functions {len(functions)} / classes {len(classes)}"
    )


def _only_write_plan(
    previous: dict[str, Any],
    fresh: dict[str, Any],
    selectors: list[str],
    file_max: int,
) -> tuple[dict[str, Any], list[str], list[str], list[str]]:
    """``--write --only`` 的合并计划：只更新选中文件（含其函数项）+ totals。

    返回 ``(merged, raised, new_over, missing)``。``raised/new_over`` 只针对
    选中项与 totals 变化，未选中的历史调高不会阻断本次收紧。
    """
    merged = json.loads(json.dumps(previous))
    merged.setdefault("files", {})
    merged.setdefault("functions", {})
    fresh_files = fresh.get("files") or {}
    fresh_funcs = fresh.get("functions") or {}
    selected_files: set[str] = set()
    missing: list[str] = []
    for raw in selectors:
        sel = str(raw).replace("\\", "/").strip()
        # AC3：只接受棘轮根（orchd/ scripts/）内的选择项；tests/ 不在棘轮口径内，
        # 无法表达「收紧/放宽」，必须显式拒绝而非静默写入快照。
        if not _in_ratchet(sel):
            missing.append(f"{raw}（非棘轮路径，仅支持 {'/ '.join(RATCHET_ROOTS)}）")
            continue
        if "::" in sel:
            if sel not in fresh_funcs and sel not in merged["functions"]:
                missing.append(raw)
                continue
            if sel in fresh_funcs:
                merged["functions"][sel] = fresh_funcs[sel]
            else:
                merged["functions"].pop(sel, None)
            continue
        if sel not in fresh_files and sel not in merged["files"]:
            missing.append(raw)
            continue
        selected_files.add(sel)
        if sel in fresh_files:
            merged["files"][sel] = fresh_files[sel]
        else:
            merged["files"].pop(sel, None)
        # 文件级选择连带该文件的函数项：先清旧，再从 fresh 补回。
        prefix = sel + "::"
        for key in [k for k in merged["functions"] if k.startswith(prefix)]:
            merged["functions"].pop(key, None)
        for key, value in fresh_funcs.items():
            if key.startswith(prefix):
                merged["functions"][key] = value
    previous_files = previous.get("files") or {}
    raised, new_over = [], []
    for key in sorted(selected_files):
        old = previous_files.get(key)
        new = merged["files"].get(key)
        if new is None:
            continue
        if old is not None and new > old + _NOISE_BAND and _in_ratchet(key):
            raised.append(f"raise files:{key} {old} -> {new}")
        if old is None and new > file_max:
            new_over.append(f"new-over files:{key} {new} > {file_max}")
    # 函数级只报告：--write 不再对函数调高/新增单独设闸（函数增长会抬高文件行数
    # 与总量，仍由 files 段与下面的 totals 段兜底）。
    # totals 以合并后的 files 重算（保持所选文件与总量一致）；只对真实增量设闸。
    merged["totals"] = _root_totals(merged["files"])
    previous_totals = previous.get("totals") or {}
    if previous_totals:
        for root, current in sorted(merged["totals"].items()):
            cap = previous_totals.get(root)
            if cap is not None and current > cap + _NOISE_BAND:
                raised.append(f"raise totals:{root} {cap} -> {current}")
    return merged, raised, new_over, missing


def _ratchet_gate(
    previous: dict[str, Any],
    fresh: dict[str, Any],
    policy: Any,
) -> list[dict[str, Any]]:
    """统一分级棘轮判定（始终按写路径），返回逐条 decision。"""
    return _census.ratchet_decisions(previous, fresh, policy, write=True)


def _print_hard_max_block(blocked: Sequence[Mapping[str, Any]]) -> None:
    print(
        "[file-census] 拒绝写入：以下条目越过 limits.hard_max（waiver 也不放行）：",
        file=sys.stderr,
    )
    for item in blocked:
        print(
            f"  {item.get('target')} {item.get('old')} -> {item.get('new')}"
            f"（hard_limit={item.get('hard_limit')}）",
            file=sys.stderr,
        )


def _enforce_force_raise_waiver(
    waiver_id: str | None, root: Path, baseline_path: Path) -> bool:
    """``--force-raise`` 门禁：必须引用一条有效 ``census_force_raise`` waiver。

    返回 True 放行；False 已打印错误，调用方返回非零。
    跳过条件（无真实审批面）：
    - 仓内无 ``.orchd``（独立普查 / 测试夹具）；
    - ``--baseline`` 被显式覆盖且指向仓外（测试用临时基线，不走账本）。
    """
    orchd_dir = root / ".orchd"
    if not orchd_dir.is_dir():
        return True
    # --baseline 覆盖到仓外 ⇒ 测试/调试路径，没有可校验的账本上下文。
    try:
        baseline_path.resolve().relative_to(root.resolve())
    except ValueError:
        return True
    if not waiver_id:
        print(
            "[file-census] --force-raise 必须带 --waiver <id>（task-waiver-ledger）。\n"
            "  申请：orchd policy waive --kind census_force_raise "
            "--target <路径> --reason <理由>",
            file=sys.stderr,
        )
        return False
    try:
        from orchd import policy
    except Exception as exc:  # noqa: BLE001 - 环境异常直接透传给 stderr
        print(f"[file-census] 无法加载 policy 账：{exc}", file=sys.stderr)
        return False
    digest: str | None = None
    try:
        from orchd.facts import code_digest as _code_digest

        digest = _code_digest(root)
    except Exception:  # noqa: BLE001 - 无源码树（测试夹具）时不强制摘要校验
        digest = None
    try:
        policy.require_valid(
            orchd_dir,
            waiver_id,
            kind="census_force_raise",
            apply_command_hint="python scripts/file_census.py --write --force-raise ...",
            code_digest=digest,
        )
    except Exception as exc:  # noqa: BLE001 - policy.require_valid 抛 OrchdError
        print(f"[file-census] waiver 校验失败：{exc}", file=sys.stderr)
        return False
    return True


def _materialize_policy(args: argparse.Namespace) -> Any:
    """``--materialize`` 的策略：引擎默认 + 调用方声明的根/阈值/增量目录。"""
    policy = _ENGINE_POLICY
    overrides: dict[str, Any] = {}
    if args.roots:
        overrides["roots"] = tuple(
            item.strip() for item in str(args.roots).split(",") if item.strip()
        )
    if args.delta_dir:
        overrides["delta_dir"] = str(args.delta_dir)
    for field in ("file_max", "function_max", "class_max"):
        value = getattr(args, field)
        if value is not None:
            overrides[field] = int(value)
    if not overrides:
        return policy
    from dataclasses import replace

    return replace(policy, **overrides)


def _materialize(
    args: argparse.Namespace,
    root: Path,
    census: dict[str, Any],
    baseline_path: Path,
    policy: Any,
) -> int:
    """merge 点物化：按合并后全树重算基线，标准输出为 delta 报告。

    与 ``--write`` 的区别：``--write`` 是人类收基线的入口，严格棘轮（任何调高都
    拒绝）；合并物化是「按合并后事实重算」，只在**新文件跨过 ``file_max``** 时
    要求 waiver（exit 3 + ``code=waiver_required``），其余增减如实写入 delta 报告
    供 merge 审计。首次启用需要一次性追平既有基线时，带 ``--force-raise --waiver
    <id>`` 引用审批账放行（与 ``--write`` 共用同一门禁），放行结果在 delta 里带
    ``waiver_id``。增量吸收由调用方（merge_run）在提交后负责，本模式不删增量。
    """
    previous = load_baseline(baseline_path) if baseline_path.is_file() else {}
    fresh = _census.build_baseline(census, policy)
    delta = _census.baseline_delta(previous, fresh, policy)
    blocked = _census.ratchet_blocked(delta.get("ratchet") or [])
    if blocked:
        if args.json:
            print(json.dumps(
                {"ok": False, "code": "hard_max_exceeded",
                 "baseline": baseline_path.as_posix(), "delta": delta,
                 "blocked": blocked}, ensure_ascii=False))
        else:
            _print_hard_max_block(blocked)
        return 3
    if delta["requires_waiver"]:
        if args.force_raise and _enforce_force_raise_waiver(
            args.waiver, root, baseline_path
        ):
            delta["waiver_id"] = args.waiver
            written = previous != fresh
            if written:
                dump_baseline(fresh, baseline_path)
            payload = {
                "ok": True,
                "baseline": baseline_path.as_posix(),
                "written": written,
                "delta": delta,
                "waiver_id": args.waiver,
            }
            print(
                json.dumps(payload, ensure_ascii=False)
                if args.json
                else f"[file-census] 合并物化完成（waiver {args.waiver}）："
                f"{baseline_path.name}（{delta['summary']}）"
            )
            return 0
        payload = {
            "ok": False,
            "code": "waiver_required",
            "baseline": baseline_path.as_posix(),
            "delta": delta,
        }
        print(
            json.dumps(payload, ensure_ascii=False)
            if args.json
            else f"[file-census] 合并后基线需要 waiver：{delta['summary']}"
        )
        return 3
    written = previous != fresh
    if written:
        dump_baseline(fresh, baseline_path)
    payload = {
        "ok": True,
        "baseline": baseline_path.as_posix(),
        "written": written,
        "delta": delta,
    }
    print(
        json.dumps(payload, ensure_ascii=False)
        if args.json
        else f"[file-census] 合并物化完成：{baseline_path.name}（{delta['summary']}）"
    )
    return 0


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="文件/函数体量普查与尺寸棘轮（W7-Z2）")
    group = parser.add_mutually_exclusive_group()
    group.add_argument("--check", action="store_true", help="与基线比对（棘轮），破坏即非零退出")
    group.add_argument("--write", action="store_true", help="重写基线（默认只许收紧/新增）")
    group.add_argument(
        "--materialize",
        action="store_true",
        help="merge 物化：按合并后全树重算基线并输出 delta 报告（不吸收 census 增量）",
    )
    parser.add_argument(
        "--force-raise", action="store_true",
        help="配合 --write/--materialize：允许调高既有配额（须带 --waiver 引用有效审批账）",
    )
    parser.add_argument(
        "--waiver", default=None, metavar="WAIVER_ID",
        help="放宽审批账 id（--force-raise 必填；由 `orchd policy waive` 申请）",
    )
    parser.add_argument(
        "--only", action="append", default=[], metavar="PATH",
        help="配合 --write：只重写指定文件（可重复；同时更新该文件的函数项与 "
        "totals 派生值）。未指定时保持全量重写语义",
    )
    parser.add_argument("--json", action="store_true", help="输出 census JSON 到 stdout")
    parser.add_argument("--top", type=int, default=15, help="人读模式的 TopN（默认 15）")
    parser.add_argument(
        "--baseline", default=None,
        help="基线路径（默认仓根 file-census-baseline.json）",
    )
    parser.add_argument(
        "--root", default=None,
        help="被普查的仓根（默认本脚本所在仓；merge 物化时指向主工作树）",
    )
    parser.add_argument(
        "--delta-dir", default=None,
        help="增量目录（--materialize 时由调用方声明，默认 .orchd/shared/census.d）",
    )
    parser.add_argument(
        "--file-max", type=int, default=None, help="文件行数上限（--materialize 用）",
    )
    parser.add_argument(
        "--function-max", type=int, default=None, help="函数行数上限（--materialize 用）",
    )
    parser.add_argument(
        "--class-max", type=int, default=None, help="类行数上限（--materialize 用）",
    )
    parser.add_argument(
        "--roots", default=None,
        help="逗号分隔的普查根（--materialize 用，默认 orchd,tests,scripts）",
    )
    args = parser.parse_args(argv)

    root = Path(args.root).resolve() if args.root else repo_root()
    policy = _materialize_policy(args) if args.materialize else _ENGINE_POLICY
    census = _census.scan_python(root, policy)
    baseline_path = Path(args.baseline) if args.baseline else root / BASELINE_REL

    if args.materialize:
        return _materialize(args, root, census, baseline_path, policy)

    if args.only and not args.write:
        print("[file-census] --only 仅配合 --write 使用", file=sys.stderr)
        return 2

    if args.write:
        fresh = build_baseline(census)
        raised: list[str] = []
        new_over: list[str] = []
        file_max = int((fresh.get("policy") or {}).get("file_max", FILE_MAX))
        if args.only:
            if not baseline_path.is_file():
                print(
                    f"[file-census] --only 需要既有基线（当前缺失：{baseline_path}）",
                    file=sys.stderr,
                )
                return 2
            previous = load_baseline(baseline_path)
            merged, raised, new_over, missing = _only_write_plan(
                previous, fresh, args.only, file_max)
            if missing:
                print(
                    "[file-census] --only 命中失败：以下路径不在基线或当前 census 中：",
                    file=sys.stderr,
                )
                for item in missing:
                    print(f"  {item}", file=sys.stderr)
                return 2
            blocked = _census.ratchet_blocked(
                _ratchet_gate(previous, merged, _ENGINE_POLICY))
            if blocked:
                _print_hard_max_block(blocked)
                return 3
            if (raised or new_over) and not args.force_raise:
                print(
                    "[file-census] 拒绝重写：--only 选中项会放宽棘轮"
                    "（收紧/等价条目可裸写，放宽须 --force-raise）：",
                    file=sys.stderr,
                )
                for item in raised + new_over:
                    print(f"  {item}", file=sys.stderr)
                return 3
            if args.force_raise:
                # task-waiver-ledger：实际放宽必须引用有效 census_force_raise waiver
                # （无放宽的纯收紧/登记走 force-raise 时不触发，保持既有 --only 行为）。
                if (raised or new_over) and not _enforce_force_raise_waiver(
                    args.waiver, root, baseline_path):
                    return 3
                print("[file-census] --force-raise 生效，本次放宽条目：")
                for item in raised + new_over or ["（无放宽，纯收紧/登记）"]:
                    print(f"  {item}")
            dump_baseline(merged, baseline_path)
            over_files = sum(1 for v in merged["files"].values() if v > FILE_MAX)
            over_funcs = sum(
                1 for v in merged["functions"].values() if v > FUNCTION_MAX)
            totals = merged.get("totals") or {}
            totals_text = " / ".join(
                f"{root} {lines}" for root, lines in sorted(totals.items()))
            print(
                f"[file-census] 基线已按 --only 重写：{baseline_path.name} "
                f"（{len(args.only)} 个选择项；> {FILE_MAX} 行文件 {over_files} 个，"
                f"> {FUNCTION_MAX} 行函数 {over_funcs} 个"
                + (f"；总量预算 {totals_text}" if totals_text else "")
                + "）"
            )
            return 0
        if baseline_path.is_file():
            previous = load_baseline(baseline_path)
            # 函数级只报告（task-census-ratchet-func-warn）：--write 不再为函数调高/新增
            # 单独设闸；函数增长会抬高所在文件行数与总量，仍由下面两段兜底。
            old = previous.get("files") or {}
            new = fresh.get("files") or {}
            for key, cap in sorted(old.items()):
                current = new.get(key)
                # 只有棘轮根内的调高才算「放宽」；`tests/` 长胖不是放宽（它本就不受
                # 只降不升约束），否则缩小测试文件也会被逼着 `--force-raise`。
                if current is not None and current > cap + _NOISE_BAND and _in_ratchet(key):
                    raised.append(f"raise files:{key} {cap} -> {current}")
            # 闸门必须对称：**新键超阈值**同样是一次静默放宽（否则「新增 5000 行文件后
            # 跑一次 --write」就能把判据②当场解除，且不触发任何提示）。
            for key, current in sorted(new.items()):
                if key not in old and current > file_max:
                    new_over.append(f"new-over files:{key} {current} > {file_max}")
            # 总量预算同口径对称闸门（判据⑤，task-total-budget-ratchet）：previous 已有
            # totals 且 fresh 调高 ⇒ 放宽须 --force-raise；previous 无 totals（首次登记）
            # 免闸——新增约束不是放宽。
            prev_totals = previous.get("totals") or {}
            for root_name, current in sorted((fresh.get("totals") or {}).items()):
                cap = prev_totals.get(root_name)
                if cap is not None and current > cap + _NOISE_BAND:
                    raised.append(f"raise totals:{root_name} {cap} -> {current}")
        if baseline_path.is_file():
            blocked = _census.ratchet_blocked(
                _ratchet_gate(previous, fresh, _ENGINE_POLICY))
            if blocked:
                _print_hard_max_block(blocked)
                return 3
        if (raised or new_over) and not args.force_raise:
            print(
                "[file-census] 拒绝重写：本次重写会放宽棘轮（--write 默认只许收紧）。"
                "\n  确需放宽请显式 `--force-raise` 并在 PR 说明理由：",
                file=sys.stderr,
            )
            for item in raised + new_over:
                print(f"  {item}", file=sys.stderr)
            return 3
        if args.force_raise:
            # task-waiver-ledger：实际放宽必须引用有效 census_force_raise waiver
            # （无放宽的纯收紧/登记走 force-raise 时不触发，保持既有 --write 行为）。
            if (raised or new_over) and not _enforce_force_raise_waiver(
                args.waiver, root, baseline_path):
                return 3
            # force 路径也必须逐条留痕：否则「一次 --force-raise 夹带任意多笔调高」无审计面。
            print("[file-census] --force-raise 生效，本次放宽条目：")
            for item in raised + new_over or ["（无放宽，纯收紧/登记）"]:
                print(f"  {item}")
        dump_baseline(fresh, baseline_path)
        # 全量重写已把磁盘现状吸收进基线；残留增量不删，下一轮 --check 会立即
        # 按「基线 ∪ 增量」重放旧登记（如重复 added 与 totals 叠加）判红。
        deleted, delta_problems = _census.absorb_deltas(root)
        if deleted or delta_problems:
            print(
                f"[file-census] 已吸收并删除 census 增量 {len(deleted)} 个"
                + (f"（保留坏增量 {len(delta_problems)} 个，须先修正）" if delta_problems else "")
            )
            for problem in delta_problems:
                print(f"  {problem.reason}: {problem.message}", file=sys.stderr)
        over_files = sum(1 for v in fresh["files"].values() if v > FILE_MAX)
        over_funcs = len(fresh["functions"])
        totals = fresh.get("totals") or {}
        totals_text = " / ".join(f"{root} {lines}" for root, lines in sorted(totals.items()))
        print(
            f"[file-census] 基线已重写：{baseline_path.name} "
            f"（> {FILE_MAX} 行文件 {over_files} 个，> {FUNCTION_MAX} 行函数 {over_funcs} 个"
            + (f"；总量预算 {totals_text}" if totals_text else "")
            + "）"
        )
        return 0

    if args.check:
        if not baseline_path.is_file():
            print(f"[file-census] 基线缺失：{baseline_path}", file=sys.stderr)
            return 2
        baseline = load_baseline(baseline_path)
        # 检查输入 = 基线 ∪ census.d/*（任务分支只写增量，基线在 merge 点物化）。
        merged = _census.merged_check_baseline(root, baseline, census)
        if not merged.ok:
            problems = [problem.as_dict() for problem in merged.problems]
            if args.json:
                print(json.dumps({"delta_problems": problems}, ensure_ascii=False, indent=2))
            else:
                print(
                    f"[file-census] census 增量不可用（{len(problems)} 项）：",
                    file=sys.stderr,
                )
                for item in problems:
                    print(f"  {item['reason']}: {item['message']}", file=sys.stderr)
            return 2
        violations = check(census, merged.baseline)
        warnings = function_warnings(census, merged.baseline)
        if args.json:
            print(json.dumps({"violations": violations, "warnings": warnings},
                             ensure_ascii=False, indent=2))
            return 1 if violations else 0
        for label, items in (("违规", violations), ("函数级超限（仅报告）", warnings)):
            if not items:
                continue
            print(f"[file-census] {label}（{len(items)} 项）：", file=sys.stderr)
            for item in items:
                print(f"  {item}", file=sys.stderr)
        if violations:
            print(
                "[file-census] 修法：拆小文件（首选）；确无空间时人工 `--write`"
                " 收基线并在 PR 说明。",
                file=sys.stderr,
            )
            return 1
        base_files = baseline.get("files") or {}
        shrinkable = [
            rel for rel, cap in base_files.items()
            if census["files"].get(rel) is not None and census["files"][rel] < cap
        ]
        print("[file-census] 尺寸棘轮通过（文件级/总量级无违规）")
        if shrinkable:
            print(
                f"[file-census] 提示：{len(shrinkable)} 个文件已低于基线配额，"
                "可 `--write` 收紧（棘轮只有收紧后才永久生效）。"
            )
        return 0

    if args.json:
        print(json.dumps(census, ensure_ascii=False, indent=2, sort_keys=True))
        return 0

    _print_report(census, args.top)
    return 0


if __name__ == "__main__":
    sys.exit(main())
