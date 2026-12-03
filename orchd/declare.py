"""L2 声明层单一真源：声明由 diff 派生、面类型由注册表判定（task-declare-derive）。

设计真源：``design/agent-efficiency-redesign-20261110.md`` §5.3（L2 声明层）、§4.2、
I1（``declared_set == git diff --name-status base..HEAD``）；``design/agent-
efficiency-backlog-20261110.md`` ⑦⑪㊷㊸㊹㉓。

本模块只做**派生**，不写任务声明、不抛 E010/E020（既有门禁判据不变，AC5）：

1. :func:`derive_plan` 把 diff 与任务声明对拍，产出「动作后未声明（missing）」
   「声明了但未改（stale）」「运行态拒绝（rejected）」三类缺口，并给出**一条**
   可直接执行的 amend 命令（不再逐个错误码试错，AC1）；
2. :func:`surface_kind` 只读落地面注册表判定五类面，gitignored 运行态
   （如 ``.orchd/_release_state.json``）禁止进声明并说明原因（AC2）；
3. :func:`engine_generated_entries` 只自动纳入**引擎自生成面**（本任务 changelog
   片段 / 注册表 generated 面产物）——普通源文件的未声明改动一律留作 missing，
   须人工确认，真正的越界写不会因派生混入（AC3 边界）。

changelog 的交付方式判定与版本节内嵌见
``declarations.changelog_delivery`` / ``declarations.insert_changelog_summary_inline``
（AC4，同为 L2 派生规则，不在此模块落地写盘）。
"""

from __future__ import annotations

import subprocess
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Iterable, Mapping, Sequence

KIND_FILES_TO_EDIT = "files_to_edit"
KIND_EXEMPT_FILES = "exempt-files"
KIND_REFRESH_SURFACE = "refresh-surface"
KIND_ALLOW_SHARED_WRITE = "allow-shared-write"
KIND_RUNTIME_STATE = "runtime-state"
KINDS = (
    KIND_FILES_TO_EDIT, KIND_EXEMPT_FILES, KIND_REFRESH_SURFACE,
    KIND_ALLOW_SHARED_WRITE, KIND_RUNTIME_STATE,
)

#: 允许「引擎自动纳入」的面类型：引擎造的产物引擎负责落声明，人工只确认。
AUTO_ADOPTABLE_KINDS = frozenset({KIND_EXEMPT_FILES, KIND_REFRESH_SURFACE})
#: 不接受自动纳入、也不接受声明的面类型（运行时状态由引擎维护）。
REJECTED_KINDS = frozenset({KIND_RUNTIME_STATE})
#: 运行态根：gitignored 且落在这些前缀下的路径属运行时状态。
_RUNTIME_STATE_ROOTS: tuple[str, ...] = (".orchd/",)
DEFAULT_RUNNER = "python .orchd/__main__.py"


def normalize_path(raw: Any) -> str:
    r"""声明路径归一化：``\``→``/``、去 ``./``、折叠 ``//``/``..``、casefold。

    与 ``declarations._normalize_decl_path`` 同口径（后者已薄封装本函数，单一真源）。
    """
    if not isinstance(raw, str):
        return ""
    import posixpath

    text = raw.strip().replace("\\", "/").casefold()
    while text.startswith("./"):
        text = text[2:]
    while "//" in text:
        text = text.replace("//", "/")
    return posixpath.normpath(text).strip("/") if text else ""


def is_absolute_decl_path(raw: Any) -> bool:
    """绝对路径/盘符路径声明：无法与注册表归一化比对，须直接阻断。"""
    text = raw.strip().replace("\\", "/") if isinstance(raw, str) else ""
    return bool(text) and (text.startswith("/") or (len(text) > 1 and text[1] == ":"))


def surface_hit_spec(path_key: str, specs: Mapping[str, Any]) -> tuple[Any, bool] | None:
    """归一化路径命中落地面 → ``(SurfaceSpec, 是否整目录声明)``；未命中 → None。

    只读注册表：``spec.path`` 精确相等，或 ``spec.dir`` 前缀（目录式）。
    """
    for spec in specs.values():
        if path_key == normalize_path(getattr(spec, "path", "")):
            return spec, False
        dir_key = normalize_path(getattr(spec, "dir", "") or "")
        if dir_key and (path_key == dir_key or path_key.startswith(dir_key + "/")):
            return spec, True
    return None


def _is_fragment_file(spec: Any, path_key: str, task_id: str) -> bool:
    """该路径是否**本任务**的片段文件（按注册表 ``filename`` 模板可逆解析）。

    只有 ``<dir>/<task_id>.<category>.md`` 才属引擎自生成片段；``CHANGELOG.md``
    整文件或其它任务片段不在此列（不得自动纳入）。
    """
    if not task_id or getattr(spec, "mode", "") != "fragments":
        return False
    dir_key = normalize_path(getattr(spec, "dir", "") or "")
    filename = getattr(spec, "filename", "") or ""
    if not dir_key or not filename or not path_key.startswith(dir_key + "/"):
        return False
    name = path_key[len(dir_key) + 1:]
    head, sep_id, tail = filename.partition("{task_id}")
    mid, sep_cat, rest = tail.partition("{category}") if sep_id else ("", "", "")
    prefix = head + task_id + mid
    if not (sep_id and sep_cat and name.startswith(prefix) and name.endswith(rest)):
        return False
    category = name[len(prefix): len(name) - len(rest)]
    return bool(category) and "/" not in category and category in (
        getattr(spec, "categories", ()) or ()
    )


def _is_runtime_state_path(path_key: str) -> bool:
    """gitignored 路径是否属运行态（``.orchd/`` 下的引擎维护文件）。"""
    return any(path_key.startswith(root) for root in _RUNTIME_STATE_ROOTS)


def gitignored_paths(project_root: Path | str, paths: Iterable[str]) -> set[str]:
    """批量判定被 .gitignore 忽略的路径（git check-ignore -z --stdin）。

    一次批量调用；非 git 仓库 / 不可用 / 探测失败返回空集（保守不误判：无法证明
    被忽略就不拒绝声明），调用方据此保持既有行为。

    **必须 bytes 传输 + NUL 分隔**：``-z`` 下 git 以 NUL 切分 stdin，若用 LF 拼接，
    所有路径会被当成一个含换行的伪路径：单条时它命中宽泛忽略规则、strip 后恰好等于
    真实路径（假阳性），多条时与真实路径集合无交集（全量漏判）。同时 Windows 文本
    模式会把 LF 转成 CRLF，一并规避。
    """
    keys = [key for key in (normalize_path(p) for p in paths) if key]
    if not keys:
        return set()
    try:
        proc = subprocess.run(
            ["git", "-C", str(project_root), "check-ignore", "-z", "--stdin"],
            input=(chr(0).join(keys) + chr(0)).encode("utf-8"),
            capture_output=True, timeout=20,
        )
    except (OSError, subprocess.SubprocessError):
        return set()
    if proc.returncode not in (0, 1):
        return set()
    text = (proc.stdout or b"").decode("utf-8", "replace")
    return {normalize_path(item) for item in text.split(chr(0)) if item.strip()}


def _resolve_base(project_root: Path | str, base: str | None) -> str:
    """解析 diff 基线（显式 base 原样用；缺省探测 main → master → origin/main）。"""
    if base:
        return base
    for candidate in ("main", "master", "origin/main"):
        try:
            proc = subprocess.run(
                ["git", "-C", str(project_root), "rev-parse", "--verify", "--quiet",
                 candidate],
                capture_output=True, text=True, encoding="utf-8", errors="replace",
                timeout=15,
            )
        except (OSError, subprocess.SubprocessError):
            return "main"
        if proc.returncode == 0:
            return candidate
    return "main"


def _merge_base(project_root: Path | str, base: str, head: str) -> str | None:
    """``git merge-base <base> <head>`` → 共同祖先 SHA（best-effort，失败 None）。

    task-scope-failure-taxonomy AC3（D2）：任务分支落后 main 时，``main..HEAD`` 会把
    main 侧新增改动当成「分支缺失声明」误报 missing；派生基线取 merge-base 后
    只看本任务真实增量。
    """
    try:
        proc = subprocess.run(
            ["git", "-C", str(project_root), "merge-base", base, head],
            capture_output=True, text=True, encoding="utf-8", errors="replace",
            timeout=60,
        )
    except (OSError, subprocess.SubprocessError):
        return None
    if proc.returncode != 0:
        return None
    sha = (proc.stdout or "").strip().splitlines()
    return sha[0].strip() if sha else None


def diff_name_status(
    project_root: Path | str, base: str | None = None, head: str = "HEAD",
) -> dict[str, str]:
    """``git diff --name-status -z --no-renames <merge-base>..head`` → ``{path: 状态}``。

    与 done/hook 两侧同口径（重命名展开为「删旧 + 增新」，不引入第三套判定）；
    解析失败返回空 dict，由 :func:`derive_plan` 记为降级。

    D2：左界取 ``merge-base(base, head)``（分支落后 main 时不再把 main 侧改动
    误判为 missing）；merge-base 不可得时回退 ``base``（既有行为）。
    """
    resolved = _resolve_base(project_root, base)
    left = _merge_base(project_root, resolved, head) or resolved
    try:
        proc = subprocess.run(
            ["git", "-C", str(project_root), "diff", "--name-status", "-z",
             "--no-renames", f"{left}..{head}"],
            capture_output=True, text=True, encoding="utf-8", errors="replace",
            timeout=60,
        )
    except (OSError, subprocess.SubprocessError):
        return {}
    if proc.returncode != 0:
        return {}
    tokens = [token for token in (proc.stdout or "").split("\0") if token]
    out: dict[str, str] = {}
    for index in range(0, len(tokens) - 1, 2):
        out[normalize_path(tokens[index + 1])] = tokens[index][:1] or "M"
    return out


def surface_kind(
    path: str, specs: Mapping[str, Any], *, gitignored: bool = False,
    task_id: str = "", exempt_declared: Iterable[str] = (),
) -> tuple[str, str]:
    """判定路径的面类型 → ``(kind, surface 名)``（注册表驱动，AC2）。

    优先级：运行态（gitignored + ``.orchd/``）→ 注册表面（generated 走
    ``refresh-surface``、本任务片段走 ``exempt-files``、其余走
    ``allow-shared-write``）→ 已声明豁免 → ``files_to_edit``。
    """
    key = normalize_path(path)
    if not key:
        return KIND_FILES_TO_EDIT, ""
    if gitignored and _is_runtime_state_path(key):
        return KIND_RUNTIME_STATE, ""
    hit = surface_hit_spec(key, specs)
    if hit is not None:
        spec, _whole_dir = hit
        name = str(getattr(spec, "name", ""))
        mode = str(getattr(spec, "mode", ""))
        if mode == "generated":
            return KIND_REFRESH_SURFACE, name
        if mode == "fragments" and _is_fragment_file(spec, key, task_id):
            return KIND_EXEMPT_FILES, name
        return KIND_ALLOW_SHARED_WRITE, name
    if key in {normalize_path(item) for item in exempt_declared}:
        return KIND_EXEMPT_FILES, ""
    return KIND_FILES_TO_EDIT, ""


def is_runtime_state_declaration(
    project_root: Path | str | None, paths: Iterable[str],
) -> list[dict[str, str]]:
    """显式声明中「gitignored 运行态」的部分（AC2：直接拒绝并说明原因）。

    返回 ``[{"path", "reason", "hint"}]``；非 git 环境返回空（保守不误判）。
    """
    if not project_root:
        return []
    keys = [key for key in (normalize_path(p) for p in paths)
            if key and _is_runtime_state_path(key)]
    if not keys:
        return []
    ignored = gitignored_paths(project_root, keys)
    return [
        {
            "path": key,
            "reason": "runtime_state_declared",
            "hint": (
                "该路径是 gitignored 的运行时状态文件（引擎维护，不入库），禁止进入 "
                "files_to_edit/exempt_files；若为误改请 "
                f"orchd restore --path {key} 还原后再 done"
            ),
        }
        for key in sorted(set(keys) & ignored)
    ]


@dataclass(frozen=True)
class Gap:
    """一条派生缺口：``path`` + 面类型 ``kind`` + git 状态 ``status``。"""

    path: str
    kind: str
    status: str = ""
    surface: str = ""

    def as_dict(self) -> dict[str, str]:
        payload = {"path": self.path, "kind": self.kind}
        for key in ("status", "surface"):
            value = getattr(self, key)
            if value:
                payload[key] = value
        return payload


@dataclass(frozen=True)
class DeclarePlan:
    """一次派生的**全部**事实（同入参重放同输出；调用方不自行读盘）。"""

    task_id: str
    base: str
    head: str
    derived: tuple[tuple[str, str], ...] = ()
    declared: tuple[str, ...] = ()
    missing: tuple[Gap, ...] = ()
    stale: tuple[str, ...] = ()
    rejected: tuple[Gap, ...] = ()
    degraded: str | None = None

    @property
    def ok(self) -> bool:
        """声明闭包与 diff 一致且无运行态声明。"""
        return not (self.missing or self.stale or self.rejected)

    def as_dict(self) -> dict[str, Any]:
        return {
            "task_id": self.task_id, "base": self.base, "head": self.head,
            "derived": dict(self.derived), "declared": list(self.declared),
            "missing": [gap.as_dict() for gap in self.missing],
            "stale": list(self.stale),
            "rejected": [gap.as_dict() for gap in self.rejected],
            "ok": self.ok, "degraded": self.degraded,
        }


def _declared_entries(task_def: Mapping[str, Any]) -> list[tuple[str, str]]:
    """任务声明 → ``[(原始, 归一化)]``（files_to_edit/exempt_files/surface_refresh）。"""
    out: list[tuple[str, str]] = []
    for field_name in ("files_to_edit", "exempt_files"):
        for raw in task_def.get(field_name) or []:
            key = normalize_path(raw)
            if key:
                out.append((str(raw), key))
    for item in task_def.get("surface_refresh") or []:
        key = normalize_path(item.get("path")) if isinstance(item, dict) else ""
        if key:
            out.append((str(item.get("path")), key))
    return out


def _covered(target: str, declared: Sequence[str]) -> bool:
    """声明覆盖判定（精确或目录式前缀，与 ``is_path_covered`` 同边界）。"""
    from orchd.spec.declarations import is_path_covered

    return any(is_path_covered(item, target) for item in declared)


def derive_plan(
    task_def: Mapping[str, Any] | None,
    project_root: Path | str | None,
    *,
    base: str | None = None,
    head: str = "HEAD",
    specs: Mapping[str, Any] | None = None,
    status_map: Mapping[str, str] | None = None,
) -> DeclarePlan:
    """由 ``git diff base..HEAD`` 派生声明闭包并给出三类缺口（I1 / AC1）。

    Args:
        task_def: 任务定义（读 files_to_edit/exempt_files/surface_refresh）。
        project_root: 仓库根；``None`` 时只判声明（派生记 ``degraded``）。
        base: 基线分支；缺省探测 main/master。
        head: 对比端点（默认 HEAD）。
        specs: 落地面注册表（缺省按 project_root 加载）。
        status_map: 预置 ``{path: 状态}``（纯函数测试注入，命中时跳过 git）。

    Returns:
        :class:`DeclarePlan`。派生不可用时 ``degraded`` 说明原因、``derived`` 为空
        （调用方按其既有语义降级，不得把「不可派生」当成「无缺口」）。
    """
    task = task_def or {}
    task_id = str(task.get("id") or "")
    entries = _declared_entries(task)
    declared = tuple(dict.fromkeys(key for _raw, key in entries))
    resolved_base = _resolve_base(project_root, base) if project_root else (base or "main")
    if project_root and status_map is None:
        # D2：派生基线 = merge-base(base, head)；分支落后 main 时只看本任务增量。
        resolved_base = _merge_base(project_root, resolved_base, head) or resolved_base

    degraded: str | None = None
    if status_map is not None:
        derived = {normalize_path(k): v for k, v in status_map.items()}
    elif project_root is None:
        derived, degraded = {}, "no_project_root"
    else:
        derived = diff_name_status(project_root, resolved_base, head)
        if not derived:
            degraded = f"diff_unavailable: {resolved_base}..{head}"

    if specs is None:
        if project_root is None:
            specs = {}
        else:
            from orchd import surfaces as _surfaces

            specs = _surfaces.load_surfaces(project_root)

    ignored = (
        gitignored_paths(project_root, [*derived, *declared])
        if project_root is not None and derived else set()
    )
    missing: list[Gap] = []
    for path, status in sorted(derived.items()):
        if _covered(path, declared):
            continue
        kind, surface = surface_kind(
            path, specs, gitignored=path in ignored, task_id=task_id
        )
        missing.append(Gap(path=path, kind=kind, status=status, surface=surface))
    rejected = [
        Gap(path=item["path"], kind=KIND_RUNTIME_STATE, status="declared")
        for item in is_runtime_state_declaration(
            project_root, [raw for raw, _key in entries]
        )
    ]
    rejected_paths = {gap.path for gap in rejected}
    derived_keys = sorted(derived)
    stale = tuple(
        sorted(
            key for key in declared
            if key not in derived and key not in rejected_paths
            and not _covered(key, derived_keys)
        )
    )
    return DeclarePlan(
        task_id=task_id, base=resolved_base, head=head,
        derived=tuple(sorted(derived.items())), declared=declared,
        missing=tuple(missing), stale=stale, rejected=tuple(rejected),
        degraded=degraded,
    )


def engine_generated_entries(
    plan: DeclarePlan, specs: Mapping[str, Any] | None = None,
) -> dict[str, list[Any]]:
    """从派生缺口里挑出**引擎自生成**部分 → amend 可直接应用的声明项。

    只收 :data:`AUTO_ADOPTABLE_KINDS`（本任务 changelog 片段 / 注册表 generated
    面）；``files_to_edit`` / ``allow-shared-write`` 的未声明路径不在此列——它们是
    「真正的越界写」，必须人工确认（AC3 的边界）。

    例外（task-docs-engine-managed-landing）：docs done 产物（``docs write
    --changed`` 在 done 链内落盘的契约文档块宿主文件，单一真源
    ``docs_manifest.done_sync_document_paths``）出现在分支 diff 且未声明时，
    自动补登进 ``files_to_edit``——它们是引擎自生成面而非越界写；E010 的
    快照面预检同步豁免（见 ``onboard.lifecycle.guards.snapshot_blocked_declared``），
    消除「E039 要求声明 → E010 拒绝声明」死锁。
    """
    exempt = sorted(g.path for g in plan.missing if g.kind == KIND_EXEMPT_FILES)
    declared = {normalize_path(item) for item in plan.declared}
    files_added: list[str] = []
    done_sync_document_paths: Any = None
    try:
        from orchd.docs_manifest import done_sync_document_paths
    except Exception:  # noqa: BLE001 - 真源不可用退化为旧行为（不阻断 adopt）
        done_sync_document_paths = None
    if done_sync_document_paths is not None:
        docs_done = {p.replace("\\", "/").casefold()
                     for p in done_sync_document_paths()}
        for rel, _kind in plan.derived:
            key = normalize_path(rel)
            if key in docs_done and key not in declared:
                files_added.append(key)
    files_added = sorted(set(files_added))
    refresh: list[dict[str, str]] = []
    seen: set[str] = set()
    for gap in plan.missing:
        if gap.kind != KIND_REFRESH_SURFACE or gap.surface in seen:
            continue
        spec = (specs or {}).get(gap.surface)
        if spec is None:
            continue
        seen.add(gap.surface)
        refresh.append({
            "surface": gap.surface,
            "path": str(getattr(spec, "path", "")),
            "generator": str(getattr(spec, "generator") or ""),
            "reason": "diff 出现该 generated 面产物 ⇒ 本任务受控刷新（派生）",
        })
    return {"exempt_files": exempt, "surface_refresh": refresh,
            "files_to_edit": files_added}


def apply_engine_generated(
    task_def: dict[str, Any], entries: Mapping[str, Sequence[Any]],
) -> dict[str, list[str]]:
    """把 :func:`engine_generated_entries` 结果并入任务定义（原地）。

    Returns:
        ``{"exempt_files": 新增路径, "files_to_edit": 新增路径,
        "surface_refresh": 新增面名}``；已存在项不重复。``files_to_edit`` 承载
        docs done 产物的受管补登（task-docs-engine-managed-landing：走主声明
        通道，pre-commit / commit_files / E010 预检对 files_to_edit 的既有
        豁免链路全部适用，不走 exempt 的快照面无条件阻断）。
    """
    added: dict[str, list[str]] = {"exempt_files": [], "surface_refresh": [],
                                   "files_to_edit": []}
    files = list(task_def.get("files_to_edit") or [])
    have_files = {normalize_path(item) for item in files}
    for raw in entries.get("files_to_edit") or []:
        key = normalize_path(raw)
        if key and key not in have_files:
            files.append(key)
            have_files.add(key)
            added["files_to_edit"].append(key)
    if added["files_to_edit"]:
        task_def["files_to_edit"] = files
    exempt = list(task_def.get("exempt_files") or [])
    have_exempt = {normalize_path(item) for item in exempt}
    for raw in entries.get("exempt_files") or []:
        key = normalize_path(raw)
        if key and key not in have_exempt:
            exempt.append(key)
            have_exempt.add(key)
            added["exempt_files"].append(key)
    if added["exempt_files"]:
        task_def["exempt_files"] = exempt
    refresh = list(task_def.get("surface_refresh") or [])
    have = {str(i.get("surface")) for i in refresh if isinstance(i, dict)}
    for item in entries.get("surface_refresh") or []:
        name = str(item.get("surface") or "") if isinstance(item, Mapping) else ""
        if not name or name in have:
            continue
        refresh.append({str(k): str(v) for k, v in item.items()})
        have.add(name)
        added["surface_refresh"].append(name)
    if added["surface_refresh"]:
        task_def["surface_refresh"] = refresh
    return added


def _quote(value: str) -> str:
    """命令行取值加引号（含空白/引号时）。"""
    text = str(value)
    if not text or any(ch in text for ch in ' \t"\''):
        return '"' + text.replace('"', '\\"') + '"'
    return text


def fix_command(
    plan: DeclarePlan, *, runner: str = DEFAULT_RUNNER, reason: str | None = None,
) -> str:
    """把全部缺口合成**一条**可执行 amend 命令（无缺口 → 空串，AC1）。

    一次给全：补登 files_to_edit / exempt_files、shared 面放行
    （``--allow-shared-write``）、generated 面刷新（``--refresh-surface``）、撤回
    未改声明（``--remove-files-to-edit``）；运行态拒绝项不生成命令（不可声明）。
    """
    if plan.ok:
        return ""
    parts: list[str] = [runner, "amend", "--task", plan.task_id]
    for kind, flag in (
        (KIND_FILES_TO_EDIT, "--files-to-edit"),
        (KIND_EXEMPT_FILES, "--exempt-files"),
        (KIND_ALLOW_SHARED_WRITE, "--allow-shared-write"),
    ):
        for path in (g.path for g in plan.missing if g.kind == kind):
            parts += [flag, _quote(path)]
    for name in dict.fromkeys(
        g.surface for g in plan.missing if g.kind == KIND_REFRESH_SURFACE
    ):
        parts += ["--refresh-surface", _quote(name)]
    for path in plan.stale:
        parts += ["--remove-files-to-edit", _quote(path)]
    parts += ["--reason", _quote(
        reason or f"declare: 由 git diff {plan.base}..{plan.head} 派生（一次性确认）"
    )]
    return " ".join(parts)

