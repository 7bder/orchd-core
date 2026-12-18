"""宿主 guard ``census``：文件 / 函数体量棘轮（宿主可配置）。

把引擎 ``scripts/file_census.py`` 的尺寸棘轮泛化为宿主可声明的普查策略：宿主在
``.orchd/shared/guards.json`` 为 ``census`` 登记 ``roots`` / ``file_max`` / ``baseline``
等选项，done 期按该策略扫描宿主 ``.py`` 并与宿主基线比对，报出已登记文件回升 / 新增
文件超阈值 / 基线幽灵条目 / 棘轮根总行数回升；函数级超限只作为 warnings 报告。

配置示例（选项字段在本 guard 内校验，非法即降级留痕、不阻断）::

    {"guards": {"census": {"mode": "warn", "roots": ["src", "tests"],
                           "file_max": 400, "baseline": "file-census-baseline.json"}}}

可选键见下方 ``OPTION_*`` 常量，缺省值与引擎仓一致。

纪律：只读（不写盘、不起子进程）；基线缺失视为「尚未登记棘轮」，返回空
（``not_applicable``）不误红；扫描 / 解析异常降级留痕、不阻断 done。写基线默认只许
收紧，调高 / 新增大文件须显式 ``force_raise``。

增量双读（``design/shared-surface-snapshot-design.md`` §4.3）：门禁输入 = 基线
``policy.baseline_rel`` **∪** ``<delta_dir>/*.json``。增量每任务一个 disjoint 新文件
（引擎仓为 ``.orchd/shared/census.d/<task>.json``，本卡新增写入面），任务分支不再整文件
重写基线。增量只能**登记新文件**（``added_files``）或**摘下已登记文件**（``removed_files``）：
调高既有文件配额仍只能走 ``write_baseline(force_raise=True)``；坏增量以结构化
``CensusDeltaProblem`` 返回（同 E039 档，由 guard/CLI 呈现，不抛裸栈），删除增量后
行为与旧版逐字等价。
"""

from __future__ import annotations

import ast
import json
import re
from collections.abc import Mapping, Sequence
from dataclasses import dataclass
from pathlib import Path
from typing import Any

from orchd import policy
from orchd.errors import OrchdError
from orchd.pysource import read_source, record_degraded, source_error
from orchd.policy import limits as policy_limits
from orchd.guards import (
    MODE_OFF,
    GuardEvalContext,
    GuardFinding,
    load_guards_config,
    register_guard_evaluator,
)
from orchd.ledger import _write_text_atomic
from orchd.lockfile import ExclusiveFileLock
from orchd.metrics import input_digest
from orchd.surface_writer import CENSUS_JSON, write_json_surface

# 基线 schema 版本、默认普查目录 / 只降不升目录 / 阈值 / 基线路径，均与引擎同构。
# task-policy-limits-wire：三条体量阈值真源 = ``orchd/policy`` 注册表
# （``census.*_max_lines``），本域保留同名常量供策略构造按名取用。
SCHEMA_VERSION = 1
DEFAULT_ROOTS = ("orchd", "tests", "scripts")
DEFAULT_RATCHET_ROOTS = ("orchd", "scripts")
DEFAULT_FILE_MAX = int(policy.value("census.file_max_lines"))
DEFAULT_FUNCTION_MAX = int(policy.value("census.function_max_lines"))
DEFAULT_CLASS_MAX = int(policy.value("census.class_max_lines"))
DEFAULT_CENSUS_NOISE_LINES = int(policy.value("ratchet.census_noise_lines"))
DEFAULT_BASELINE_REL = "file-census-baseline.json"
#: census 增量目录（相对项目根；每任务一个 ``<task>.json``，merge 点物化后删除）。
DEFAULT_DELTA_DIR_REL = ".orchd/shared/census.d"
CENSUS_FACE = "census"
#: 任务标识：与增量文件名同口径（小写 kebab-case）。
_TASK_ID_RE = re.compile(r"^[a-z0-9][a-z0-9-]*$")

# 配置选项键（未知键视为配置错误，避免拼写造成静默漏跑）。
OPTION_ROOTS = "roots"
OPTION_RATCHET_ROOTS = "ratchet_roots"
OPTION_FILE_MAX = "file_max"
OPTION_FUNCTION_MAX = "function_max"
OPTION_CLASS_MAX = "class_max"
OPTION_BASELINE = "baseline"
OPTION_DELTA_DIR = "delta_dir"

KNOWN_OPTIONS = frozenset(
    {OPTION_ROOTS, OPTION_RATCHET_ROOTS, OPTION_FILE_MAX,
     OPTION_FUNCTION_MAX, OPTION_CLASS_MAX, OPTION_BASELINE, OPTION_DELTA_DIR}
)


class CensusGuardConfigError(ValueError):
    """``census`` guard 选项非法（降级留痕用；不是引擎错误码）。"""


class CensusWriteBlocked(ValueError):
    """写基线会放宽棘轮且未显式 ``force_raise``（``raised`` / ``new_over`` 记明细）。"""

    def __init__(
        self,
        message: str,
        *,
        raised: list[str],
        new_over: list[str],
        ratchet: list[dict[str, Any]] | None = None,
    ) -> None:
        super().__init__(message)
        self.raised = raised
        self.new_over = new_over
        self.ratchet = ratchet or []


@dataclass(frozen=True)
class CensusPolicy:
    """一次普查使用的策略（全部字段来自宿主配置或默认值）。"""

    roots: tuple[str, ...] = DEFAULT_ROOTS
    ratchet_roots: tuple[str, ...] = DEFAULT_RATCHET_ROOTS
    file_max: int = DEFAULT_FILE_MAX
    function_max: int = DEFAULT_FUNCTION_MAX
    class_max: int = DEFAULT_CLASS_MAX
    baseline_rel: str = DEFAULT_BASELINE_REL
    delta_dir: str = DEFAULT_DELTA_DIR_REL

    def as_baseline_policy(self) -> dict[str, Any]:
        """转成基线 ``policy`` 段（与引擎基线同构）。"""
        return {
            "roots": list(self.roots),
            "ratchet_roots": list(self.ratchet_roots),
            "file_max": self.file_max,
            "function_max": self.function_max,
            "class_max": self.class_max,
        }


# 引擎仓默认策略（``scripts/file_census.py`` 直接复用）。
ENGINE_POLICY = CensusPolicy()


def _normalize_rel_path(raw: Any, *, field: str) -> str:
    """校验仓库相对路径（POSIX 归一、拒绝绝对路径 / 盘符 / ``..``）。"""
    if not isinstance(raw, str) or not raw.strip():
        raise CensusGuardConfigError(f"{field} 必须是非空字符串（仓库相对路径）")
    text = raw.strip().replace("\\", "/")
    if text.startswith("/"):
        raise CensusGuardConfigError(f"{field} 必须是仓库相对路径：{raw!r}")
    if ":" in text:
        raise CensusGuardConfigError(f"{field} 必须是仓库相对路径：{raw!r}")
    parts = [part for part in text.split("/") if part not in ("", ".")]
    if not parts or ".." in parts:
        raise CensusGuardConfigError(f"{field} 必须是仓库相对路径：{raw!r}")
    return "/".join(parts)


def _normalize_roots(raw: Any, *, field: str) -> tuple[str, ...]:
    """校验目录清单：非空字符串列表，逐项归一为相对目录。"""
    if not isinstance(raw, (list, tuple)) or not raw:
        raise CensusGuardConfigError(f"{field} 必须是非空字符串列表")
    roots: list[str] = []
    for item in raw:
        normalized = _normalize_rel_path(item, field=field)
        if normalized not in roots:
            roots.append(normalized)
    return tuple(roots)


def _normalize_positive_int(raw: Any, *, field: str) -> int:
    """校验正整数阈值（``bool`` 是 ``int`` 子类，须显式拒绝）。"""
    if isinstance(raw, bool) or not isinstance(raw, int):
        raise CensusGuardConfigError(f"{field} 必须是正整数：{raw!r}")
    if raw <= 0:
        raise CensusGuardConfigError(f"{field} 必须是正整数：{raw!r}")
    return raw


def parse_policy(options: Mapping[str, Any] | None) -> CensusPolicy:
    """把 ``guards.json`` 里 ``census`` 的选项解析为 :class:`CensusPolicy`。

    Raises:
        CensusGuardConfigError: 未知选项键 / 类型或取值非法。
    """
    if options is None:
        return ENGINE_POLICY
    if not isinstance(options, Mapping):
        raise CensusGuardConfigError("census 选项必须是对象")
    unknown = sorted(set(options) - KNOWN_OPTIONS)
    if unknown:
        raise CensusGuardConfigError(f"census 存在未知选项：{unknown}")
    roots = (
        _normalize_roots(options[OPTION_ROOTS], field=OPTION_ROOTS)
        if OPTION_ROOTS in options
        else DEFAULT_ROOTS
    )
    ratchet_roots = (
        _normalize_roots(options[OPTION_RATCHET_ROOTS], field=OPTION_RATCHET_ROOTS)
        if OPTION_RATCHET_ROOTS in options
        else DEFAULT_RATCHET_ROOTS
    )
    file_max = (
        _normalize_positive_int(options[OPTION_FILE_MAX], field=OPTION_FILE_MAX)
        if OPTION_FILE_MAX in options
        else DEFAULT_FILE_MAX
    )
    function_max = (
        _normalize_positive_int(options[OPTION_FUNCTION_MAX], field=OPTION_FUNCTION_MAX)
        if OPTION_FUNCTION_MAX in options
        else DEFAULT_FUNCTION_MAX
    )
    class_max = (
        _normalize_positive_int(options[OPTION_CLASS_MAX], field=OPTION_CLASS_MAX)
        if OPTION_CLASS_MAX in options
        else DEFAULT_CLASS_MAX
    )
    baseline_rel = (
        _normalize_rel_path(options[OPTION_BASELINE], field=OPTION_BASELINE)
        if OPTION_BASELINE in options
        else DEFAULT_BASELINE_REL
    )
    delta_dir = (
        _normalize_rel_path(options[OPTION_DELTA_DIR], field=OPTION_DELTA_DIR)
        if OPTION_DELTA_DIR in options
        else DEFAULT_DELTA_DIR_REL
    )
    return CensusPolicy(
        roots=roots,
        ratchet_roots=ratchet_roots,
        file_max=file_max,
        function_max=function_max,
        class_max=class_max,
        baseline_rel=baseline_rel,
        delta_dir=delta_dir,
    )


def _relative(path: Path, root: Path) -> str:
    return path.relative_to(root).as_posix()


def root_totals(files: Mapping[str, int], ratchet_roots: tuple[str, ...]) -> dict[str, int]:
    """棘轮根内 ``.py`` 总行数（判据⑤的量）：按 ``rel`` 前缀归根求和。"""
    return {
        root: sum(v for k, v in files.items() if k.startswith(f"{root}/"))
        for root in ratchet_roots
    }


def scan_python(project_root: Path, policy: CensusPolicy) -> dict[str, Any]:
    """扫描 ``policy.roots`` 下的 ``.py``，返回文件 / 函数 / 类三级体量。

    口径同引擎 ``scan``：文件级 ``len(src.splitlines())``；函数 / 类级
    ``end_lineno - lineno + 1``；跳过 ``__pycache__`` 与语法错文件。

    ``inputs_digest`` 走 ``input_digest(..., normalize_eol=True)``：摘要度量的是
    入库内容，与检出换行口径解耦（同一份 HEAD 在 CRLF 工作副本与 LF 归档算出
    同一值），与 coverage / stable-ref 两条基线同源。
    """
    files: dict[str, int] = {}
    functions: dict[str, int] = {}
    classes: dict[str, int] = {}
    for name in policy.roots:
        base = project_root / name
        if not base.is_dir():
            continue
        for path in sorted(base.rglob("*.py")):
            if "__pycache__" in path.parts:
                continue
            rel = _relative(path, project_root)
            try:
                source = read_source(path)
            except OrchdError as exc:
                record_degraded(exc)
                continue
            files[rel] = len(source.splitlines())
            try:
                tree = ast.parse(source, filename=str(path))
            except (SyntaxError, ValueError) as exc:
                record_degraded(source_error(path, exc, reason="syntax"))
                continue
            for node in ast.walk(tree):
                if not isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef, ast.ClassDef)):
                    continue
                span = (node.end_lineno or node.lineno) - node.lineno + 1
                key = f"{rel}::{node.name}"
                if isinstance(node, ast.ClassDef):
                    classes[key] = span
                else:
                    functions[key] = span
    return {
        "files": files,
        "functions": functions,
        "classes": classes,
        "totals": root_totals(files, policy.ratchet_roots),
        "inputs_digest": input_digest(project_root, sorted(files), normalize_eol=True),
    }


def in_ratchet(rel: str, ratchet_roots: tuple[str, ...]) -> bool:
    """``rel`` 是否落在棘轮根内（函数键按 ``路径::名`` 取路径部分）。"""
    path = rel.split("::", 1)[0]
    return any(path.startswith(f"{root}/") for root in ratchet_roots)


def build_baseline(census: Mapping[str, Any], policy: CensusPolicy) -> dict[str, Any]:
    """由一次普查生成基线（``files`` 为全量快照，``functions`` 只登记超阈值项）。

    普查结果带 ``inputs_digest`` 时原样落入基线（源码树摘要）；手构 census
    （无该键）时基线同样不写摘要——旧文件 / 降级路径按「未知」处理。
    """
    functions = census.get("functions") or {}
    baseline: dict[str, Any] = {
        "schema_version": SCHEMA_VERSION,
        "policy": policy.as_baseline_policy(),
        "files": {rel: lines for rel, lines in sorted((census.get("files") or {}).items())},
        "functions": {
            key: lines
            for key, lines in sorted(functions.items())
            if lines > policy.function_max and in_ratchet(key, policy.ratchet_roots)
        },
        "totals": dict(
            census.get("totals") or root_totals(census.get("files") or {}, policy.ratchet_roots)
        ),
    }
    digest = census.get("inputs_digest")
    if isinstance(digest, str) and digest:
        baseline["inputs_digest"] = digest
    return baseline


def load_baseline_file(path: Path) -> dict[str, Any]:
    """读取基线 JSON（不做 schema 深校验；判据按 ``get`` 宽容读取）。"""
    return json.loads(path.read_text(encoding="utf-8"))


def dump_baseline_file(baseline: Mapping[str, Any], path: Path) -> None:
    """写基线 JSON（surface_writer 契约 + 原子写：半截写会让棘轮读侧误判）。

    序列化形态、LF 与尾换行由 :data:`orchd.surface_writer.CENSUS_JSON` 固定；
    内容未变时不写盘（幂等）。原子写仍用本模块的 ``_write_text_atomic`` 符号，
    既有契约测试按模块 monkeypatch 该补丁点。
    """
    write_json_surface(path, baseline, format=CENSUS_JSON, writer=_write_text_atomic)


# ---------------------------------------------------------------- 增量（census.d）


@dataclass(frozen=True)
class CensusDeltaProblem:
    """增量不可用的一条结构化问题（``reason`` 供门禁分档消费，不抛裸栈）。"""

    reason: str
    message: str
    path: str = ""
    task_id: str = ""

    def as_dict(self) -> dict[str, Any]:
        payload: dict[str, Any] = {
            "code": "E039",
            "reason": self.reason,
            "message": self.message,
        }
        if self.path:
            payload["path"] = self.path
        if self.task_id:
            payload["task_id"] = self.task_id
        return payload


@dataclass(frozen=True)
class CensusDelta:
    """一个已校验的增量文件。"""

    path: Path
    task_id: str
    document: dict[str, Any]


@dataclass(frozen=True)
class CensusDeltaLoad:
    """全部增量的读取结果：坏文件进 ``problems``，不打断其它增量。"""

    deltas: tuple[CensusDelta, ...]
    problems: tuple[CensusDeltaProblem, ...]


@dataclass(frozen=True)
class MergedBaseline:
    """``基线 ∪ 增量`` 的读时视图。"""

    baseline: dict[str, Any]
    task_ids: tuple[str, ...]
    problems: tuple[CensusDeltaProblem, ...]

    @property
    def ok(self) -> bool:
        return not self.problems


def _reject_duplicate_keys(pairs: list[tuple[str, Any]]) -> dict[str, Any]:
    """``object_pairs_hook``：同名重复键是错误（后写覆盖会让登记面不可审计）。"""
    seen: set[str] = set()
    for key, _value in pairs:
        if key in seen:
            raise ValueError(f"重复键：{key}")
        seen.add(key)
    return dict(pairs)


def validate_delta(
    path: str | Path, *, file_max: int | None = None
) -> list[CensusDeltaProblem]:
    """校验单个 census 增量；返回结构化问题列表（空列表 = 合法，不抛栈）。"""
    file_path = Path(path)
    shown = file_path.as_posix()
    try:
        raw = json.loads(
            file_path.read_text(encoding="utf-8"), object_pairs_hook=_reject_duplicate_keys
        )
    except (OSError, UnicodeDecodeError, ValueError) as exc:
        return [CensusDeltaProblem("bad_delta_json", f"增量不可读：{exc}", shown, file_path.stem)]
    if not isinstance(raw, dict):
        return [
            CensusDeltaProblem("bad_delta_schema", "增量顶层必须是对象", shown, file_path.stem)
        ]

    task_id = raw.get("task_id")
    tid = task_id if isinstance(task_id, str) else ""
    problems: list[CensusDeltaProblem] = []

    def add(reason: str, message: str) -> None:
        problems.append(CensusDeltaProblem(reason, message, shown, tid or file_path.stem))

    if raw.get("schema_version") != SCHEMA_VERSION:
        add("bad_delta_schema", f"schema_version 必须是 {SCHEMA_VERSION}")
    if not tid or not _TASK_ID_RE.match(tid):
        add("bad_delta_task_id", f"task_id 非法：{task_id!r}")
    elif tid != file_path.stem:
        add("bad_delta_task_id", f"task_id 必须与文件名一致（{tid} != {file_path.stem}）")
    if raw.get("face") != CENSUS_FACE:
        add("bad_delta_face", f"face 必须是 {CENSUS_FACE!r}，实际 {raw.get('face')!r}")

    added: dict[str, int] = {}
    for name in ("added_files", "removed_files"):
        table = raw.get(name)
        if not isinstance(table, dict):
            add("bad_delta_schema", f"{name} 必须是对象")
            continue
        for rel, meta in table.items():
            try:
                normalized = _normalize_rel_path(rel, field=name)
            except CensusGuardConfigError as exc:
                add("bad_delta_schema", f"{name} 路径非法：{exc}")
                continue
            if not isinstance(meta, dict):
                add("bad_delta_schema", f"{name}[{normalized}] 必须是对象")
                continue
            lines = meta.get("lines")
            if name == "added_files":
                if isinstance(lines, bool) or not isinstance(lines, int) or lines < 0:
                    add("bad_delta_schema", f"{name}[{normalized}].lines 必须是非负整数")
                    continue
                added[normalized] = lines
                if file_max is not None and lines > file_max:
                    add(
                        "delta_ratchet_raise",
                        f"{normalized}: {lines} > file_max {file_max}（登记即放宽棘轮）",
                    )
            elif lines is not None and (
                isinstance(lines, bool) or not isinstance(lines, int) or lines < 0
            ):
                add("bad_delta_schema", f"{name}[{normalized}].lines 必须是非负整数")
    removed = raw.get("removed_files")
    if not added and not (isinstance(removed, dict) and removed):
        add("bad_delta_empty", "added_files / removed_files 至少一侧非空")
    reason = raw.get("reason")
    if not isinstance(reason, str) or not reason.strip():
        add("bad_delta_schema", "reason 必须是非空字符串")
    return problems


def load_deltas(
    project_root: str | Path,
    delta_dir: str | None = None,
    *,
    file_max: int | None = None,
) -> CensusDeltaLoad:
    """读 ``<delta_dir>/*.json``；坏文件只记录结构化问题，不打断其它增量。"""
    directory = Path(project_root) / (delta_dir or DEFAULT_DELTA_DIR_REL)
    if not directory.is_dir():
        return CensusDeltaLoad((), ())
    deltas: list[CensusDelta] = []
    problems: list[CensusDeltaProblem] = []
    for path in sorted(directory.glob("*.json")):
        found = validate_delta(path, file_max=file_max)
        if found:
            problems.extend(found)
            continue
        document = json.loads(path.read_text(encoding="utf-8"))
        deltas.append(CensusDelta(path, path.stem, document))
    return CensusDeltaLoad(
        tuple(sorted(deltas, key=lambda item: item.task_id)), tuple(problems)
    )


#: 与 ``surfaces assemble`` / deps ``materialize`` 同一把仓库级锁（merge 点物化互斥）。
SURFACE_ASSEMBLE_LOCK_REL = ".orchd/.surface-assemble.lock"


def absorb_deltas(
    project_root: str | Path,
    delta_dir: str | None = None,
    *,
    lock_rel: str = SURFACE_ASSEMBLE_LOCK_REL,
) -> tuple[tuple[str, ...], tuple[CensusDeltaProblem, ...]]:
    """全量重写基线后删除**已吸收**的增量（幂等、持锁）。

    只删校验通过的增量：坏文件没有进入基线，删掉等于抹掉一条待修信号，故保留并
    随返回值一并报出。目录不存在时直接返回空（重复调用幂等）。
    """
    root = Path(project_root)
    directory = root / (delta_dir or DEFAULT_DELTA_DIR_REL)
    if not directory.is_dir():
        return (), ()
    lock_path = root / lock_rel
    lock_path.parent.mkdir(parents=True, exist_ok=True)
    lock = ExclusiveFileLock(lock_path)
    lock.acquire(blocking=True, timeout_s=30.0)
    try:
        loaded = load_deltas(root, delta_dir)
        deleted: list[str] = []
        for delta in loaded.deltas:
            try:
                delta.path.unlink()
            except FileNotFoundError:
                pass
            try:
                deleted.append(delta.path.relative_to(root).as_posix())
            except ValueError:
                deleted.append(delta.path.as_posix())
        return tuple(deleted), loaded.problems
    finally:
        lock.release()


def merged_baseline(
    baseline: Mapping[str, Any],
    loaded: CensusDeltaLoad,
    *,
    census: Mapping[str, Any] | None = None,
) -> MergedBaseline:
    """把增量叠加到基线；冲突 / 放宽棘轮以结构化问题返回（不修改传入对象）。"""
    policy = baseline.get("policy") or {}
    file_max = int(policy.get("file_max", DEFAULT_FILE_MAX))
    ratchet_roots = tuple(policy.get("ratchet_roots") or DEFAULT_RATCHET_ROOTS)
    files = dict(baseline.get("files") or {})
    functions = dict(baseline.get("functions") or {})
    totals = dict(baseline.get("totals") or {})
    scanned = dict((census or {}).get("files") or {})
    problems: list[CensusDeltaProblem] = list(loaded.problems)

    added: dict[str, int] = {}
    removed: set[str] = set()
    for delta in loaded.deltas:
        shown = delta.path.as_posix()
        for rel, meta in (delta.document.get("added_files") or {}).items():
            if rel in added:
                problems.append(CensusDeltaProblem(
                    "delta_conflict", f"跨任务重复登记新文件：{rel}", shown, delta.task_id))
                continue
            added[rel] = int((meta or {}).get("lines", 0))
        for rel in delta.document.get("removed_files") or {}:
            if rel in removed:
                problems.append(CensusDeltaProblem(
                    "delta_conflict", f"跨任务重复删除登记：{rel}", shown, delta.task_id))
                continue
            removed.add(rel)
    overlap = sorted(set(added) & removed)
    if overlap:
        problems.append(CensusDeltaProblem(
            "delta_conflict", "同一路径同时 added/removed：" + ", ".join(overlap)))

    for rel, declared in sorted(added.items()):
        if rel in files:
            problems.append(CensusDeltaProblem(
                "delta_ratchet_raise",
                f"{rel} 已在基线：增量只能登记新文件（调高既有配额须 force_raise）",
            ))
            continue
        if census is not None and rel not in scanned:
            continue  # 非普查范围（.md 等）的登记不参与 .py 棘轮
        lines = scanned.get(rel, declared)
        if lines > file_max:
            problems.append(CensusDeltaProblem(
                "delta_ratchet_raise", f"新文件 {rel}: {lines} > file_max {file_max}"))
            continue
        files[rel] = lines
        for root in ratchet_roots:
            if root in totals and rel.startswith(f"{root}/"):
                totals[root] += lines

    for rel in sorted(removed - set(added)):
        if rel not in files:
            problems.append(CensusDeltaProblem(
                "bad_delta_schema", f"removed_files 含未登记的文件：{rel}"))
            continue
        freed = files.pop(rel)
        # 与 added 的追加对称：删档必须把该文件占用的总量预算还给棘轮根，
        # 否则合并视图的总量只增不减，成为「先删后涨」的放宽通道。回收量取基线登记
        # 值（即当初计入 totals 的那笔预算），而非当前磁盘行数。
        for root in ratchet_roots:
            if root in totals and rel.startswith(f"{root}/"):
                totals[root] = max(0, totals[root] - freed)
        prefix = rel + "::"
        for key in [key for key in functions if key.startswith(prefix)]:
            functions.pop(key)

    merged = dict(baseline)
    merged["files"] = dict(sorted(files.items()))
    merged["functions"] = dict(sorted(functions.items()))
    if totals:
        merged["totals"] = dict(sorted(totals.items()))
    return MergedBaseline(
        merged, tuple(delta.task_id for delta in loaded.deltas), tuple(problems)
    )


def merged_check_baseline(
    project_root: str | Path,
    baseline: Mapping[str, Any],
    census: Mapping[str, Any] | None = None,
    *,
    delta_dir: str | None = None,
) -> MergedBaseline:
    """``--check`` / guard 的统一入口：先「基线 ∪ 增量」，再判棘轮。"""
    file_max = int((baseline.get("policy") or {}).get("file_max", DEFAULT_FILE_MAX))
    loaded = load_deltas(project_root, delta_dir, file_max=file_max)
    return merged_baseline(baseline, loaded, census=census)


def check_census(
    census: Mapping[str, Any],
    baseline: Mapping[str, Any],
    *,
    file_max: int | None = None,
    ratchet_roots: tuple[str, ...] | None = None,
    noise_lines: int | None = None,
) -> list[str]:
    """棘轮校验，返回违规串列表（空表示通过）。

    ``file_max`` / ``ratchet_roots`` 缺省取基线 ``policy`` 段，再退回引擎默认；
    存量文件与总量增长落在 ``ratchet.census_noise_lines`` 噪声带内视为 ok。
    违规串前缀为 ``[file-up]`` / ``[file-new-over]`` / ``[file-gone]`` / ``[total-up]``。
    """
    policy = baseline.get("policy") or {}
    effective_file_max = int(
        file_max if file_max is not None else policy.get("file_max", DEFAULT_FILE_MAX)
    )
    effective_ratchet = tuple(
        ratchet_roots
        if ratchet_roots is not None
        else policy.get("ratchet_roots") or DEFAULT_RATCHET_ROOTS
    )
    band = DEFAULT_CENSUS_NOISE_LINES if noise_lines is None else int(noise_lines)
    base_files: dict[str, int] = baseline.get("files") or {}
    files: Mapping[str, int] = census.get("files") or {}
    violations: list[str] = []

    # ① 已登记文件只降不升（棘轮根内；噪声带内增长放行）
    for rel, cap in sorted(base_files.items()):
        current = files.get(rel)
        if current is None:
            continue  # 存在性由 ③ 判（避免同一事实报两次）
        if current > cap + band and in_ratchet(rel, effective_ratchet):
            violations.append(
                f"[file-up] {rel}: {current} > 基线 {cap} + 噪声带 {band}（存量只许在噪声带内波动）"
            )

    # ② 新增文件（未在基线快照里）≤ file_max（对全部 roots 生效）
    for rel, current in sorted(files.items()):
        if rel in base_files:
            continue
        if current > effective_file_max:
            violations.append(
                f"[file-new-over] {rel}: {current} > {effective_file_max}（新增文件不得超阈值）"
            )

    # ③ 基线条目必须仍存在
    for rel in sorted(base_files):
        if rel not in files:
            violations.append(f"[file-gone] {rel}: 基线登记的文件已不存在（须重写基线）")

    # ⑤ 棘轮根内 .py 总行数只降不升
    base_totals: dict[str, int] = baseline.get("totals") or {}
    current_totals: dict[str, int] = census.get("totals") or {}
    for root in sorted(base_totals):
        current = current_totals.get(root)
        if current is None:
            continue
        cap = base_totals[root]
        if current > cap + band:
            violations.append(
                f"[total-up] {root}: 总行数 {current} > 基线 {cap} + 噪声带 {band}"
                "（超出噪声带须走拆分抵偿或显式 force-raise）"
            )

    return violations


def function_warnings(
    census: Mapping[str, Any],
    baseline: Mapping[str, Any],
    *,
    function_max: int | None = None,
    ratchet_roots: tuple[str, ...] | None = None,
) -> list[str]:
    """函数级超限只报告：列出棘轮根内所有超过 ``function_max`` 的函数。"""
    policy = baseline.get("policy") or {}
    effective_max = int(
        function_max
        if function_max is not None
        else policy.get("function_max", DEFAULT_FUNCTION_MAX)
    )
    effective_ratchet = tuple(
        ratchet_roots
        if ratchet_roots is not None
        else policy.get("ratchet_roots") or DEFAULT_RATCHET_ROOTS
    )
    functions = census.get("functions") or {}
    return [
        f"[func-over] {key}: {cur} > {effective_max}（仅报告）"
        for key, cur in sorted(functions.items())
        if cur > effective_max and in_ratchet(key, effective_ratchet)
    ]


def _raise_plan(
    previous: Mapping[str, Any],
    fresh: Mapping[str, Any],
    policy: CensusPolicy,
) -> tuple[list[str], list[str]]:
    """对比新旧基线，返回 ``(raised, new_over)``：会放宽棘轮的条目。"""
    raised: list[str] = []
    new_over: list[str] = []
    band = DEFAULT_CENSUS_NOISE_LINES
    previous_files: dict[str, int] = previous.get("files") or {}
    fresh_files: dict[str, int] = fresh.get("files") or {}
    for key, cap in sorted(previous_files.items()):
        current = fresh_files.get(key)
        if current is not None and current > cap + band and in_ratchet(
            key, policy.ratchet_roots
        ):
            raised.append(f"raise files:{key} {cap} -> {current}")
    for key, current in sorted(fresh_files.items()):
        if key not in previous_files and current > policy.file_max:
            new_over.append(f"new-over files:{key} {current} > {policy.file_max}")
    previous_totals: dict[str, int] = previous.get("totals") or {}
    fresh_totals: dict[str, int] = fresh.get("totals") or {}
    for root, current in sorted(fresh_totals.items()):
        prev_total = previous_totals.get(root)
        if prev_total is not None and current > prev_total + band:
            raised.append(f"raise totals:{root} {prev_total} -> {current}")
    return raised, new_over


def _ratchet_entry(
    target: str, kind: str, old: float, new: float, *, write: bool,
    noise_band: float | None = None,
) -> dict[str, Any]:
    command = (
        f"orchd policy waive --kind census_force_raise --target {target} --reason <理由>"
    )
    ctx: dict[str, Any] = {"write": write, "waiver_command": command}
    if noise_band is not None:
        ctx["noise_band"] = noise_band
    decision = policy_limits.ratchet_decide(kind, old, new, ctx)
    return {"target": target, **decision.as_dict()}


def ratchet_decisions(
    previous: Mapping[str, Any],
    fresh: Mapping[str, Any],
    policy_: CensusPolicy,
    *,
    write: bool = False,
) -> list[dict[str, Any]]:
    """把一次基线放宽逐条交给统一分级棘轮（task-ratchet-tiered）。

    只对**增长**条目出判定（ok 条目也在内，便于报告完整）；``block`` 表示越过
    ``limits`` 里的 ``hard_max``，调用方必须拒绝写入，waiver 也不放行。
    """
    out: list[dict[str, Any]] = []
    previous_files = previous.get("files") or {}
    fresh_files = fresh.get("files") or {}
    for key, cap in sorted(previous_files.items()):
        current = fresh_files.get(key)
        if current is not None and current > cap and in_ratchet(
            key, policy_.ratchet_roots
        ):
            out.append(
                _ratchet_entry(f"files:{key}", "census.file_max_lines", cap, current,
                               write=write)
            )
    for key, current in sorted(fresh_files.items()):
        if key not in previous_files and current > policy_.file_max:
            out.append(
                _ratchet_entry(
                    f"files:{key}", "census.file_max_lines", policy_.file_max,
                    current, write=write, noise_band=0,
                )
            )
    previous_totals = previous.get("totals") or {}
    fresh_totals = fresh.get("totals") or {}
    for root, current in sorted(fresh_totals.items()):
        cap = previous_totals.get(root)
        if cap is not None and current > cap:
            out.append(
                _ratchet_entry(f"totals:{root}", "census.total_lines", cap, current,
                               write=write)
            )
    return out


def ratchet_blocked(
    decisions: Sequence[Mapping[str, Any]],
) -> list[Mapping[str, Any]]:
    """筛出越过硬上限的判定（调用方拒绝写入，waiver 不放行）。"""
    return [item for item in decisions if item.get("status") == policy_limits.RATCHET_BLOCK]


def baseline_delta(
    previous: Mapping[str, Any],
    fresh: Mapping[str, Any],
    policy: CensusPolicy,
) -> dict[str, Any]:
    """合并后基线相对 pre-merge 基线的差异报告（纯函数，不读盘不写盘）。

    返回 ``added`` / ``removed`` / ``changed`` 逐文件明细与 ``totals`` 总量变化；
    ``requires_waiver`` 只登记「新文件跨过 ``file_max``」的放宽——既有文件在棘轮
    根内被调高仍记入 ``raised`` 供审计，但合并物化按合并后树整体重算，单纯体量
    增长不是有人在放宽配额（引擎仓基线本就低于实测总量，沿用严格棘轮会让每次
    merge 都被拒）。
    """
    previous_files = {
        key: int(value) for key, value in (previous.get("files") or {}).items()
    }
    fresh_files = {
        key: int(value) for key, value in (fresh.get("files") or {}).items()
    }
    added = {key: fresh_files[key] for key in sorted(fresh_files) if key not in previous_files}
    removed = sorted(key for key in previous_files if key not in fresh_files)
    changed = {
        key: {"before": previous_files[key], "after": fresh_files[key]}
        for key in sorted(previous_files.keys() & fresh_files.keys())
        if previous_files[key] != fresh_files[key]
    }
    previous_totals = {
        key: int(value) for key, value in (previous.get("totals") or {}).items()
    }
    totals = {
        key: {"before": previous_totals.get(key), "after": int(value)}
        for key, value in sorted((fresh.get("totals") or {}).items())
        if previous_totals.get(key) != int(value)
    }
    raised, new_over = _raise_plan(previous, fresh, policy)
    return {
        "added": added,
        "removed": removed,
        "changed": changed,
        "totals": totals,
        "raised": raised,
        "new_over": new_over,
        "ratchet": ratchet_decisions(previous, fresh, policy, write=True),
        "requires_waiver": list(new_over),
        "summary": (
            f"新增 {len(added)} / 删除 {len(removed)} / 变更 {len(changed)} 个文件"
            + (f"；{len(new_over)} 项新文件超阈值需 waiver" if new_over else "")
        ),
    }


def write_baseline(
    project_root: Path,
    policy: CensusPolicy,
    *,
    force_raise: bool = False,
) -> dict[str, Any]:
    """按当前磁盘普查结果重写基线（**默认只许收紧 / 登记新文件**）。

    与引擎 ``--write`` 同语义：调高既有配额或登记超阈值新文件会放宽棘轮，必须显式
    ``force_raise=True``，否则抛 :class:`CensusWriteBlocked`（带 ``raised`` / ``new_over``）。
    """
    baseline_path = project_root / policy.baseline_rel
    census = scan_python(project_root, policy)
    fresh = build_baseline(census, policy)
    raised: list[str] = []
    new_over: list[str] = []
    decisions: list[dict[str, Any]] = []
    if baseline_path.is_file():
        previous = load_baseline_file(baseline_path)
        raised, new_over = _raise_plan(previous, fresh, policy)
        decisions = ratchet_decisions(previous, fresh, policy, write=True)
    blocked = ratchet_blocked(decisions)
    if blocked:
        raise CensusWriteBlocked(
            "写基线越过 hard_max（waiver 也不放行；请拆分文件/函数）",
            raised=raised,
            new_over=new_over,
            ratchet=decisions,
        )
    if (raised or new_over) and not force_raise:
        raise CensusWriteBlocked(
            "写基线会放宽棘轮（默认只许收紧；调高须显式 force_raise）",
            raised=raised,
            new_over=new_over,
            ratchet=decisions,
        )
    dump_baseline_file(fresh, baseline_path)
    return {
        "baseline": policy.baseline_rel,
        "raised": raised,
        "new_over": new_over,
        "ratchet": decisions,
        "force_raise": force_raise,
    }


def _finding_context(message: str) -> dict[str, str]:
    """从违规串里抽 ``kind`` / ``target`` 供 findings 结构化消费。"""
    kind = message.split("]", 1)[0].lstrip("[")
    target = ""
    if " " in message:
        head = message.split(" ", 1)[1]
        target = head.split(":", 1)[0]
    return {"kind": kind, "target": target}


def evaluate(context: GuardEvalContext) -> tuple[GuardFinding, ...]:
    """评估宿主 ``census`` 棘轮：按宿主配置扫描并与宿主基线比对。

    无配置项 / 基线缺失返回空元组（``not_applicable``，宿主未登记棘轮）；配置非法或
    扫描异常抛 ``RuntimeError``（done 期降级留痕）。
    """
    project_root = context.project_root
    if project_root is None:
        return ()
    root = Path(project_root)
    config = load_guards_config(root)
    entry = next((item for item in config.entries if item.name == "census"), None)
    if entry is None:
        return ()
    # AC2 接线：policy 只能把档位向下调（off/warn）；缺省 policy 时 effective == entry.mode。
    if config.effective_mode("census", entry.mode)["effective_mode"] == MODE_OFF:
        return ()
    if not entry.options:
        return ()  # 无配置项 ⇒ not_applicable（宿主未声明棘轮策略）
    try:
        policy = parse_policy(entry.options)
    except CensusGuardConfigError as exc:
        raise RuntimeError(f"census guard 配置非法：{exc}") from exc
    baseline_path = root / policy.baseline_rel
    if not baseline_path.is_file():
        return ()  # 基线缺失 ⇒ 尚未登记棘轮，not_applicable
    baseline = load_baseline_file(baseline_path)
    census = scan_python(root, policy)
    merged = merged_check_baseline(root, baseline, census, delta_dir=policy.delta_dir)
    if not merged.ok:
        # 坏增量与坏 deps 图同档：返回结构化 finding，由 _record_host_guards 按档位
        # 记 degraded / E039；抛 RuntimeError 会被通用异常捕获降级为 failed（形同放行）。
        return tuple(
            GuardFinding(
                guard="census",
                message=f"census 增量不可用：{problem.message}",
                context={
                    "kind": "census_delta_unavailable",
                    "reason": problem.reason,
                    "path": problem.path,
                    "task_id": problem.task_id,
                },
            )
            for problem in merged.problems
        )
    violations = check_census(
        census,
        merged.baseline,
        file_max=policy.file_max,
        ratchet_roots=policy.ratchet_roots,
    )
    return tuple(
        GuardFinding(guard="census", message=message, context=_finding_context(message))
        for message in violations
    )


def register() -> None:
    """把 ``census`` 评估器注册进全局注册表（import 期与懒加载都会调用）。"""
    register_guard_evaluator("census", evaluate)


register()

__all__ = (
    "CENSUS_FACE", "CensusDelta", "CensusDeltaLoad", "CensusDeltaProblem",
    "CensusGuardConfigError", "CensusPolicy", "CensusWriteBlocked", "DEFAULT_BASELINE_REL",
    "DEFAULT_CLASS_MAX", "DEFAULT_DELTA_DIR_REL", "DEFAULT_FILE_MAX", "DEFAULT_FUNCTION_MAX",
    "DEFAULT_RATCHET_ROOTS", "DEFAULT_ROOTS", "ENGINE_POLICY", "KNOWN_OPTIONS",
    "MergedBaseline", "OPTION_BASELINE", "OPTION_CLASS_MAX", "OPTION_DELTA_DIR",
    "OPTION_FILE_MAX", "OPTION_FUNCTION_MAX", "OPTION_RATCHET_ROOTS", "OPTION_ROOTS",
    "SCHEMA_VERSION", "SURFACE_ASSEMBLE_LOCK_REL", "absorb_deltas", "build_baseline",
    "check_census", "dump_baseline_file", "evaluate",
    "function_warnings", "in_ratchet", "load_baseline_file", "load_deltas", "merged_baseline",
    "merged_check_baseline", "parse_policy", "register", "root_totals", "scan_python",
    "validate_delta", "write_baseline",
)
