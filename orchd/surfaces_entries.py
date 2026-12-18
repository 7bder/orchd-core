from __future__ import annotations
from orchd.surfaces_refresh import SurfaceSpec
import re
from collections.abc import Iterable, Sequence
from pathlib import Path
from typing import Any
from orchd.errors import OrchdError

DEFAULT_SURFACE_NAME = "changelog"
FRAGMENT_ENCODING = "utf-8"
_TASK_ID_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._-]*$")

def _wrap(name):
    def call(*a, **k):
        from orchd import surfaces as _m
        return getattr(_m, name)(*a, **k)
    return call

_check_category = _wrap("_check_category")
_error = _wrap("_error")
_filename_regex = _wrap("_filename_regex")
_strip_line_endings = _wrap("_strip_line_endings")
load_surfaces = _wrap("load_surfaces")
validate_fragment = _wrap("validate_fragment")

SNAPSHOT_BLOCKED_FIXED_PATHS: tuple[str, ...] = (
    ".orchd/test_baseline.json", ".orchd/_full_regression.json", "docs/_generated/",
)

#: 路径身份（D8-1）：每个路径只有一个 owner，取值见下方常量。
IDENTITY_GENERATOR = "generator"
IDENTITY_SERIAL = "serial"
IDENTITY_DELTA = "delta"
IDENTITY_SNAPSHOT = "snapshot"
IDENTITY_AGENT = "agent"
PATH_IDENTITIES: tuple[str, ...] = (
    IDENTITY_GENERATOR, IDENTITY_SERIAL, IDENTITY_DELTA,
    IDENTITY_SNAPSHOT, IDENTITY_AGENT,
)

#: 引擎物化提交标记：pre-commit 仅在 bound 主体且该环境变量存在时，
#: 才把 :func:`engine_managed_writes` 并入允许写集。由
#: ``merge_run._commit_materialize`` 在提交子进程中注入（git pre-commit
#: 拿不到提交消息，故以引擎内部标记表达“提交主体”）。
ENGINE_MATERIALIZE_ENV = "ORCHD_SURFACE_MATERIALIZE"


def _normalize_identity_path(value: Any) -> str:
    """身份判定的路径归一（POSIX、去 ``./``、去尾斜杠、casefold）。"""
    key = str(value or "").strip().replace("\\", "/")
    while key.startswith("./"):
        key = key[2:]
    return key.strip("/").casefold()


def _done_sync_paths() -> tuple[str, ...]:
    """docs done 产物与 merge 整文件 docs 产物路径（真源不可用时空元组）。"""
    try:
        from orchd import docs_manifest as dm
        extra = (e.artifact for e in dm.merge_entries()
                 if e.kind == "file" and not e.artifact.startswith("docs/_generated/"))
        return tuple(dm.done_sync_document_paths()) + tuple(extra)
    except (ImportError, AttributeError):  # 真源不可用退化为旧口径（不静默放宽）
        return ()


def _identity_entries(project_root: Path | str) -> dict[str, tuple[str, str]]:
    """归一路径 → (原始写法, 唯一 owner)（D8-1 单源；插入顺序即优先级）。

    优先级：``delta``（目录前缀）> ``generator``（materialize 面主产物 / companions
    / docs done 产物）> ``serial`` > ``snapshot``（generated/snapshot 面）。同一路径
    命中多面时**先到者胜**，这正是 ``docs/user-manual.md`` 这类「既是 serial 面、
    又被 docs write 当 done 产物」的路径归 ``generator`` 的判据。

    注意：owner 只回答「引擎物化写集归谁」，**不是** agent 禁写判据。禁写集合见
    :func:`snapshot_blocked_paths`（按面模式派生），两者可对同一路径同时成立。
    """
    specs = load_surfaces(project_root)
    owners: dict[str, tuple[str, str]] = {}

    def put(path: Any, owner: str) -> None:
        key = _normalize_identity_path(path)
        if key:
            owners.setdefault(key, (str(path).strip().replace("\\", "/"), owner))

    def put_dir(path: Any, owner: str) -> None:
        key = _normalize_identity_path(path)
        if key:
            owners.setdefault(key + "/", (str(path).strip().replace("\\", "/"), owner))

    for spec in specs.values():
        if spec.delta_dir:
            put_dir(f"{spec.delta_dir.rstrip('/')}/", IDENTITY_DELTA)
    for spec in specs.values():
        if spec.materialize:
            put(spec.path, IDENTITY_GENERATOR)
            for companion in spec.companions:
                put(companion, IDENTITY_GENERATOR)
    # docs done 产物 + merge 整文件 docs 产物（生成器物化）→ generator 身份
    for path in _done_sync_paths():
        put(path, IDENTITY_GENERATOR)
    for spec in specs.values():
        if spec.mode == "serial":
            put(spec.path, IDENTITY_SERIAL)
        if spec.mode in ("generated", "snapshot"):
            put(spec.path, IDENTITY_SNAPSHOT)
    return owners


def path_identity(project_root: Path | str, rel: Any) -> str:
    """返回单个路径的唯一 owner（D8-1；未注册路径为 ``agent``）。

    Args:
        project_root: 仓库根。
        rel: 仓库相对路径（绝对/反斜杠/``./`` 前缀均归一）。

    Returns:
        ``generator`` / ``serial`` / ``delta`` / ``snapshot`` / ``agent`` 之一。
    """
    key = _normalize_identity_path(rel)
    if key:
        raw = str(rel).strip().replace("\\", "/")
        if Path(raw).is_absolute():
            try:
                key = _normalize_identity_path(
                    Path(raw).resolve().relative_to(Path(project_root).resolve()))
            except ValueError:
                return IDENTITY_AGENT
    if not key:
        return IDENTITY_AGENT
    owners = _identity_entries(project_root)
    for entry, (_display, owner) in owners.items():
        if owner == IDENTITY_DELTA and entry.endswith("/") and key.startswith(entry):
            return IDENTITY_DELTA
    found = owners.get(key)
    return found[1] if found else IDENTITY_AGENT


def engine_managed_write_paths(project_root: Path | str) -> tuple[str, ...]:
    """引擎物化写集（按 identity 派生：generator 路径 ∪ delta 目录前缀）。"""
    owners = _identity_entries(project_root)
    return tuple(
        display for display, owner in owners.values()
        if owner in (IDENTITY_GENERATOR, IDENTITY_DELTA)
    )


def is_engine_managed_write(path: Any, writes: Iterable[str]) -> bool:
    """路径是否属引擎物化写集（精确或 ``dir/`` 目录前缀；与 identity 同口径）。"""
    key = _normalize_identity_path(path)
    if not key:
        return False
    for item in writes:
        entry = _normalize_identity_path(item)
        if not entry:
            continue
        if str(item).strip().replace("\\", "/").endswith("/"):
            base = entry.rstrip("/")
            if key == base or key.startswith(base + "/"):
                return True
            continue
        if key == entry:
            return True
    return False


def snapshot_blocked_paths(project_root: Path | str) -> tuple[str, ...]:
    """任务分支禁写路径（generated/snapshot 面主产物 + 证据文件）。

    名单按**面模式**派生（注册表单一真源），而不是按 ``path_identity`` 的唯一
    owner：snapshot 面主产物（如 ``.orchd/shared/deps.json``）既是「merge 点由
    引擎物化」的 generator 路径，也是「任务分支 agent 禁写」的 snapshot 路径。
    两个集合服务不同时点（引擎物化提交 vs agent 提交），交集非空是预期语义；
    把 owner 当互斥判据会让 agent 直接声明/暂存主产物而不被拦截（task-snapshot-
    write-guard 的原始 AC）。

    ``serial`` 面在**声明准入**层只 warning + 建议 ``depends_on``
    （rules/surfaces.md §2），但「声明了却未在本次任务落地」仍走本集合的
    landing 判据（``snapshot_blocked_declared``）——两个闸门时点不同，不可混用。

    - generated / snapshot / serial 面主产物与 ``companions``（agent 禁写）；
    - docs done 产物（``_done_sync_paths``）：由 docs write 落盘，agent 禁写；
    - :data:`SNAPSHOT_BLOCKED_FIXED_PATHS`：证据文件与生成物目录。
    """
    specs = load_surfaces(project_root)
    entries: list[str] = []
    for spec in specs.values():
        if spec.mode in ("generated", "snapshot", "serial"):
            entries.append(spec.path)
        entries.extend(spec.companions)
    entries.extend(_done_sync_paths())
    entries.extend(SNAPSHOT_BLOCKED_FIXED_PATHS)
    return tuple(dict.fromkeys(entries))

def engine_managed_writes(project_root: Path | str) -> tuple[str, ...]:
    """引擎物化写集单一真源（pre-commit / done 提交 / 越界守卫三处消费）。

    派生自 :func:`path_identity` 的登记表：``generator`` 身份的精确路径（generated
    面主产物 / companions / docs done 产物）+ ``delta`` 目录前缀（按目录前缀放行
    ``<delta_dir>/<task>.json``）。任务分支的 agent 主体不得写这些路径；merge 点的
    引擎物化提交（``ENGINE_MATERIALIZE_ENV`` 标记 + bound 主体）按全集合放行。
    """
    return engine_managed_write_paths(project_root)


def task_delta_files(project_root: Path | str, task_id: str) -> tuple[str, ...]:
    """本任务已落盘的增量文件（仓库相对路径，``<delta_dir>/<task_id>.json``）。

    增量面在 :func:`engine_managed_writes` 里是「目录前缀放行」——越界守卫允许
    agent 写，但**不要求声明**；而 merge 点 materialize 只读主工作树增量目录，
    未进任务提交的未跟踪增量会静默蒸发（task-delta-integrity 实证：A5 增量只
    存在于回收 rescue 分支）。故 done 的自动提交清单必须把它们兜住：本函数是
    那份清单的唯一派生点（遍历注册表，不硬编码 deps.d / census.d 名单）。
    """
    if not task_id:
        return ()
    specs = load_surfaces(project_root)
    found: list[str] = []
    for spec in specs.values():
        if not spec.delta_dir:
            continue
        rel = f"{spec.delta_dir.rstrip('/')}/{task_id}.json"
        if (Path(project_root) / rel).is_file():
            found.append(rel)
    return tuple(dict.fromkeys(found))
def task_engine_writes(project_root: Path | str, task_id: str) -> tuple[str, ...]:
    """本任务可写的引擎产物精确路径（写权限唯一真源）。
    = 本任务已落盘的增量文件（:func:`task_delta_files`，精确到
    ``<delta_dir>/<task_id>.json``）∪ docs done 产物（``done_sync_document_paths``）。
    **不含** ``delta_dir/`` 目录前缀，也不含 ``spec.path`` 主产物（``deps.json`` /
    ``file-census-baseline.json``）：主产物只能由 merge 点 materialize 写，目录前缀
    会让 ``deps.d/<other-task>.json`` 一并放行。pre-commit E020 允许面、done 自动
    提交清单、done 越界守卫三处统一消费本函数；任一消费点自行扩展都会重新造出
    「可写但不可提交 / 提交但判越界」的双真源。
    Args:
        project_root: 仓库根。
        task_id: 当前任务 id；空值返回空集（不猜身份）。
    Returns:
        仓库相对路径元组（去重、保序）。
    """
    if not task_id:
        return ()
    entries = list(task_delta_files(project_root, task_id))
    done_sync_document_paths: Any = None
    try:
        from orchd.docs_manifest import done_sync_document_paths
    except Exception:  # noqa: BLE001 - 真源不可用退化为仅增量（不静默放宽）
        done_sync_document_paths = None
    if done_sync_document_paths is not None:
        entries.extend(done_sync_document_paths())
    return tuple(dict.fromkeys(entries))
def filter_engine_managed_artifacts(
    paths: Iterable[Any], project_root: Path | str,
) -> list[Any]:
    """从 agent 写集中剔除引擎物化主产物（保留增量目录内的文件）。
    这是 done ``commit_files`` 与越界守卫 ``allowed`` 的共同消费入口；内部仍以
    :func:`engine_managed_writes` 为唯一写集真源。摘除本函数内的派生调用会让
    ``tests/test_surface_snapshot_face.py`` 的 call-level / 功能负控判红。
    docs done 产物例外（task-docs-engine-managed-landing AC1/AC3）：它们在受管
    写集内（pre-commit / materialize 放行），但由 **done 自动提交**（而非 merge
    物化）落库——不在此剔除，否则 AC1 的「产物进入 done 自动提交」被破坏。
    """
    writes = engine_managed_writes(project_root)
    try:
        from orchd.docs_manifest import done_sync_document_paths
        docs_done = {p.replace("\\", "/").casefold()
                     for p in done_sync_document_paths()}
    except Exception:  # noqa: BLE001 - 真源不可用退化为旧剔除口径
        docs_done = set()
    return [
        p for p in paths
        if (not is_engine_managed_artifact(p, writes)
            or (isinstance(p, str)
                and p.replace("\\", "/").casefold() in docs_done))
    ]
def is_engine_managed_artifact(path: Any, writes: Iterable[str]) -> bool:
    """路径是否命中引擎物化主产物（只判精确文件；``dir/`` 项放行增量目录内文件）。"""
    if not isinstance(path, str):
        return False
    key = path.strip().replace("\\", "/").casefold()
    while key.startswith("./"):
        key = key[2:]
    key = key.strip("/")
    for item in writes:
        entry = str(item).strip().replace("\\", "/")
        if not entry or entry.endswith("/"):
            continue
        if key == entry.rstrip("/").casefold():
            return True
    return False
def is_snapshot_blocked(path: Any, blocked: Sequence[str]) -> bool:
    """路径是否命中禁写集合（精确或目录前缀；反斜杠归一 + casefold）。"""
    if not isinstance(path, str):
        return False
    key = path.strip().replace("\\", "/").casefold()
    while key.startswith("./"):
        key = key[2:]
    key = key.strip("/")
    for item in blocked:
        entry = str(item).strip().replace("\\", "/").casefold()
        base = entry.rstrip("/")
        if key and base and (key == base or (
                entry.endswith("/") and key.startswith(base + "/"))):
            return True
    return False
def surface(project_root: Path | str, name: str = DEFAULT_SURFACE_NAME) -> SurfaceSpec:
    """取单个落地面规约（未知面名 → ``E007``）。"""
    specs = load_surfaces(project_root)
    spec = specs.get(name)
    if spec is None:
        raise _error(
            f"未知落地面：{name!r}（已注册：{', '.join(sorted(specs))}）",
            surface=name,
        )
    return spec
# ---------------------------------------------------------------------------
# 片段路径 / 渲染 / 校验 / 写盘
# ---------------------------------------------------------------------------
def _check_task_id(task_id: Any) -> str:
    if not isinstance(task_id, str) or not _TASK_ID_RE.match(task_id):
        raise _error(f"非法任务号，不能用于片段文件名：{task_id!r}", task_id=str(task_id))
    return task_id
def fragment_path(spec: SurfaceSpec, task_id: str, category: str) -> str:
    """返回片段文件仓库相对路径（``<dir>/<filename 渲染>``）。
    验收 API 名（AC2）为 ``fragment_path``；旧名 ``fragment_rel_path`` 保留为别名。
    """
    if spec.mode != "fragments":
        raise _error(f"落地面 '{spec.name}' 不是 fragments 模式：{spec.mode}", surface=spec.name)
    tid = _check_task_id(task_id)
    cat = _check_category(spec, category)
    if not spec.dir:
        raise _error(f"落地面 '{spec.name}' 缺少 dir", surface=spec.name)
    filename = spec.filename.replace("{task_id}", tid).replace("{category}", cat)
    return f"{spec.dir}/{filename}"
# 旧名兼容（内部与既有调用仍可用；验收面以上方 canonical 名为准）。
fragment_rel_path = fragment_path
def task_fragment_paths(spec: SurfaceSpec, task_id: str) -> tuple[str, ...]:
    """本任务在各合法分类下的精确片段路径（D5-2 单源：内部只经 :func:`fragment_path`）。
    片段目录式/他人片段的路径**不会**出现在本结果里：调用方拿到的永远是本任务
    自己的精确文件名，后缀与注册表分类一致（不再硬写 ``.changed.md``）。
    """
    if spec.mode != "fragments" or not spec.dir:
        return ()
    out: list[str] = []
    for category in spec.categories:
        try:
            out.append(fragment_path(spec, task_id, category))
        except OrchdError:  # 非法 task_id/分类不派生路径（不制造放行面）
            continue
    return tuple(dict.fromkeys(out))
def task_fragment_exempt_paths(
    project_root: Path | str,
    task_id: str,
    *,
    name: str | None = None,
) -> list[str]:
    """``exempt_files`` 用的片段路径清单（D5-2 单源，只返回**已存在**的文件）。
    与 :func:`existing_fragment_rel_paths` 同判据，但命名统一走
    :func:`task_fragment_paths`：片段文件名后缀由注册表分类决定，调用方不得
    自行拼接 ``.changed.md``。
    """
    root = Path(project_root)
    specs = load_surfaces(root)
    selected = [specs[name]] if name is not None else list(specs.values())
    out: list[str] = []
    for spec in selected:
        for rel_path in task_fragment_paths(spec, task_id):
            if (root / rel_path).is_file():
                out.append(rel_path)
    return sorted(dict.fromkeys(out))
def validate_task_fragments(
    project_root: Path | str,
    spec: SurfaceSpec,
    task_id: str,
) -> tuple[str, ...]:
    """done 前置：对本任务已存在的片段文件**逐行**跑 :func:`validate_fragment`。
    D5-1 片段单入口：引擎渲染通道（:func:`write_fragment`）与 agent 手写通道
    （``changelog.d/<task>.<category>.md``）共用同一校验函数。手写片段此前无校验，
    超长/缺前缀/多行会被扫描器记为 ``invalid`` → ``recorded=False`` → done 只报
    E039「将不在册」，看不出真实原因；本入口把真实原因（文件、行号、失败判据）
    以既有 E007 语义抛出。
    Returns:
        已校验通过的片段相对路径（可能为空：本任务尚未写片段）。
    Raises:
        OrchdError: ``E007``（``details[0]`` 带 ``path`` / ``line`` / ``reason``）。
    """
    if spec.mode != "fragments" or not spec.dir:
        return ()
    base = Path(project_root) / spec.dir
    if not base.is_dir():
        return ()
    pattern = _filename_regex(spec.filename)
    checked: list[str] = []
    for path in sorted(base.iterdir(), key=lambda item: item.name):
        if not path.is_file():
            continue
        matched = pattern.fullmatch(path.name)
        if matched is None or matched.group("task_id") != task_id:
            continue
        rel_path = f"{spec.dir}/{path.name}"
        category = matched.group("category")
        try:
            raw_text = path.read_text(encoding=FRAGMENT_ENCODING)
        except (OSError, UnicodeDecodeError) as exc:
            raise _error(
                f"片段文件不可读：{rel_path}（{type(exc).__name__}: {exc}）",
                code="fragment_unreadable",
                path=rel_path,
                reason=f"{type(exc).__name__}: {exc}",
            ) from exc
        content = [
            (lineno, line)
            for lineno, line in enumerate(_strip_line_endings(raw_text), 1)
            if line.strip()
        ]
        if not content:
            raise _error(
                f"片段文件内容为空：{rel_path}（第 1 行）",
                code="fragment_empty",
                path=rel_path,
                line=1,
                reason="片段内容不能为空",
            )
        if len(content) > 1:
            lineno = content[1][0]
            raise _error(
                f"片段必须单行（一行一变更点）：{rel_path} 第 {lineno} 行起出现多余内容",
                code="fragment_multiline",
                path=rel_path,
                line=lineno,
                reason="片段必须单行（一行一变更点）",
            )
        lineno, line = content[0]
        try:
            _check_category(spec, category)
            validate_fragment(spec, task_id, line.strip())
        except OrchdError as exc:
            raise _error(
                f"{rel_path} 第 {lineno} 行不合法：{exc.message}",
                code="fragment_invalid",
                path=rel_path,
                line=lineno,
                reason=exc.message,
                category=category,
            ) from exc
        checked.append(rel_path)
    return tuple(checked)
