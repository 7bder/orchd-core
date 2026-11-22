"""orchd/parallel_face.py — 共享核心面与子域级并行面。

W7-C（task-split2-w7-c-parallel-face-subdomain）从 ``pool.py`` 抽出，两个职责：

1. **共享核心面** :data:`SHARED_CORE_FILES`：多 agent 并行改动时冲突最密集的引擎文件集合。
   子包递归 rglob + 散文件硬编码（拆包后不会真空）。
2. **子域级并行面** :data:`SHARED_CORE_SUBDOMAINS` 与三个纯函数（:func:`subdomain_of` /
   :func:`subdomains_of_declared` / :func:`subdomain_overlap`）：把「整包」粒度下沉到
   「子域」，使「改同一包不同子域」可以判定为**可并行**。
3. **冲突判据单一真源** :func:`verdict`（write-conflict-concurrency-design D1）：
   三档等级 ``same_file`` / ``same_unit_coarse`` / ``cross_unit`` + 粒度参数
   （:data:`DEFAULT_GRANULARITY`，``"package"`` 仅作回滚）。

为什么要抽出：pool.py 若继续承载这两张表会涨到 650+ 行（棘轮禁止），且这两张表是**数据 +
纯函数**，与池构建/排序逻辑无耦合，独立成域后 pool.py 只保留消费方。

消费面：`orchd/pool.py` 导入 :data:`SHARED_CORE_FILES`；:func:`verdict` 是 claim E010 与
request `_filter_conflicts` 的**唯一判据**（`detect_file_conflict` 只把 Verdict 映射成
Conflict，不自行拼集合；判据异常 ⇒ 按冲突处理，fail-closed）。
:func:`declaration_covers` / :func:`overlapping_targets` 是路径精确判据的唯一实现
（``pool._is_path_covered`` / ``_prefix_overlap`` 为同名薄转发，保既有消费方零改动）。

已知边界：import 期做两趟全树 rglob（面 + 子域）；四个面函数不缓存**登记表本身**（负控制要
能 monkeypatch 换表），但 :func:`_subdomain_modules` 的扁平清单按登记表身份（id）缓存——接线
进 request 热路径后的性能前置；换表（monkeypatch.setattr / 变异脚本改源）即新 id ⇒ 缓存失效重算。

依赖方向：parallel_face.py → orchd（仅取包根，不导入 ledger / onboard / cli）。
"""

from __future__ import annotations

from dataclasses import dataclass
from pathlib import Path
import orchd

# importance 权重映射在 pool.py；本模块只放面（face）相关的数据与纯函数。

# --------------------------------------------------------------------------- #
# 冲突判据单一真源（write-conflict-concurrency-design D1）
#
# 同一件事实——「两个任务要改同一个东西」——此前在引擎里有四套独立判据（request 候选过滤 /
# claim 硬门 / done 全景 / merge），互相不认。:func:`verdict` 是唯一出口：claim 与 request
# 两处一律调用它，**禁止各自拼集合**；done 侧判据已按设计 D4 删除。
#
# 等级三档（``Verdict.kind``）：
#   · ``same_file``        同一文件，或目录声明覆盖其下文件 —— **必拦**（blocking=True）
#   · ``same_unit_coarse`` 落在同一个粗粒度单元（包级兜底） —— 可灰度（blocking=True）
#   · ``cross_unit``       跨单元 —— **放行**（blocking=False）
#
# 粒度由模块常量 :data:`DEFAULT_GRANULARITY` 决定：``"file"``（缺省）让已登记子域内的模块
# 各自成单元，``"package"`` 退回整包粒度。回滚落点 = 改这一处常量（设计 D2），**不引入
# ``_master.json`` config 键、不做环境变量开关**（config 段 additionalProperties: false，
# 加键会让 validate 判 E003）。
# --------------------------------------------------------------------------- #
GRANULARITY_FILE = "file"
GRANULARITY_PACKAGE = "package"
GRANULARITY_VALUES = (GRANULARITY_FILE, GRANULARITY_PACKAGE)
DEFAULT_GRANULARITY = GRANULARITY_FILE

VERDICT_SAME_FILE = "same_file"
VERDICT_SAME_UNIT_COARSE = "same_unit_coarse"
VERDICT_CROSS_UNIT = "cross_unit"


@dataclass(frozen=True)
class Verdict:
    """冲突判定结果（claim / request 同一出口）。

    三档等级与 ``blocking`` 的对应固定：``same_file`` / ``same_unit_coarse`` 阻断，
    ``cross_unit`` 放行。``files`` 与 ``units`` 是给人看与写报告的细节，**不参与判定**：
    路径精确重叠非空 ⇒ 落 ``files``；否则报子域判据的相撞单元 ⇒ 落 ``units``。

    Attributes:
        kind: 等级，取值域 :data:`VERDICT_SAME_FILE` / :data:`VERDICT_SAME_UNIT_COARSE` /
            :data:`VERDICT_CROSS_UNIT`。
        blocking: 是否阻断（``same_file`` 与 ``same_unit_coarse`` 为 True）。
        files: 路径精确重叠的文件（目录声明互撞时为带尾斜杠的目录串）。
        units: 相撞的并行单元（``files`` 为空时的细节回退）。
    """

    kind: str
    blocking: bool
    files: tuple[str, ...] = ()
    units: tuple[str, ...] = ()


def _resolve_granularity(granularity: str | None) -> str:
    """粒度取值归一：None ⇒ 当前 :data:`DEFAULT_GRANULARITY`；非法值**响亮拒绝**。

    显式 ValueError 而非静默回退：粒度是代码常量（只有测试直调时显式覆盖），
    拼错即实现缺陷，静默降级会把「回滚落点」变成不可验证的猜测。
    """
    resolved = DEFAULT_GRANULARITY if granularity is None else granularity
    if resolved not in GRANULARITY_VALUES:
        raise ValueError(
            f"未知粒度 {resolved!r}：取值域 {GRANULARITY_VALUES}"
        )
    return resolved

# 共享核心文件集合（task-concurrency-hardening + 拆包前置）：
# 多 agent 并行改动这些引擎/测试基础设施文件时冲突最密集。改为递归扫描
# 避免拆包后真空：_SHARED_CORE_PACKAGES 子包递归 rglob + _SHARED_CORE_MODULES 硬编码散文件，
# 迁移期双留旧路径保证兼容。
_SHARED_CORE_PACKAGES = (
    "gitops", "gitops_ops", "onboard", "cli", "ledger", "spec", "report", "worktree",
    "intake", "split", "review",
    # W8-2：split.py 子包化（task-split2-w8-2-split-pkg）；照 intake 先例删单文件条目、
    # 包级递归覆盖，不缩面
    # W8-4：review.py 子包化（task-split2-w8-4-review-pkg），同款包级递归覆盖
    # W7-C：补三个覆盖缺口——doctor / guide 此前**不在**共享核心面内（按 churn 属并行热点，
    # 改它们的任务在面上与任何任务都无差别）；ledger_sync 虽是子域根却漏在包元组外 ⇒
    # 「子域在册、文件不在面内」的自相矛盾（审查第三轮实测：6 个 .py 掉在面外）。
    "doctor", "guide", "ledger_sync",
    # write-conflict-concurrency-design D2（task-write-conflict-a1-verdict-core）：把三个
    # 已包化、此前漏在共享核心面外的域补进面（lessons / guards / milestone 与 review /
    # spec / split 同为文件职责分明的包）。缺登记会让「子域在册、文件不在面内」自相矛盾
    # （`tests/test_concurrency.py::test_hotspots_are_inside_shared_core_face` 即判据）。
    "lessons", "guards", "milestone",
)
_SHARED_CORE_MODULES = frozenset({
    "orchd/errors.py",
    "orchd/pool.py",
    # W7-C：本模块（面自身）也进面——与顶层四个散文件同口径，避免「登记了却不在面内」
    "orchd/parallel_face.py",
})
# W6-C6：`orchd/gitops.py` / `orchd/onboard.py` / `orchd/cli.py` 三条「迁移期双留旧路径」
# 已随之删除——三个文件早已不存在，留着只是永久不可能命中的死登记（且与
# ``tests/test_packaging.py`` 的「拆分前单文件不得回归」口径自相矛盾）。三者整体由
# ``_SHARED_CORE_PACKAGES`` 的包级递归覆盖，删条目**不缩小**共享核心面。
# W6-C7：同一 shape 在 intake 上复现——`orchd/intake.py` 子包化后若不把 ``intake`` 加入
# 包元组，六域子树整体掉出 ``SHARED_CORE_FILES``（冻结期实测：清单里只剩死条目
# ``orchd/intake.py``）。修：包元组加 ``intake``、删旧单文件路径。


def _scan_core_files() -> frozenset[str]:
    """扫描核心文件集合：子包递归 + 散文件。

    W7-A：基准目录取 ``orchd.__file__``（包根）而非本文件层级——本模块一旦被拆成子包，
    ``Path(__file__).parent`` 会指向子包而非 ``orchd/``，整面子树静默掉出（与 C8 的
    ``parent.parent.parent`` 同族故障）。同时不依赖 CWD。
    """
    base = Path(orchd.__file__).resolve().parent
    files: set[str] = set(_SHARED_CORE_MODULES)
    for pkg in _SHARED_CORE_PACKAGES:
        pkg_dir = base / pkg
        if pkg_dir.is_dir():
            for p in pkg_dir.rglob("*.py"):
                if "__pycache__" in p.parts:
                    continue
                # 相对 orchd/ 父目录的路径，如 orchd/gitops/file.py
                try:
                    rel = p.relative_to(base.parent).as_posix()
                    files.add(rel)
                except ValueError:
                    continue
        else:
            # 子包目录不存在（如拆包前），跳过，硬编码已覆盖
            continue
    if not files:
        raise RuntimeError("SHARED_CORE_FILES 扫描结果为空（fail-closed）")
    return frozenset(files)


SHARED_CORE_FILES = _scan_core_files()

# --------------------------------------------------------------------------- #
# W7-C：并行面从「整包」下沉到「子域」。
#
# 粒度问题：`SHARED_CORE_FILES` 是整包递归的集合，两个任务改同一包的不同子域（如
# `orchd/cli/_util/` 与 `orchd/cli/commands/`）在该面上**没有区别** ⇒ 只能一律当共享核心，
# 无法据此判定「可并行 / 必串行」。此处引入子域级并行单元：
#   · 显式 `.py` 文件一律自身成项（D6 声明驱动：未登记包也不再整包互斥）；
#   · 目录 / 非 `.py` 资产 ⇒ **包级兜底**（同一包根视为同一子域，保守串行）。
# 因此「把清单退回整包」会让细粒度并行的判定失效（守卫对此有负控制）。
# --------------------------------------------------------------------------- #
_SHARED_CORE_SUBDOMAIN_ROOTS = (
    "orchd/cli/commands",
    "orchd/cli/_util",
    "orchd/gitops/hook",
    "orchd/gitops/guard",
    "orchd/gitops_ops",
    "orchd/onboard/lifecycle/core",
    "orchd/intake",
    "orchd/worktree/layout",
    "orchd/worktree/recycle",
    "orchd/ledger_sync",
    "orchd/doctor",
    "orchd/guide",
    # write-conflict-concurrency-design D2（task-write-conflict-a1-verdict-core）：把八个
    # 「已包化且文件职责分明」的域登记为子域根，使单元从「整包」降到「文件级」——此前
    # review / spec / split / report / lessons / ledger / guards / milestone 整包互斥，
    # main 上 5 张 pending 卡里 3 对**文件零重叠**却同包被判相撞（S3）。
    # 登记理由（D2 要求静态登记 + 写理由，不做运行时统计）：这些包内每个 `.py` 是独立职责
    # 单元（如 review/submit.py 与 review/precheck.py），git 按文件合并 ⇒ 跨文件不产生文本
    # 冲突；同文件仍由 ``same_file`` 必拦，语义耦合（改 A 破坏 B）交测试覆盖，不转成并发债。
    "orchd/review",
    "orchd/spec",
    "orchd/split",
    "orchd/report",
    "orchd/lessons",
    "orchd/ledger",
    "orchd/guards",
    "orchd/milestone",
)


def _scan_subdomain_modules() -> dict[str, tuple[str, ...]]:
    """子域根 → 该子域（递归）实证模块清单。

    fail-closed：任一已声明子域扫不到 `.py`（拆包漂移 / 目录改名）即抛 RuntimeError——
    静默变空会让「每个 .py 独立成项」退化成「整包子域」，并行判定随之失真。
    """
    base = Path(orchd.__file__).resolve().parent
    result: dict[str, tuple[str, ...]] = {}
    for root in _SHARED_CORE_SUBDOMAIN_ROOTS:
        root_dir = base / root[len("orchd/"):]
        modules: list[str] = []
        if root_dir.is_dir():
            for p in root_dir.rglob("*.py"):
                if "__pycache__" in p.parts:
                    continue
                try:
                    modules.append(p.relative_to(base.parent).as_posix())
                except ValueError:
                    # 与 _scan_core_files 同口径：越界路径跳过（链接指向仓外等）
                    continue
        modules.sort()
        if not modules:
            raise RuntimeError(
                f"并行面子域 {root} 扫不到任何模块（拆包漂移，fail-closed）"
            )
        result[root] = tuple(modules)
    return result


SHARED_CORE_SUBDOMAINS: dict[str, tuple[str, ...]] = _scan_subdomain_modules()

# 扁平清单缓存（键 = 登记表 dict 的 id；见 _subdomain_modules docstring）
_FLAT_MODULES_CACHE: dict[int, frozenset[str]] = {}


def _subdomain_modules() -> frozenset[str]:
    """实证清单的扁平集合（成员判断用）：清单内的模块各自独立成项。

    按当前 :data:`SHARED_CORE_SUBDOMAINS` 现算，但结果**按登记表身份（id）缓存**——
    接线进 detect_file_conflict（W7-Z1）后本函数处于 claim/request 调用热路径，
    每次重建 ~百元级 frozenset 会放大成 O(候选数 × 在途数 × 清单规模)；
    缓存键取 ``id(SHARED_CORE_SUBDOMAINS)``：monkeypatch.setattr 换表 / 变异脚本
    改源重导入都会产生新 dict（新 id）⇒ 缓存自然失效重算，负控制语义不变。
    旧 id 条目残留（每次换表一条，量级为个位数）不回收，量级无害。
    """
    key = id(SHARED_CORE_SUBDOMAINS)
    cached = _FLAT_MODULES_CACHE.get(key)
    if cached is None:
        cached = frozenset(
            m for modules in SHARED_CORE_SUBDOMAINS.values() for m in modules
        )
        _FLAT_MODULES_CACHE[key] = cached
    return cached


def _package_unit(rel: str) -> str:
    """包级单元（粗粒度兜底）：``orchd/<pkg>/<任意>`` 归 ``orchd/<pkg>``。

    ``"package"`` 粒度（仅作回滚）走这里：整包一个单元，同包任意两处改动都判相撞。
    """
    stem = rel.rstrip("/")
    parts = stem.split("/")
    if len(parts) >= 3 and parts[0] == "orchd":
        return "/".join(parts[:2])
    return stem


# 显式目录/资产声明仍按包级兜底；命中下列包的 `.py` 即使显式声明也保持整包互斥
# （强耦合、跨文件语义不可分），作为 D6 的保守锚点。
COARSE_BLOCK_PACKAGES: tuple[str, ...] = ("orchd/contracts",)


def subdomain_of(rel: str, granularity: str | None = None) -> str:
    """路径 → 并行单元。

    - ``granularity="file"``（缺省）：**显式 ``.py`` 文件**（非目录声明）一律自身成单元；
      ``COARSE_BLOCK_PACKAGES`` 内的包与目录/非 ``.py`` 资产回落包级。
    - ``granularity="package"``：一律按包级单元（整包互斥，回滚档）。
    """
    g = _resolve_granularity(granularity)
    if g == GRANULARITY_PACKAGE:
        return _package_unit(rel)
    stem = rel.rstrip("/")
    if rel in _subdomain_modules():
        return rel
    parts = stem.split("/")
    pkg = "/".join(parts[:2]) if len(parts) >= 2 else stem
    if pkg in COARSE_BLOCK_PACKAGES:
        return pkg
    if not rel.endswith("/") and stem.endswith(".py"):
        return stem
    if len(parts) >= 3 and parts[0] == "orchd" and parts[-1].endswith(".py"):
        return "/".join(parts[:2])
    return stem


def subdomains_of_declared(declared: str, granularity: str | None = None) -> set[str]:
    """声明项（文件 / 目录）→ 它占用的并行单元集合。

    目录声明（`orchd/cli/`）展开为其下全部子域：清单内模块各自成项，其余走包级兜底。
    """
    stem = declared.rstrip("/")
    if not declared.endswith("/"):
        return {subdomain_of(stem, granularity)}
    units: set[str] = {subdomain_of(stem, granularity)}
    for core in SHARED_CORE_FILES:
        if core.startswith(stem + "/"):
            units.add(subdomain_of(core, granularity))
    return units


def _declared_covers(declared: str, unit: str) -> bool:
    """目录声明是否覆盖某个并行单元（纯前缀判定，与是否在共享核心面内无关）。

    为什么单独判：`subdomains_of_declared` 的目录展开只遍历 :data:`SHARED_CORE_FILES`，
    **非 orchd 目录**（``src/``）在那里没有任何条目 ⇒ 只靠「单元集合求交」会让
    ``src/`` 与 ``src/foo.py`` 判成可并行（漏报）。前缀覆盖补上这一层。

    不区分「是否带尾斜杠」：``orchd`` 与 ``orchd/`` 语义上都指整包，若让无斜杠形态只等于
    自身单元，``(["orchd"], ["orchd/cli/commands/"])`` 会误判可并行——本判定取
    **fail-closed**（多判相撞只会保守串行，不会放行真冲突）。
    """
    stem = declared.rstrip("/")
    return unit == stem or unit.startswith(stem + "/")


def subdomain_overlap(files_a: list[str] | set[str],
                      files_b: list[str] | set[str],
                      granularity: str | None = None) -> list[str]:
    """两组声明**在同一并行单元内**相撞的单元（排序；空 = 跨单元）。

    两路判定：① 并行单元求交（核心面内按子域细粒度）；② 目录声明对其侧单元的前缀覆盖
    （补 ``src/`` vs ``src/foo.py`` 这类「目录不在核心面内」的漏报）。
    """
    units_a = {f: subdomains_of_declared(f, granularity) for f in files_a}
    units_b = {f: subdomains_of_declared(f, granularity) for f in files_b}
    hits: set[str] = set()
    for set_a in units_a.values():
        for set_b in units_b.values():
            hits |= set_a & set_b
    for decl_a, set_a in units_a.items():
        for unit_b in {u for s in units_b.values() for u in s}:
            if _declared_covers(decl_a, unit_b):
                hits.add(unit_b)
    for decl_b, set_b in units_b.items():
        for unit_a in {u for s in units_a.values() for u in s}:
            if _declared_covers(decl_b, unit_a):
                hits.add(unit_a)
    return sorted(hits)


def parallel_safe(files_a: list[str] | set[str],
                  files_b: list[str] | set[str],
                  granularity: str | None = None) -> bool:
    """两组声明是否可并行：无同一单元相撞即安全（跨单元 = 可并行）。"""
    return not subdomain_overlap(files_a, files_b, granularity)


def declaration_covers(declared: str, target: str) -> bool:
    """目录声明覆盖判定（尾斜杠语义，路径精确判据的唯一实现）。

    本函数原为 ``pool._is_path_covered``（done 期 out_of_scope E010 的真源）：搬到这里是
    为了让「路径精确重叠」也只有一份实现——``parallel_face`` 不能反向 import ``pool``
    （pool → parallel_face 是既有方向），故真源落本模块、``pool`` 侧留同名薄转发保兼容。
    语义：精确相等，或带尾斜杠的声明覆盖其下路径（``orchd/cli/`` 不覆盖 ``orchd/cli_extra.py``）。
    """
    if not isinstance(declared, str) or not isinstance(target, str):
        return False
    d = declared.rstrip("/")
    t = target.rstrip("/")
    if d == t:
        return True
    if declared.endswith("/") and t.startswith(d + "/"):
        return True
    return False


def overlapping_targets(files_a: list[str] | set[str],
                        files_b: list[str] | set[str]) -> tuple[str, ...]:
    """两组建言的路径精确重叠（**具体文件优先**，其次目录声明互撞的目录串）。

    与旧的 ``pool._prefix_overlap`` 逐条同语义（现已转发到本函数）：双向应用
    :func:`declaration_covers`，文件优先于目录，排序后返回——目录串必须带尾斜杠，
    否则 ``_overlap_is_shared_core`` 的前缀判定会漏标共享核心。
    """
    concrete: set[str] = set()
    dirs: set[str] = set()
    for a in list(files_a):
        for b in list(files_b):
            if declaration_covers(a, b) or declaration_covers(b, a):
                if not a.endswith("/"):
                    concrete.add(a)
                elif not b.endswith("/"):
                    concrete.add(b)
                else:
                    dirs.add(a)
                    dirs.add(b)
    return tuple(sorted(concrete if concrete else dirs))


def verdict(files_a: list[str] | set[str],
            files_b: list[str] | set[str],
            granularity: str | None = None) -> Verdict:
    """冲突判定**单一真源**：claim / request 两处一律调用本函数（设计 D1）。

    判定顺序固定：

    1. 路径精确重叠非空（同文件 / 目录声明覆盖 / 目录互撞）⇒ ``same_file``，**必拦**；
    2. 否则由 :func:`parallel_safe` 判并行单元相撞 ⇒ ``same_unit_coarse``（可灰度）；
    3. 单元也不同 ⇒ ``cross_unit``，放行。

    细节面（``files`` / ``units``）不参与判定：第 1 档报路径重叠，第 2 档报相撞单元。

    Args:
        files_a: 一组声明（文件 / 目录）。
        files_b: 另一组声明。
        granularity: 粒度，None ⇒ 当前 :data:`DEFAULT_GRANULARITY`（``"file"`` 缺省）。
            ``"package"`` 是回滚档，仅测试直调时显式覆盖。

    Returns:
        :class:`Verdict`。
    """
    resolved = _resolve_granularity(granularity)
    targets = overlapping_targets(files_a, files_b)
    if targets:
        return Verdict(kind=VERDICT_SAME_FILE, blocking=True, files=targets, units=())
    if parallel_safe(files_a, files_b, resolved):
        return Verdict(kind=VERDICT_CROSS_UNIT, blocking=False)
    return Verdict(
        kind=VERDICT_SAME_UNIT_COARSE,
        blocking=True,
        files=(),
        units=tuple(subdomain_overlap(files_a, files_b, resolved)),
    )


